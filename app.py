"""
app.py – FastAPI application and REST endpoints for PAC-PhotoFinder.
The dashboard UI lives in static/index.html (fully offline, no CDN).

Run with:
    python -m uvicorn app:app --reload
or:
    python app.py

Optional shared password (recommended if other PCs connect):
    set PAC_PASSWORD=yourpassword        (Windows)
    export PAC_PASSWORD=yourpassword     (Linux/Mac)
"""

from __future__ import annotations

import base64
import hmac
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import uvicorn
from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

import auth_routes
import auth_service
import class_routes
import class_service
import claude_reader
import database
import delete_routes
import delete_service
import offline_reader
import photo_manager

# Rapidfuzz for fuzzy matching
try:
    from rapidfuzz import fuzz
except ImportError:
    fuzz = None

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "pac_photos.db"
ORGANIZED_DIR = BASE_DIR / "photos" / "organized"
RAW_DIR = BASE_DIR / "photos" / "raw_incoming"
THUMB_DIR = BASE_DIR / "thumbnails"
DEBUG_DIR = BASE_DIR / "debug_reads"
STATIC_DIR = BASE_DIR / "static"
MAX_UPLOAD = 40 * 1024 * 1024  # 40MB per photo
READ_WORKERS = 2
READER_MODE = os.environ.get("PAC_READER_MODE", "auto").strip().lower()  # auto | offline | claude
FUZZY_THRESHOLD = int(os.environ.get("PAC_FUZZY_THRESHOLD", "80"))

STATUS_TO_DB = {
    "Read": "read",
    "Needs review": "needs_review",
    "Failed": "failed",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(name)s – %(message)s")
logger = logging.getLogger("pac-photofinder")

MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}
STAGING_DIR = BASE_DIR / "photos" / ".import_staging"
import_manager = class_service.BulkImportManager(
    lambda: DB_PATH,
    lambda: ORGANIZED_DIR,
    lambda: THUMB_DIR,
)
delete_manager = delete_service.DeleteJobManager(
    get_db=lambda: DB_PATH,
    get_org=lambda: ORGANIZED_DIR,
    get_raw=lambda: RAW_DIR,
    get_thumb=lambda: THUMB_DIR,
    get_dbg=lambda: DEBUG_DIR,
    write_audit_fn=lambda *a, **kw: write_audit(*a, **kw),
)


def media_type(p: Path) -> str:
    return MEDIA_TYPES.get(p.suffix.lower(), "application/octet-stream")


# ---------------------------------------------------------------------------
# Database connection & schema migration
# ---------------------------------------------------------------------------

def _connect(db_path: str | Path) -> sqlite3.Connection:
    """Return a new SQLite connection with recommended pragmas enabled."""
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.row_factory = sqlite3.Row
    return conn


def ensure_db_schema(db_path: str | Path) -> None:
    """Ensure tables exist and add new columns to photos table if missing (safe ALTER TABLE migration)."""
    database.init_db(db_path)


def write_audit(
    db_path: str | Path,
    action: str,
    query_id: str | None = None,
    query_name: str | None = None,
    result_count: int = 0,
    detail: str = "",
    actor: str = "",
) -> None:
    """Log an action to the audit_log table (never log passwords, tokens, or API keys)."""
    try:
        conn = _connect(db_path)
        try:
            conn.execute(
                "INSERT INTO audit_log (ts, action, query_id, query_name, result_count, detail, actor) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    datetime.now().isoformat(timespec="seconds"),
                    action,
                    query_id,
                    query_name,
                    result_count,
                    detail,
                    actor,
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("Audit log write failed: %s", exc)


# ---------------------------------------------------------------------------
# Text normalization & Claude Vision Reader integration
# ---------------------------------------------------------------------------

def normalize_text(text: str | None) -> str:
    return database.normalize_search_text(text)


def normalize_id(text: str | None) -> str:
    return database.normalize_id_digits(text)


def _sanitize_error(msg: str) -> str:
    """Ensure API keys or bearer tokens never appear in logs, DB rows, or responses."""
    if not msg:
        return ""
    cleaned = re.sub(r"sk-ant-[A-Za-z0-9\-_]+", "[REDACTED_KEY]", str(msg))
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key and len(key) > 6:
        cleaned = cleaned.replace(key, "[REDACTED_KEY]")
    return cleaned


def _is_fatal_api_error(reason: str) -> bool:
    """Return True when an error indicates a missing/invalid key or exhausted quota."""
    low = (reason or "").lower()
    markers = (
        "anthropic_api_key is not set",
        "authenticationerror",
        "permissiondeniederror",
        "invalid x-api-key",
        "invalid api key",
        "credit balance is too low",
        "insufficient_quota",
        "quota",
        "billing",
        "ratelimiterror",
    )
    return any(m in low for m in markers)


def _find_debug_files(debug_dir: Path, photo_id: int, filename: str) -> tuple[Path | None, Path | None]:
    """Locate the saved .crop.jpg and .json debug files for a photo."""
    stem = Path(filename).stem
    per_photo_dir = debug_dir / str(photo_id)
    for folder in (per_photo_dir, debug_dir):
        if not folder.is_dir():
            continue
        crop = folder / f"{stem}.crop.jpg"
        js = folder / f"{stem}.json"
        if not crop.is_file() and folder == per_photo_dir:
            crops = list(folder.glob("*.crop.jpg"))
            crop = crops[0] if crops else crop
        if not js.is_file() and folder == per_photo_dir:
            jsons = list(folder.glob("*.json"))
            js = jsons[0] if jsons else js
        if crop.is_file() or js.is_file():
            return (crop if crop.is_file() else None), (js if js.is_file() else None)
    return None, None


# ---------------------------------------------------------------------------
# Background reading job state
# ---------------------------------------------------------------------------

read_job_state: dict[str, Any] = {
    "running": False,
    "total": 0,
    "processed": 0,
    "read_count": 0,
    "review_count": 0,
    "failed_count": 0,
    "tokens_in": 0,
    "tokens_out": 0,
    "total_tokens": 0,
    "photos_per_min": 0.0,
    "eta_seconds": None,
    "started_at": 0.0,
    "current_file": "",
    "stop_reason": "",
    "error": "",
}
read_job_lock = threading.Lock()
db_write_lock = threading.Lock()


def _organize_photo_file(
    organized_dir: Path,
    cur_officer_id: str,
    cur_filename: str,
    cur_filepath: str,
    target_person_id: str,
) -> tuple[str, str, str]:
    """Move a photo out of 'unassigned' into photos/organized/<person_id>/ when valid.

    Returns (officer_id, filename, filepath) matching actual disk location.
    """
    if not target_person_id or target_person_id.lower() == "unassigned":
        return cur_officer_id, cur_filename, cur_filepath
    if not photo_manager.valid_officer_id(target_person_id):
        return cur_officer_id, cur_filename, cur_filepath
    if cur_officer_id == target_person_id:
        return cur_officer_id, cur_filename, cur_filepath

    src = photo_manager.inside(organized_dir, cur_filepath)
    if src is None or not src.is_file():
        src = photo_manager.inside(organized_dir, cur_officer_id, cur_filename)
    if src is None or not src.is_file():
        return cur_officer_id, cur_filename, cur_filepath

    try:
        dest_dir = organized_dir / target_person_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = photo_manager.unique_path(dest_dir, cur_filename)
        shutil.move(str(src), str(dest))
        return target_person_id, dest.name, f"{target_person_id}/{dest.name}"
    except OSError as exc:
        logger.warning("Could not move %s to %s: %s", src, target_person_id, exc)
        return cur_officer_id, cur_filename, cur_filepath


def _resolve_reader_engine(mode_override: str | None = None) -> tuple[str, Any, Any]:
    """Select Claude Vision when ANTHROPIC_API_KEY or mode=claude is set; else free offline_reader."""
    saved_mode = class_service.get_setting(DB_PATH, "reader_mode", "")
    mode = (mode_override or os.environ.get("PAC_READER_MODE", "") or saved_mode or READER_MODE).strip().lower()
    if mode == "claude":
        try:
            client = claude_reader.get_client()
        except Exception as exc:
            msg = str(exc)
            if "api_key" in msg.lower() or "anthropic_api_key" in msg.lower():
                raise RuntimeError("Claude API key missing (set ANTHROPIC_API_KEY)") from exc
            raise
        return "claude_vision", claude_reader.process_photo, client
    if mode == "auto" and os.environ.get("ANTHROPIC_API_KEY", "").strip():
        client = claude_reader.get_client()
        return "claude_vision", claude_reader.process_photo, client
    if mode == "auto" or mode == "offline":
        if offline_reader.is_offline_reader_ready()["ready"]:
            return "offline_ocr", offline_reader.process_photo, None
        raise RuntimeError("Claude API key missing (set ANTHROPIC_API_KEY)")
    raise RuntimeError(f"Unsupported reader mode: {mode}")


def _get_daily_read_stats(db_path: Path) -> tuple[int, int]:
    """Return (used_today, daily_limit)."""
    today = datetime.now().strftime("%Y-%m-%d")
    last_date = class_service.get_setting(db_path, "daily_read_date", "")
    used = int(class_service.get_setting(db_path, "daily_read_count", "0") or 0) if last_date == today else 0
    limit_val = int(class_service.get_setting(db_path, "daily_read_limit", "0") or 0)
    return used, limit_val


def _increment_daily_read_count(db_path: Path, delta: int = 1) -> int:
    today = datetime.now().strftime("%Y-%m-%d")
    last_date = class_service.get_setting(db_path, "daily_read_date", "")
    used = int(class_service.get_setting(db_path, "daily_read_count", "0") or 0) if last_date == today else 0
    new_used = used + delta
    class_service.set_setting(db_path, "daily_read_date", today)
    class_service.set_setting(db_path, "daily_read_count", str(new_used))
    return new_used


def _compute_per_class_read_counts(db_path: Path) -> list[dict[str, Any]]:
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT c.id AS class_id, c.name AS class_name,
                   COUNT(p.id) AS total,
                   SUM(CASE WHEN COALESCE(NULLIF(p.read_status,''),'unread') IN ('read','confirmed') THEN 1 ELSE 0 END) AS read_count,
                   SUM(CASE WHEN p.read_status = 'needs_review' THEN 1 ELSE 0 END) AS review_count,
                   SUM(CASE WHEN p.read_status = 'failed' THEN 1 ELSE 0 END) AS failed_count,
                   SUM(CASE WHEN p.id IS NOT NULL AND COALESCE(NULLIF(p.read_status,''),'unread') = 'unread' THEN 1 ELSE 0 END) AS unread_count
            FROM classes c
            LEFT JOIN photos p ON p.class_id = c.id AND COALESCE(p.deleted_at, '') = ''
            GROUP BY c.id
            HAVING total > 0
            ORDER BY CASE WHEN c.name_normalized = 'unassigned' THEN 0 ELSE 1 END, c.name COLLATE NOCASE ASC
            """
        ).fetchall()
        return [
            {
                "class_id": r["class_id"],
                "class_name": r["class_name"],
                "total": int(r["total"] or 0),
                "read_count": int(r["read_count"] or 0),
                "review_count": int(r["review_count"] or 0),
                "failed_count": int(r["failed_count"] or 0),
                "unread_count": int(r["unread_count"] or 0),
            }
            for r in rows
        ]
    finally:
        conn.close()


def _select_read_target_rows(
    conn: sqlite3.Connection,
    retry_failed: bool = False,
    scope: str = "all_unread",
    class_id: int | None = None,
    photo_ids: list[int] | None = None,
) -> list[sqlite3.Row]:
    if scope == "selected" and photo_ids:
        clean_ids = [int(pid) for pid in dict.fromkeys(photo_ids)]
        placeholders = ",".join("?" for _ in clean_ids)
        status_cond = (
            "AND read_status = 'failed'"
            if retry_failed
            else "AND COALESCE(NULLIF(read_status,''), 'unread') NOT IN ('read', 'confirmed')"
        )
        return conn.execute(
            f"""
            SELECT id, officer_id, filename, filepath, source_path, COALESCE(in_place, 0) AS in_place, class_id
            FROM photos
            WHERE id IN ({placeholders}) AND COALESCE(deleted_at, '') = '' {status_cond}
            ORDER BY id ASC
            """,
            clean_ids,
        ).fetchall()

    where_parts: list[str] = ["COALESCE(deleted_at, '') = ''"]
    args: list[Any] = []
    if retry_failed:
        where_parts.append("read_status = 'failed'")
    else:
        where_parts.append(
            "(read_status IN ('', 'unread') OR read_status IS NULL "
            "OR (read_status = 'needs_review' AND read_source NOT IN ('claude_vision', 'offline_ocr', 'manual')))"
        )
    if scope == "class" and class_id is not None:
        where_parts.append("class_id = ?")
        args.append(int(class_id))
    where_sql = " AND ".join(where_parts)
    return conn.execute(
        f"""
        SELECT id, officer_id, filename, filepath, source_path, COALESCE(in_place, 0) AS in_place, class_id
        FROM photos
        WHERE {where_sql}
        ORDER BY id ASC
        """,
        args,
    ).fetchall()


def _background_read_worker(
    db_path: Path,
    organized_dir: Path,
    raw_dir: Path,
    debug_dir: Path,
    client: Any,
    retry_failed: bool = False,
    engine_name: str = "offline_ocr",
    process_fn: Any = None,
    scope: str = "all_unread",
    class_id: int | None = None,
    photo_ids: list[int] | None = None,
    daily_limit: int = 0,
):
    """Background worker reading original photos in parallel and saving after every photo."""
    global read_job_state
    process_fn = process_fn or offline_reader.process_photo
    conn = _connect(db_path)
    try:
        rows = _select_read_target_rows(conn, retry_failed=retry_failed, scope=scope, class_id=class_id, photo_ids=photo_ids)
    finally:
        conn.close()

    used_today, saved_limit = _get_daily_read_stats(db_path)
    effective_limit = daily_limit if daily_limit > 0 else saved_limit
    if effective_limit > 0:
        remaining_quota = max(0, effective_limit - used_today)
        rows = rows[:remaining_quota]

    total = len(rows)
    started_at = time.time()
    with read_job_lock:
        read_job_state.update(
            {
                "running": True,
                "total": total,
                "processed": 0,
                "read_count": 0,
                "review_count": 0,
                "failed_count": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "total_tokens": 0,
                "photos_per_min": 0.0,
                "eta_seconds": None,
                "started_at": started_at,
                "current_file": "",
                "stop_reason": "",
                "error": "",
            }
        )

    stop_event = threading.Event()

    def _process_one(row: sqlite3.Row) -> None:
        if stop_event.is_set():
            return
        pid = row["id"]
        filename = row["filename"]
        filepath = row["filepath"]
        cur_oid = row["officer_id"] or "unassigned"
        in_place = int(row["in_place"] or 0) if "in_place" in row.keys() else 0

        with read_job_lock:
            read_job_state["current_file"] = filename

        # Always read the ORIGINAL full-resolution file, never a thumbnail
        full_path = class_service.resolve_original_photo_path(row, organized_dir, raw_dir)
        if full_path is None:
            full_path = organized_dir / filepath

        photo_debug_dir = debug_dir / str(pid)
        res = process_fn(str(full_path), client=client, debug_dir=str(photo_debug_dir))

        db_status = STATUS_TO_DB.get(res.status, "failed")
        reason = _sanitize_error(res.fail_reason)

        # Guard: if key is missing at call time, stop cleanly and leave photo as 'unread'
        if "api key" in reason.lower() and ("missing" in reason.lower() or "not set" in reason.lower() or "invalid" in reason.lower()):
            with read_job_lock:
                read_job_state["stop_reason"] = "Claude API key missing"
                read_job_state["error"] = "Claude API key missing"
            stop_event.set()
            return

        if db_status == "failed":
            logger.error("Reader failed on %s (photo_id=%s): %s", filename, pid, reason)

        name_kh = res.name_khmer or ""
        name_lat = res.name_latin or ""
        display_name = name_kh or name_lat
        name_norm = database.normalize_search_text(f"{name_kh} {name_lat}")
        read_at = datetime.now().isoformat(timespec="seconds")

        # Organize into <person_id>/ only when ID is valid, photo was read, AND not in_place
        new_oid, new_fname, new_fpath = cur_oid, filename, filepath
        if res.id_arabic and db_status == "read" and not in_place:
            new_oid, new_fname, new_fpath = _organize_photo_file(
                organized_dir, cur_oid, filename, filepath, res.id_arabic
            )

        with db_write_lock:
            wconn = _connect(db_path)
            try:
                wconn.execute(
                    """
                    UPDATE photos SET
                        officer_id        = ?,
                        filename          = ?,
                        filepath          = ?,
                        person_id         = ?,
                        person_name       = ?,
                        person_name_khmer = ?,
                        person_name_latin = ?,
                        rank              = ?,
                        raw_text          = ?,
                        read_source       = ?,
                        read_confidence   = 0.0,
                        read_status       = ?,
                        read_reason       = ?,
                        plate_source      = ?,
                        read_at           = ?,
                        name_search_norm  = ?
                    WHERE id = ?
                    """,
                    (
                        new_oid,
                        new_fname,
                        new_fpath,
                        res.id_arabic,
                        display_name,
                        name_kh,
                        name_lat,
                        res.rank or "",
                        res.id_raw or "",
                        engine_name,
                        db_status,
                        reason,
                        res.plate_source or "",
                        read_at,
                        name_norm,
                        pid,
                    ),
                )
                wconn.commit()
            finally:
                wconn.close()
            _increment_daily_read_count(db_path, 1)

        with read_job_lock:
            read_job_state["processed"] += 1
            if db_status == "read":
                read_job_state["read_count"] += 1
            elif db_status == "needs_review":
                read_job_state["review_count"] += 1
            else:
                read_job_state["failed_count"] += 1
            read_job_state["tokens_in"] += int(res.input_tokens or 0)
            read_job_state["tokens_out"] += int(res.output_tokens or 0)
            read_job_state["total_tokens"] = read_job_state["tokens_in"] + read_job_state["tokens_out"]
            elapsed = max(0.001, time.time() - started_at)
            done = read_job_state["processed"]
            ppm = round(done / (elapsed / 60.0), 1)
            read_job_state["photos_per_min"] = ppm
            remaining = max(0, total - done)
            read_job_state["eta_seconds"] = int(round((remaining / done) * elapsed)) if done > 0 and remaining > 0 else 0

        if db_status == "failed" and _is_fatal_api_error(reason):
            stop_event.set()
            with read_job_lock:
                read_job_state["stop_reason"] = reason
                read_job_state["error"] = reason

    try:
        with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
            futures = [pool.submit(_process_one, r) for r in rows]
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception as exc:
                    err = _sanitize_error(f"{type(exc).__name__}: {exc}")
                    logger.exception("Unhandled worker error: %s", err)
                    with read_job_lock:
                        read_job_state["error"] = err

        with read_job_lock:
            summary = (
                f"read={read_job_state['read_count']}, "
                f"needs_review={read_job_state['review_count']}, "
                f"failed={read_job_state['failed_count']}, "
                f"tokens={read_job_state['total_tokens']}"
            )
            if read_job_state["stop_reason"]:
                summary += f", stopped={read_job_state['stop_reason']}"
            done_count = read_job_state["processed"]

        write_audit(
            db_path,
            "retry_failed" if retry_failed else "read_metadata_batch",
            result_count=done_count,
            detail=summary,
        )
    except Exception as exc:
        err = _sanitize_error(f"{type(exc).__name__}: {exc}")
        logger.exception("Background read job encountered error: %s", err)
        with read_job_lock:
            read_job_state["error"] = err
    finally:
        with read_job_lock:
            read_job_state["running"] = False
            read_job_state["current_file"] = ""
            read_job_state["eta_seconds"] = 0


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(application: FastAPI):
    """Ensure directories and database schema are ready on startup."""
    for d in (ORGANIZED_DIR, RAW_DIR, THUMB_DIR, DEBUG_DIR, STAGING_DIR):
        d.mkdir(parents=True, exist_ok=True)
    ensure_db_schema(DB_PATH)
    import_manager.mark_interrupted_on_startup()
    delete_service.purge_expired_trash(
        db_path=DB_PATH,
        organized_dir=ORGANIZED_DIR,
        raw_dir=RAW_DIR,
        thumb_dir=THUMB_DIR,
        debug_dir=DEBUG_DIR,
        write_audit_fn=write_audit,
    )
    if os.environ.get("ANTHROPIC_API_KEY"):
        logger.info("Claude vision reader ready (ANTHROPIC_API_KEY configured).")
    elif offline_reader.is_offline_reader_ready()["ready"]:
        logger.info("Free offline Khmer plate reader ready (anaksor ONNX).")
    else:
        logger.warning("No reader engine ready; install anaksor-ocr or set ANTHROPIC_API_KEY.")
    logger.info("Database ready at %s", DB_PATH)
    bind_host = os.environ.get("PAC_HOST", "127.0.0.1")
    if bind_host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning(
            "PAC-PhotoFinder is bound to LAN interface (%s). Use HTTPS/TLS (reverse proxy with self-signed or LAN cert) so session cookies and passwords stay encrypted.",
            bind_host,
        )
    if auth_service.needs_setup(DB_PATH):
        logger.info("No users configured yet: open the app in a browser to create the initial admin account.")
    yield


app = FastAPI(title="PAC-PhotoFinder", version="3.0.0", lifespan=lifespan)
app.include_router(
    auth_routes.create_auth_router(
        get_db_path=lambda: DB_PATH,
        write_audit_fn=write_audit,
    )
)
app.include_router(
    class_routes.create_class_router(
        get_db_path=lambda: DB_PATH,
        get_organized_dir=lambda: ORGANIZED_DIR,
        get_raw_dir=lambda: RAW_DIR,
        get_staging_dir=lambda: ORGANIZED_DIR.parent / ".import_staging",
        import_manager=import_manager,
        write_audit_fn=write_audit,
    )
)
app.include_router(
    delete_routes.create_delete_router(
        get_db_path=lambda: DB_PATH,
        get_organized_dir=lambda: ORGANIZED_DIR,
        get_raw_dir=lambda: RAW_DIR,
        get_thumb_dir=lambda: THUMB_DIR,
        get_debug_dir=lambda: DEBUG_DIR,
        delete_manager=delete_manager,
        write_audit_fn=write_audit,
    )
)


# ---------------------------------------------------------------------------
# Security: Auth sessions, CSRF, RBAC, and Security Headers
# ---------------------------------------------------------------------------

_CSP_POLICY = (
    "default-src 'self'; "
    "img-src 'self' data: blob:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def _apply_security_headers(resp: Response) -> Response:
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Content-Security-Policy", _CSP_POLICY)
    return resp


def _basic_auth_user(request: Request) -> dict[str, Any] | None:
    """Optional PAC_PASSWORD Basic-Auth fallback for headless CLI/legacy automation when configured."""
    password = os.environ.get("PAC_PASSWORD")
    if not password:
        return None
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("basic "):
        return None
    staff_password = os.environ.get("PAC_STAFF_PASSWORD")
    try:
        decoded = base64.b64decode(header[6:]).decode("utf-8", "replace")
        user_part, supplied = decoded.split(":", 1) if ":" in decoded else ("", "")
        if hmac.compare_digest(supplied.encode(), password.encode()):
            role = "editor" if user_part.strip().lower() == "editor" else (
                "viewer" if user_part.strip().lower() in ("staff", "viewer") else "admin"
            )
            return {"id": 0, "username": user_part.strip() or role, "role": role, "must_change_password": False, "csrf_token": "", "_basic": True}
        if staff_password and hmac.compare_digest(supplied.encode(), staff_password.encode()):
            return {"id": 0, "username": user_part.strip() or "viewer", "role": "viewer", "must_change_password": False, "csrf_token": "", "_basic": True}
    except Exception:
        return None
    return None


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    method = request.method.upper()

    # Enforce Same-Origin on all state-changing requests first
    if method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin and origin.split("://", 1)[-1] != request.headers.get("host"):
            return _apply_security_headers(
                JSONResponse({"status": "error", "detail": "Cross-site request blocked"}, status_code=403)
            )

    raw_cookie = request.cookies.get(auth_service.SESSION_COOKIE_NAME)
    user = auth_service.resolve_session(DB_PATH, raw_cookie)
    if user is None:
        user = _basic_auth_user(request)

    if user is not None:
        request.state.pac_user = user
        request.state.pac_actor = (user["username"], user["role"])

    # Public routes needed to load setup/login UI & perform initial setup/login
    is_public_asset = (
        path in ("/login", "/setup", "/favicon.ico", "/api/auth/status")
        or (path.startswith("/static/") and not path.rstrip("/").endswith("index.html"))
    )
    is_public_auth_post = method == "POST" and path in ("/api/auth/setup", "/api/auth/login")

    if user is None and not (is_public_asset or is_public_auth_post):
        if path.startswith("/api/"):
            return _apply_security_headers(
                JSONResponse({"status": "error", "detail": "Authentication required"}, status_code=401)
            )
        target = "/setup" if auth_service.needs_setup(DB_PATH) else "/login"
        return _apply_security_headers(RedirectResponse(target, status_code=302))

    if user is not None:
        # Must-change-password lock after admin password reset
        if user.get("must_change_password") and path.startswith("/api/") and path not in (
            "/api/auth/status",
            "/api/auth/me",
            "/api/auth/change-password",
            "/api/auth/logout",
            "/api/auth/logout-all",
        ):
            return _apply_security_headers(
                JSONResponse(
                    {"status": "error", "detail": "You must change your password first.", "must_change_password": True},
                    status_code=403,
                )
            )

        # CSRF check on every cookie-authenticated state-changing request
        if method not in ("GET", "HEAD", "OPTIONS") and not user.get("_basic") and not is_public_auth_post:
            supplied_csrf = request.headers.get("x-csrf-token", "")
            expected_csrf = user.get("csrf_token", "")
            if not expected_csrf or not hmac.compare_digest(supplied_csrf.encode("utf-8"), expected_csrf.encode("utf-8")):
                return _apply_security_headers(
                    JSONResponse({"status": "error", "detail": "Missing or invalid CSRF token"}, status_code=403)
                )

        # Role enforcement on server for all /api/* routes
        if path.startswith("/api/") and not is_public_auth_post and path != "/api/auth/status":
            if not auth_service.check_role_allowed(user["role"], method, path):
                return _apply_security_headers(
                    JSONResponse(
                        {"status": "error", "detail": f"Role '{user['role']}' is not allowed to perform this action."},
                        status_code=403,
                    )
                )

    response = await call_next(request)
    return _apply_security_headers(response)


# ---------------------------------------------------------------------------
# Core API Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/stats")
def api_stats():
    """Database statistics, inbox count, trash count, and real status counts (active photos only)."""
    conn = _connect(DB_PATH)
    try:
        officer_count = conn.execute(
            "SELECT COUNT(DISTINCT person_id) FROM photos WHERE person_id != '' AND COALESCE(deleted_at, '') = ''"
        ).fetchone()[0]
        photo_count = conn.execute("SELECT COUNT(*) FROM photos WHERE COALESCE(deleted_at, '') = ''").fetchone()[0]
        unread_count = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE COALESCE(deleted_at, '') = '' AND (read_status IN ('', 'unread') OR read_status IS NULL)"
        ).fetchone()[0]
        read_count = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE COALESCE(deleted_at, '') = '' AND read_status IN ('read', 'auto')"
        ).fetchone()[0]
        review_count = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE COALESCE(deleted_at, '') = '' AND read_status = 'needs_review'"
        ).fetchone()[0]
        failed_count = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE COALESCE(deleted_at, '') = '' AND read_status = 'failed'"
        ).fetchone()[0]
        confirmed_count = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE COALESCE(deleted_at, '') = '' AND read_status = 'confirmed'"
        ).fetchone()[0]
        trash_count = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE COALESCE(deleted_at, '') != ''"
        ).fetchone()[0]
    finally:
        conn.close()

    off_info = offline_reader.is_offline_reader_ready()
    has_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    mode = os.environ.get("PAC_READER_MODE", READER_MODE).strip().lower()
    active_engine = "claude_vision" if (mode == "claude" or (mode == "auto" and has_key)) else "offline_ocr"
    inbox_count = len(photo_manager.list_inbox(RAW_DIR))
    return JSONResponse(
        {
            "officer_count": officer_count,
            "photo_count": photo_count,
            "inbox_count": inbox_count,
            "unread_count": unread_count,
            "read_count": read_count,
            "review_count": review_count,
            "failed_count": failed_count,
            "confirmed_count": confirmed_count,
            "api_key_configured": has_key,
            "offline_ready": off_info["ready"],
            "reader_engine": active_engine,
            "trash_count": trash_count,
        }
    )


# ---------------------------------------------------------------------------
# Backup & Restore
# ---------------------------------------------------------------------------

def _add_tree_to_zip(archive: zipfile.ZipFile, root: Path, prefix: str) -> None:
    if not root.is_dir():
        return
    for path in root.rglob("*"):
        if path.is_file():
            archive.write(path, f"{prefix}/{path.relative_to(root).as_posix()}")


def _make_backup_bytes() -> bytes:
    buffer = io.BytesIO()
    photos_root = ORGANIZED_DIR.parent
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for suffix in ("", "-wal", "-shm"):
            db_file = Path(str(DB_PATH) + suffix)
            if db_file.is_file():
                archive.write(db_file, f"database/pac_photos.db{suffix}")
        _add_tree_to_zip(archive, photos_root, "photos")
        _add_tree_to_zip(archive, THUMB_DIR, "thumbnails")
    return buffer.getvalue()


@app.get("/api/backup")
def api_backup():
    """Download a complete backup of the database, photos, and thumbnails."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    write_audit(DB_PATH, "backup_download", detail=f"stamp={stamp}")
    return Response(
        _make_backup_bytes(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="pac-photofinder-backup-{stamp}.zip"'},
    )


@app.post("/api/restore")
async def api_restore(request: Request, file: UploadFile = File(...), danger_pin: str = Form("")):
    """Restore a backup after saving a recoverable pre-restore backup."""
    actor = getattr(request.state, "pac_user", {}).get("username", "admin")
    try:
        auth_service.verify_danger_pin_if_enabled(DB_PATH, danger_pin)
    except PermissionError as exc:
        return JSONResponse({"status": "error", "detail": str(exc)}, status_code=403)
    content = await file.read()
    if len(content) > 500 * 1024 * 1024:
        return JSONResponse({"status": "error", "detail": "Backup is too large"}, status_code=400)
    photos_root = ORGANIZED_DIR.parent
    workspace_root = DB_PATH.parent
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = archive.namelist()
            db_arc = "database/pac_photos.db"
            if db_arc not in names:
                db_matches = [n for n in names if n.startswith("database/") and n.endswith(".db")]
                if not db_matches:
                    return JSONResponse({"status": "error", "detail": "Invalid backup: database is missing"}, status_code=400)
                db_arc = db_matches[0]
            for name in names:
                target = Path(name)
                if target.is_absolute() or ".." in target.parts:
                    return JSONResponse({"status": "error", "detail": "Invalid backup path"}, status_code=400)
            with tempfile.TemporaryDirectory(dir=str(workspace_root)) as staging:
                staging_path = Path(staging)
                archive.extractall(staging_path)
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                safety_dir = workspace_root / "backups" / f"before-restore-{stamp}"
                safety_dir.mkdir(parents=True, exist_ok=True)
                (safety_dir / "backup.zip").write_bytes(_make_backup_bytes())

                for current in (photos_root, THUMB_DIR):
                    if current.exists():
                        shutil.rmtree(current)
                photos_root.parent.mkdir(parents=True, exist_ok=True)
                if (staging_path / "photos").is_dir():
                    shutil.copytree(staging_path / "photos", photos_root, dirs_exist_ok=True)
                if (staging_path / "thumbnails").is_dir():
                    shutil.copytree(staging_path / "thumbnails", THUMB_DIR, dirs_exist_ok=True)
                shutil.copy2(staging_path / db_arc, DB_PATH)
                db_base = staging_path / db_arc
                for suffix in ("-wal", "-shm"):
                    source = Path(str(db_base) + suffix)
                    target = Path(str(DB_PATH) + suffix)
                    if source.exists():
                        shutil.copy2(source, target)
                    elif target.exists():
                        target.unlink()
        ensure_db_schema(DB_PATH)
        write_audit(DB_PATH, "restore_backup", detail=f"filename={file.filename}")
        return JSONResponse({"status": "ok", "message": "Backup restored"})
    except (zipfile.BadZipFile, OSError, shutil.Error) as exc:
        logger.exception("Restore failed")
        return JSONResponse({"status": "error", "detail": f"Restore failed: {exc}"}, status_code=400)


# ---------------------------------------------------------------------------
# Photo Uploading & Sync
# ---------------------------------------------------------------------------

@app.post("/api/upload-photos")
async def api_upload_photos(
    files: list[UploadFile] = File(...),
    class_id: int | None = Form(None),
):
    """Upload photos directly to photos/organized/unassigned/ and index them immediately."""
    ORGANIZED_DIR.mkdir(parents=True, exist_ok=True)
    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    incoming_dir = ORGANIZED_DIR / "unassigned"
    incoming_dir.mkdir(parents=True, exist_ok=True)
    saved, new_indexed, rejected = 0, 0, []

    for f in files:
        name = photo_manager.safe_filename(f.filename or "")
        if Path(name).suffix.lower() not in photo_manager.SUPPORTED_EXTENSIONS:
            rejected.append(f"{name}: unsupported type (use JPG, PNG, WEBP or TIF)")
            continue
        data = await f.read()
        if len(data) > MAX_UPLOAD:
            rejected.append(f"{name}: file too large")
            continue
        dest = photo_manager.unique_path(incoming_dir, name)
        dest.write_bytes(data)
        saved += 1

        rel = f"unassigned/{dest.name}"
        thumb_name = f"thumb_unassigned_{dest.name}.jpg"
        thumb_path = THUMB_DIR / thumb_name
        if not thumb_path.exists():
            photo_manager.create_thumbnail(dest, thumb_path)
        if database.record_photo(DB_PATH, "unassigned", dest.name, rel, thumb_name):
            new_indexed += 1
            if class_id is not None:
                with database._connect(DB_PATH) as conn:
                    exists = conn.execute("SELECT 1 FROM classes WHERE id = ?", (class_id,)).fetchone()
                    if exists:
                        conn.execute(
                            "UPDATE photos SET class_id = ? WHERE filepath = ? AND class_id IS NULL",
                            (class_id, rel),
                        )
                        conn.commit()

    write_audit(DB_PATH, "upload_photos", result_count=saved, detail=f"indexed={new_indexed}")
    return JSONResponse({"status": "ok", "saved": saved, "new_indexed": new_indexed, "rejected": rejected})


@app.post("/api/index-organized")
def api_index_organized():
    """Scan photos/organized/, generate thumbnails, index files, and prune missing."""
    try:
        new_count = photo_manager.sync_organized_directory(DB_PATH, ORGANIZED_DIR, THUMB_DIR)
        removed = photo_manager.prune_missing(DB_PATH, ORGANIZED_DIR)
        # Ensure new columns exist
        ensure_db_schema(DB_PATH)
        write_audit(DB_PATH, "sync_photos", result_count=new_count, detail=f"removed={removed}")
        return JSONResponse(
            {
                "status": "ok",
                "new_photos_indexed": new_count,
                "removed": removed,
                "stats": api_stats().body.decode(),
            }
        )
    except Exception as exc:
        logger.exception("Indexing failed")
        return JSONResponse({"status": "error", "detail": str(exc)}, status_code=500)


# ---------------------------------------------------------------------------
# Metadata Reading: Background processing & Progress
# ---------------------------------------------------------------------------

class ReadJobRequest(BaseModel):
    retry_failed: bool = False
    scope: str = "all_unread"  # all_unread | class | selected
    class_id: int | None = None
    photo_ids: list[int] | None = None
    daily_limit: int | None = None
    mode: str | None = None


def _start_read_job(
    retry_failed: bool = False,
    scope: str = "all_unread",
    class_id: int | None = None,
    photo_ids: list[int] | None = None,
    daily_limit: int = 0,
    mode: str | None = None,
):
    """Validate API key / engine, sync organized directory, and launch reader job."""
    global read_job_state
    with read_job_lock:
        if read_job_state["running"]:
            return JSONResponse(
                {"status": "busy", "message": "Reading job already in progress", **read_job_state}
            )
        read_job_state["running"] = True

    try:
        try:
            engine_name, process_fn, client = _resolve_reader_engine(mode_override=mode)
        except Exception as exc:
            msg = _sanitize_error(str(exc))
            with read_job_lock:
                read_job_state["running"] = False
                read_job_state["error"] = msg
                read_job_state["stop_reason"] = msg
            return JSONResponse({"status": "error", "detail": msg}, status_code=400)

        used_today, saved_limit = _get_daily_read_stats(DB_PATH)
        effective_limit = daily_limit if daily_limit > 0 else saved_limit
        if effective_limit > 0 and used_today >= effective_limit:
            with read_job_lock:
                read_job_state["running"] = False
                read_job_state["stop_reason"] = f"Daily limit reached ({used_today}/{effective_limit})"
            return JSONResponse(
                {"status": "error", "detail": f"Daily limit reached ({used_today}/{effective_limit})."},
                status_code=400,
            )

        ensure_db_schema(DB_PATH)
        photo_manager.sync_organized_directory(DB_PATH, ORGANIZED_DIR, THUMB_DIR)

        conn = _connect(DB_PATH)
        try:
            target_rows = _select_read_target_rows(
                conn,
                retry_failed=retry_failed,
                scope=scope,
                class_id=class_id,
                photo_ids=photo_ids,
            )
            pending_count = len(target_rows)
        finally:
            conn.close()

        if effective_limit > 0:
            pending_count = min(pending_count, max(0, effective_limit - used_today))

        if pending_count == 0:
            inbox_count = len(photo_manager.list_inbox(RAW_DIR))
            with read_job_lock:
                read_job_state["running"] = False
                read_job_state["total"] = 0
                read_job_state["processed"] = 0
                read_job_state["read_count"] = 0
                read_job_state["review_count"] = 0
                read_job_state["failed_count"] = 0
                read_job_state["eta_seconds"] = 0
            if retry_failed:
                msg = "No failed photos to retry."
            elif inbox_count > 0 and scope == "all_unread":
                msg = f"No unread photos in library ({inbox_count} in Inbox — open Inbox and click 'Read name/ID')."
            else:
                msg = "All photos in this scope are already read. None pending."
            return JSONResponse({"status": "ok", "message": msg, "total": 0, "inbox_count": inbox_count})

        t = threading.Thread(
            target=_background_read_worker,
            args=(DB_PATH, ORGANIZED_DIR, RAW_DIR, DEBUG_DIR, client, retry_failed, engine_name, process_fn),
            kwargs={"scope": scope, "class_id": class_id, "photo_ids": photo_ids, "daily_limit": daily_limit},
            daemon=True,
        )
        t.start()
        return JSONResponse(
            {
                "status": "started",
                "message": f"Reading {pending_count} photo(s) via {engine_name}…",
                "total": pending_count,
                "engine": engine_name,
                "scope": scope,
                "retry_failed": retry_failed,
            }
        )
    except Exception as exc:
        msg = _sanitize_error(f"{type(exc).__name__}: {exc}")
        with read_job_lock:
            read_job_state["running"] = False
            read_job_state["error"] = msg
        logger.exception("Failed to start metadata read: %s", msg)
        return JSONResponse({"status": "error", "detail": msg}, status_code=500)


@app.get("/api/read-estimate")
def api_read_estimate(
    scope: str = "all_unread",
    class_id: int | None = None,
    photo_ids: str = "",
    retry_failed: bool = False,
    mode: str | None = None,
):
    """Estimate target photo count, token cost, and daily limit before starting a read job."""
    parsed_ids = [int(x) for x in photo_ids.split(",") if x.strip().isdigit()] if photo_ids else None
    conn = _connect(DB_PATH)
    try:
        rows = _select_read_target_rows(
            conn,
            retry_failed=retry_failed,
            scope=scope,
            class_id=class_id,
            photo_ids=parsed_ids,
        )
    finally:
        conn.close()

    used_today, daily_limit = _get_daily_read_stats(DB_PATH)
    saved_mode = class_service.get_setting(DB_PATH, "reader_mode", "")
    eff_mode = (mode or os.environ.get("PAC_READER_MODE", "") or saved_mode or READER_MODE).strip().lower()
    has_key = bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())
    using_claude = (eff_mode == "claude") or (eff_mode == "auto" and has_key)
    key_missing = eff_mode == "claude" and not has_key
    est_tokens_per_photo = 1800 if using_claude else 0
    total = len(rows)
    effective_to_run = min(total, max(0, daily_limit - used_today)) if daily_limit > 0 else total
    return JSONResponse(
        {
            "scope": scope,
            "class_id": class_id,
            "pending_count": total,
            "effective_count": effective_to_run,
            "engine": "claude_vision" if using_claude else "offline_ocr",
            "key_missing": key_missing,
            "estimated_tokens": effective_to_run * est_tokens_per_photo,
            "daily_limit": daily_limit,
            "used_today": used_today,
            "remaining_today": max(0, daily_limit - used_today) if daily_limit > 0 else None,
        }
    )


@app.post("/api/read-metadata")
def api_start_read_metadata(
    retry_failed: bool = False,
    scope: str = "all_unread",
    class_id: int | None = None,
    body: ReadJobRequest | None = None,
):
    """Trigger background reading of unread photos (all unread, one class, or selected photos)."""
    if body is not None:
        return _start_read_job(
            retry_failed=body.retry_failed or retry_failed,
            scope=body.scope,
            class_id=body.class_id if body.class_id is not None else class_id,
            photo_ids=body.photo_ids,
            daily_limit=int(body.daily_limit or 0),
            mode=body.mode,
        )
    return _start_read_job(retry_failed=retry_failed, scope=scope, class_id=class_id)


@app.post("/api/retry-failed")
def api_retry_failed(class_id: int | None = None):
    """Retry all photos whose read_status is 'failed' (optionally scoped to one class)."""
    scope = "class" if class_id is not None else "all_unread"
    return _start_read_job(retry_failed=True, scope=scope, class_id=class_id)


@app.post("/api/inbox/read-metadata")
def api_inbox_read_metadata():
    """Move all Inbox (raw_incoming) photos into organized/unassigned, index them, and start reading."""
    items = photo_manager.list_inbox(RAW_DIR)
    if not items:
        return _start_read_job(retry_failed=False)

    incoming_dir = ORGANIZED_DIR / "unassigned"
    incoming_dir.mkdir(parents=True, exist_ok=True)
    moved = 0
    for it in items:
        src = photo_manager.inside(RAW_DIR, it["name"])
        if src is None or not src.is_file():
            continue
        dest = photo_manager.unique_path(incoming_dir, src.name)
        shutil.move(str(src), str(dest))
        (THUMB_DIR / "_inbox" / f"{src.name}.jpg").unlink(missing_ok=True)
        moved += 1

    ensure_db_schema(DB_PATH)
    photo_manager.sync_organized_directory(DB_PATH, ORGANIZED_DIR, THUMB_DIR)
    write_audit(DB_PATH, "inbox_to_read", result_count=moved)
    return _start_read_job(retry_failed=False)


@app.get("/api/read-progress")
def api_get_read_progress():
    """Poll the current background reading progress (done/total, rate, ETA, counts, tokens, per-class)."""
    per_class = _compute_per_class_read_counts(DB_PATH)
    with read_job_lock:
        total = read_job_state["total"]
        processed = read_job_state["processed"]
        pct = int((processed / total * 100)) if total > 0 else 100
        return JSONResponse(
            {
                "running": read_job_state["running"],
                "total": total,
                "processed": processed,
                "read_count": read_job_state["read_count"],
                "review_count": read_job_state["review_count"],
                "failed_count": read_job_state["failed_count"],
                "tokens_in": read_job_state["tokens_in"],
                "tokens_out": read_job_state["tokens_out"],
                "total_tokens": read_job_state["total_tokens"],
                "photos_per_min": read_job_state["photos_per_min"],
                "eta_seconds": read_job_state["eta_seconds"],
                "percent": pct,
                "current_file": read_job_state["current_file"],
                "stop_reason": read_job_state["stop_reason"],
                "error": read_job_state["error"],
                "per_class_counts": per_class,
            }
        )


def _serialize_photo_row(r: sqlite3.Row) -> dict[str, Any]:
    oid = r["officer_id"] or r["person_id"] or "unassigned"
    crop_path, json_path = _find_debug_files(DEBUG_DIR, r["id"], r["filename"])
    keys = r.keys()
    in_place = int(r["in_place"] or 0) if "in_place" in keys else 0
    full_url = (
        f"/api/photo-file/{r['id']}"
        if (in_place or str(r["filepath"] or "").startswith(("inplace/", "class_")))
        else f"/api/full-photo/{quote(oid, safe='')}/{quote(r['filename'], safe='')}"
    )
    return {
        "photo_id": r["id"],
        "officer_id": oid,
        "class_id": r["class_id"] if "class_id" in keys else None,
        "class_name": (r["class_name"] or "Unassigned") if "class_name" in keys else "Unassigned",
        "filename": r["filename"],
        "filepath": r["filepath"],
        "thumbnail_url": f"/api/thumbnail/{quote(r['thumbnail_path'], safe='')}",
        "full_url": full_url,
        "crop_url": f"/api/photos/{r['id']}/crop" if crop_path else "",
        "has_debug": bool(crop_path or json_path),
        "person_id": r["person_id"] or "",
        "person_name_khmer": r["person_name_khmer"] or "",
        "person_name_latin": r["person_name_latin"] or "",
        "person_name": r["person_name"] or "",
        "rank": r["rank"] or "",
        "raw_text": r["raw_text"] or "",
        "read_status": r["read_status"] or "unread",
        "read_reason": r["read_reason"] or "",
        "plate_source": r["plate_source"] or "",
        "read_at": r["read_at"] or "",
        "exif_taken_at": (r["exif_taken_at"] or "") if "exif_taken_at" in keys else "",
        "in_place": bool(in_place),
    }


@app.get("/api/photos")
def api_list_photos(status: str = "", class_id: int | None = None, limit: int = 200, offset: int = 0):
    """Return active (non-trashed) indexed photos with real status, class, names, and SQL pagination."""
    conn = _connect(DB_PATH)
    try:
        where_parts: list[str] = ["COALESCE(p.deleted_at, '') = ''"]
        args: list[Any] = []
        if status.strip():
            st = status.strip()
            if st == "unread":
                where_parts.append("COALESCE(NULLIF(p.read_status,''), 'unread') = 'unread'")
            else:
                where_parts.append("p.read_status = ?")
                args.append(st)
        if class_id is not None:
            where_parts.append("p.class_id = ?")
            args.append(int(class_id))
        where = "WHERE " + " AND ".join(where_parts)
        total = conn.execute(f"SELECT COUNT(*) FROM photos p {where}", args).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT p.id, p.officer_id, p.filename, p.filepath, p.thumbnail_path,
                   p.person_id, p.person_name, p.person_name_khmer, p.person_name_latin,
                   p.rank, p.raw_text, p.read_status, p.read_reason, p.plate_source, p.read_at,
                   p.class_id, COALESCE(c.name, 'Unassigned') AS class_name,
                   COALESCE(p.exif_taken_at, '') AS exif_taken_at,
                   COALESCE(p.in_place, 0) AS in_place
            FROM photos p
            LEFT JOIN classes c ON c.id = p.class_id
            {where}
            ORDER BY p.id ASC
            LIMIT ? OFFSET ?
            """,
            (*args, max(1, min(limit, 500)), max(0, offset)),
        ).fetchall()
        return JSONResponse({"total": total, "photos": [_serialize_photo_row(r) for r in rows]})
    finally:
        conn.close()


@app.get("/api/photos/{photo_id}/crop")
def api_photo_crop(photo_id: int, include_trashed: int = 0):
    """Serve the saved plate crop image used for reading this photo."""
    conn = _connect(DB_PATH)
    try:
        sql = "SELECT filename FROM photos WHERE id = ?" + ("" if include_trashed else " AND COALESCE(deleted_at, '') = ''")
        r = conn.execute(sql, (photo_id,)).fetchone()
        if not r:
            return JSONResponse({"error": "Photo not found"}, status_code=404)
        crop_path, _ = _find_debug_files(DEBUG_DIR, photo_id, r["filename"])
        if not crop_path or not crop_path.is_file():
            return JSONResponse({"error": "Plate crop not available"}, status_code=404)
        return FileResponse(crop_path, media_type="image/jpeg")
    finally:
        conn.close()


@app.get("/api/photos/{photo_id}/debug")
def api_photo_debug(photo_id: int):
    """Return full debug data for one photo: crop URL, raw reply JSON, parsed fields, saved DB row, error."""
    conn = _connect(DB_PATH)
    try:
        r = conn.execute(
            """
            SELECT p.id, p.officer_id, p.filename, p.filepath, p.thumbnail_path,
                   p.person_id, p.person_name, p.person_name_khmer, p.person_name_latin,
                   p.rank, p.raw_text, p.read_source, p.read_status, p.read_reason, p.plate_source, p.read_at,
                   p.class_id, COALESCE(c.name, 'Unassigned') AS class_name,
                   COALESCE(p.deleted_at, '') AS deleted_at
            FROM photos p LEFT JOIN classes c ON c.id = p.class_id WHERE p.id = ?
            """,
            (photo_id,),
        ).fetchone()
        if not r:
            return JSONResponse({"error": "Photo not found"}, status_code=404)
        crop_path, json_path = _find_debug_files(DEBUG_DIR, photo_id, r["filename"])
        debug_data = None
        if json_path and json_path.is_file():
            try:
                debug_data = json.loads(json_path.read_text(encoding="utf-8"))
            except Exception as exc:
                debug_data = {"parse_error": str(exc)}
        saved = dict(r)
        return JSONResponse(
            {
                "photo_id": photo_id,
                "saved": saved,
                "crop_url": f"/api/photos/{photo_id}/crop?include_trashed=1" if crop_path else "",
                "full_url": f"/api/photo-file/{photo_id}",
                "debug": debug_data,
            }
        )
    finally:
        conn.close()


@app.delete("/api/photos/{photo_id}")
def api_delete_photo(request: Request, photo_id: int):
    """Soft-delete one active photo into Trash (restorable; files/reads/tags preserved until purged)."""
    actor, _ = delete_routes.resolve_request_actor(request)
    conn = _connect(DB_PATH)
    try:
        r = conn.execute(
            "SELECT id, filename FROM photos WHERE id = ? AND COALESCE(deleted_at, '') = ''",
            (photo_id,),
        ).fetchone()
        if not r:
            return JSONResponse({"status": "error", "detail": "Photo not found"}, status_code=404)
    finally:
        conn.close()

    delete_service.soft_delete_photos(
        DB_PATH,
        photo_ids=[photo_id],
        actor=actor,
        write_audit_fn=write_audit,
    )
    return JSONResponse({"status": "ok", "trashed_photo_id": photo_id, "deleted_photo_id": photo_id, "filename": r["filename"]})


@app.post("/api/read-by-id")
async def api_read_by_id(
    request: Request,
    id: str = Query("", alias="id"),
    name: str = Query("", alias="name"),
):
    """Targeted Read by ID: Link photos whose ID or raw text matches the given ID."""
    target_id = id.strip()
    target_name = name.strip()

    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            body = await request.json()
            if isinstance(body, dict):
                target_id = (body.get("id") or target_id).strip()
                target_name = (body.get("name") or target_name).strip()
        except Exception:
            pass

    if not target_id:
        return JSONResponse(
            {"status": "error", "detail": "Officer ID is required for read-by-id"},
            status_code=400,
        )

    norm_id = normalize_id(target_id)
    conn = _connect(DB_PATH)
    try:
        all_photos = conn.execute(
            """
            SELECT id, filename, filepath, person_id, person_name, person_name_khmer,
                   person_name_latin, raw_text, read_status, officer_id
            FROM photos
            WHERE COALESCE(deleted_at, '') = ''
            """
        ).fetchall()

        matched_pids: list[int] = []
        for r in all_photos:
            if (
                normalize_id(r["person_id"]) == norm_id
                or normalize_id(r["officer_id"]) == norm_id
                or normalize_id(r["raw_text"]) == norm_id
                or norm_id in normalize_id(r["filename"])
            ):
                matched_pids.append(r["id"])

        canonical_id = norm_id or target_id
        if matched_pids:
            rows_by_id = {r["id"]: r for r in all_photos}
            for pid in matched_pids:
                r = rows_by_id[pid]
                new_oid, new_fname, new_fpath = _organize_photo_file(
                    ORGANIZED_DIR, r["officer_id"] or "unassigned", r["filename"], r["filepath"], canonical_id
                )
                conn.execute(
                    """
                    UPDATE photos
                    SET person_id = ?,
                        officer_id = ?,
                        filename = ?,
                        filepath = ?,
                        person_name = CASE WHEN person_name != '' THEN person_name ELSE ? END,
                        read_source = CASE WHEN read_source != '' THEN read_source ELSE 'read_by_id' END,
                        read_status = CASE WHEN read_status IN ('unread', '') THEN 'read' ELSE read_status END
                    WHERE id = ?
                    """,
                    (canonical_id, new_oid, new_fname, new_fpath, target_name, pid),
                )
            conn.commit()

        write_audit(
            DB_PATH,
            "read_by_id",
            query_id=canonical_id,
            result_count=len(matched_pids),
            detail=f"Read by ID linked {len(matched_pids)} photos",
        )

        results = _search_photos_core(DB_PATH, canonical_id)
        return JSONResponse(
            {
                "status": "ok",
                "officer_id": canonical_id,
                "matched_count": len(matched_pids),
                "results": results,
                "message": f"Read by ID matched {len(matched_pids)} photo(s) for {target_id}.",
            }
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Needs Review Page Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/review-photos")
def api_get_review_photos(limit: int = 50, offset: int = 0):
    """Return active photos with read_status='needs_review', including plate crop URL and reason."""
    conn = _connect(DB_PATH)
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE read_status = 'needs_review' AND COALESCE(deleted_at, '') = ''"
        ).fetchone()[0]
        rows = conn.execute(
            """
            SELECT p.id, p.officer_id, p.filename, p.filepath, p.thumbnail_path,
                   p.person_id, p.person_name, p.person_name_khmer, p.person_name_latin,
                   p.rank, p.raw_text, p.read_status, p.read_reason, p.plate_source, p.read_at,
                   p.class_id, COALESCE(c.name, 'Unassigned') AS class_name,
                   COALESCE(p.exif_taken_at, '') AS exif_taken_at,
                   COALESCE(p.in_place, 0) AS in_place
            FROM photos p
            LEFT JOIN classes c ON c.id = p.class_id
            WHERE p.read_status = 'needs_review' AND COALESCE(p.deleted_at, '') = ''
            ORDER BY p.id ASC
            LIMIT ? OFFSET ?
            """,
            (max(1, min(limit, 200)), max(0, offset)),
        ).fetchall()

        photos = [_serialize_photo_row(r) for r in rows]
        return JSONResponse({"total": total, "photos": photos})
    finally:
        conn.close()


class ConfirmReviewIn(BaseModel):
    person_id: str = ""
    person_name_khmer: str = ""
    person_name_latin: str = ""
    person_name: str = ""
    rank: str = ""


class UndoConfirmIn(BaseModel):
    person_id: str = ""
    person_name_khmer: str = ""
    person_name_latin: str = ""
    rank: str = ""
    read_status: str = "needs_review"
    read_reason: str = ""


@app.post("/api/photos/{photo_id}/undo-confirm")
def api_undo_confirm(photo_id: int, body: UndoConfirmIn):
    """Revert a manual confirmation in Needs Review mode."""
    display_name = body.person_name_khmer or body.person_name_latin
    name_norm = database.normalize_search_text(f"{body.person_name_khmer} {body.person_name_latin}")
    conn = _connect(DB_PATH)
    try:
        conn.execute(
            """
            UPDATE photos SET
                person_id = ?, person_name = ?, person_name_khmer = ?, person_name_latin = ?,
                rank = ?, name_search_norm = ?, read_status = ?, read_reason = ?
            WHERE id = ?
            """,
            (
                body.person_id,
                display_name,
                body.person_name_khmer,
                body.person_name_latin,
                body.rank,
                name_norm,
                body.read_status or "needs_review",
                body.read_reason,
                photo_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    write_audit(DB_PATH, "undo_confirm", query_id=str(photo_id), result_count=1)
    return JSONResponse({"status": "ok"})


@app.post("/api/review-photos/{photo_id}/confirm")
def api_confirm_review_photo(photo_id: int, body: ConfirmReviewIn):
    """Save user corrections for a photo, record in confirmed_corrections, and mark 'confirmed'."""
    pid = normalize_id(body.person_id) if re.search(r"[\u17E0-\u17E9]", body.person_id) else body.person_id.strip()
    kh = unicodedata.normalize("NFC", body.person_name_khmer or "").strip()
    lat = unicodedata.normalize("NFC", body.person_name_latin or "").strip()
    legacy_name = unicodedata.normalize("NFC", body.person_name or "").strip()
    rank = unicodedata.normalize("NFC", body.rank or "").strip()

    if not kh and not lat and legacy_name:
        if re.search(r"[\u1780-\u17FF]", legacy_name):
            kh = legacy_name
        else:
            lat = legacy_name

    display_name = kh or lat
    if not pid and not display_name:
        return JSONResponse({"status": "error", "detail": "Must provide an ID or Name to confirm"}, status_code=400)

    name_norm = database.normalize_search_text(f"{kh} {lat}")
    now_iso = datetime.now().isoformat(timespec="seconds")

    conn = _connect(DB_PATH)
    try:
        row = conn.execute(
            """
            SELECT id, officer_id, filename, filepath, person_id, person_name_khmer, person_name_latin,
                   rank, read_status, read_reason, COALESCE(in_place, 0) AS in_place
            FROM photos WHERE id = ? AND COALESCE(deleted_at, '') = ''
            """,
            (photo_id,),
        ).fetchone()
        if not row:
            return JSONResponse({"status": "error", "detail": "Photo not found"}, status_code=404)

        prev_state = {
            "person_id": row["person_id"] or "",
            "person_name_khmer": row["person_name_khmer"] or "",
            "person_name_latin": row["person_name_latin"] or "",
            "rank": row["rank"] or "",
            "read_status": row["read_status"] or "needs_review",
            "read_reason": row["read_reason"] or "",
        }
        if row["in_place"] or str(row["filepath"] or "").startswith(("class_", "inplace/")):
            new_oid, new_fname, new_fpath = (row["officer_id"] or "unassigned"), row["filename"], row["filepath"]
        else:
            new_oid, new_fname, new_fpath = _organize_photo_file(
                ORGANIZED_DIR, row["officer_id"] or "unassigned", row["filename"], row["filepath"], pid
            )

        conn.execute(
            """
            INSERT INTO confirmed_corrections (
                photo_id, filename, orig_person_id, orig_name_khmer, orig_name_latin,
                person_id, person_name_khmer, person_name_latin, rank, confirmed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                photo_id,
                row["filename"],
                row["person_id"] or "",
                row["person_name_khmer"] or "",
                row["person_name_latin"] or "",
                pid,
                kh,
                lat,
                rank,
                now_iso,
            ),
        )

        conn.execute(
            """
            UPDATE photos SET
                officer_id        = ?,
                filename          = ?,
                filepath          = ?,
                person_id         = ?,
                person_name       = ?,
                person_name_khmer = ?,
                person_name_latin = ?,
                rank              = ?,
                name_search_norm  = ?,
                read_status       = 'confirmed',
                read_source       = 'manual',
                read_reason       = '',
                read_at           = ?
            WHERE id = ?
            """,
            (new_oid, new_fname, new_fpath, pid, display_name, kh, lat, rank, name_norm, now_iso, photo_id),
        )
        conn.commit()
        write_audit(
            DB_PATH,
            "confirm_review",
            query_id=pid,
            query_name=display_name,
            result_count=1,
            detail=f"photo_id={photo_id}",
        )
        return JSONResponse({"status": "ok", "message": "Photo confirmed successfully", "prev_state": prev_state})
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Search on Photos Table (Exact & Fuzzy with rapidfuzz, Khmer digits -> 0-9)
# ---------------------------------------------------------------------------

def _find_cross_class_conflicts(conn: sqlite3.Connection, person_ids: list[str]) -> dict[str, list[str]]:
    """Return mapping of normalized person_id -> sorted list of class names when same ID spans >=2 classes."""
    clean_ids = [pid for pid in dict.fromkeys(person_ids) if pid]
    if not clean_ids:
        return {}
    placeholders = ",".join("?" for _ in clean_ids)
    rows = conn.execute(
        f"""
        SELECT DISTINCT p.person_id, COALESCE(c.name, 'Unassigned') AS class_name
        FROM photos p
        LEFT JOIN classes c ON c.id = p.class_id
        WHERE p.person_id IN ({placeholders}) AND COALESCE(p.deleted_at, '') = ''
        ORDER BY class_name COLLATE NOCASE ASC
        """,
        clean_ids,
    ).fetchall()
    by_id: dict[str, list[str]] = {}
    for r in rows:
        pid = str(r["person_id"] or "")
        cname = str(r["class_name"] or "Unassigned")
        by_id.setdefault(pid, [])
        if cname not in by_id[pid]:
            by_id[pid].append(cname)
    return {pid: cls_list for pid, cls_list in by_id.items() if len(cls_list) > 1}


def _search_photos_core(
    db_path: Path,
    raw_query: str,
    class_id: int | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Search photos by ID or name over indexed columns with optional class filter and pagination."""
    norm_q = normalize_text(raw_query)
    id_q = normalize_id(raw_query)
    if not norm_q:
        return []

    conn = _connect(db_path)
    try:
        cls_where = " AND p.class_id = ?" if class_id is not None else ""
        cls_args: list[Any] = [int(class_id)] if class_id is not None else []
        select_cols = """
            p.id, p.officer_id, p.filename, p.filepath, p.thumbnail_path,
            p.person_id, p.person_name, p.person_name_khmer, p.person_name_latin,
            p.rank, p.raw_text, p.read_status, p.read_reason, p.plate_source, p.read_at,
            p.name_search_norm, p.class_id, COALESCE(c.name, 'Unassigned') AS class_name,
            COALESCE(p.exif_taken_at, '') AS exif_taken_at,
            COALESCE(p.in_place, 0) AS in_place
        """

        # 1. Exact ID match via indexed SQL lookup first (handles Khmer digits ០-៩ -> 0-9)
        if id_q:
            exact_sql_rows = conn.execute(
                f"""
                SELECT {select_cols}
                FROM photos p
                LEFT JOIN classes c ON c.id = p.class_id
                WHERE COALESCE(p.deleted_at, '') = '' AND (p.person_id = ? OR p.officer_id = ?) {cls_where}
                ORDER BY p.id DESC
                LIMIT ? OFFSET ?
                """,
                (id_q, id_q, *cls_args, max(1, min(limit, 500)), max(0, offset)),
            ).fetchall()
            if exact_sql_rows:
                conflicts = _find_cross_class_conflicts(conn, [r["person_id"] or "" for r in exact_sql_rows])
                return _group_photo_rows(exact_sql_rows, match_type="id_exact", confidence=1.0, conflicts=conflicts)

        # 2. Exact Name match via indexed SQL lookup
        exact_name_rows = conn.execute(
            f"""
            SELECT {select_cols}
            FROM photos p
            LEFT JOIN classes c ON c.id = p.class_id
            WHERE COALESCE(p.deleted_at, '') = '' AND (p.name_search_norm = ? OR LOWER(p.person_name_khmer) = ? OR LOWER(p.person_name_latin) = ? OR LOWER(p.person_name) = ?) {cls_where}
            ORDER BY p.id DESC
            LIMIT ? OFFSET ?
            """,
            (norm_q, norm_q, norm_q, norm_q, *cls_args, max(1, min(limit, 500)), max(0, offset)),
        ).fetchall()
        if exact_name_rows:
            conflicts = _find_cross_class_conflicts(conn, [r["person_id"] or "" for r in exact_name_rows])
            return _group_photo_rows(exact_name_rows, match_type="name_exact", confidence=0.95, conflicts=conflicts)

        # 3. Lightweight candidate scan for separator-insensitive IDs & rapidfuzz matching (fast even at 10k+ rows)
        cand_rows = conn.execute(
            f"""
            SELECT p.id, p.officer_id, p.person_id, p.raw_text,
                   p.person_name, p.person_name_khmer, p.person_name_latin, p.name_search_norm
            FROM photos p
            WHERE COALESCE(p.deleted_at, '') = '' {cls_where}
            ORDER BY p.id DESC
            """,
            cls_args,
        ).fetchall()
        if not cand_rows:
            return []

        exact_norm_ids: list[int] = []
        if id_q:
            for cr in cand_rows:
                if (
                    normalize_id(cr["person_id"]) == id_q
                    or normalize_id(cr["officer_id"]) == id_q
                    or normalize_id(cr["raw_text"]) == id_q
                ):
                    exact_norm_ids.append(int(cr["id"]))
        if exact_norm_ids:
            page_ids = exact_norm_ids[max(0, offset): max(0, offset) + max(1, min(limit, 500))]
            if not page_ids:
                return []
            ph = ",".join("?" for _ in page_ids)
            full_rows = conn.execute(
                f"SELECT {select_cols} FROM photos p LEFT JOIN classes c ON c.id = p.class_id WHERE p.id IN ({ph}) ORDER BY p.id DESC",
                page_ids,
            ).fetchall()
            conflicts = _find_cross_class_conflicts(conn, [r["person_id"] or "" for r in full_rows])
            return _group_photo_rows(full_rows, match_type="id_exact", confidence=1.0, conflicts=conflicts)

        skel_re = re.compile(r"[\u17B6-\u17D3\s.\-\[\]\(\)]+")
        q_skel = skel_re.sub("", norm_q)
        fuzzy_hits: list[tuple[float, int]] = []
        for cr in cand_rows:
            norm_id = normalize_id(cr["person_id"] or cr["officer_id"])
            score_id = 0.0
            if id_q and norm_id:
                if id_q in norm_id:
                    score_id = 92.0
                elif fuzz:
                    score_id = fuzz.WRatio(id_q, norm_id)

            score_name = 0.0
            for raw_t in (cr["name_search_norm"], cr["person_name_khmer"], cr["person_name_latin"], cr["person_name"]):
                tgt = normalize_text(raw_t)
                if not tgt:
                    continue
                if norm_q in tgt:
                    score_name = max(score_name, 92.0)
                elif fuzz:
                    score_name = max(score_name, fuzz.WRatio(norm_q, tgt))
                    if len(norm_q) >= 3 and len(tgt) >= 3:
                        score_name = max(score_name, fuzz.partial_ratio(norm_q, tgt) * 0.94)
                    if q_skel and len(q_skel) >= 3:
                        t_skel = skel_re.sub("", tgt)
                        if q_skel in t_skel:
                            score_name = max(score_name, 88.0)
                        elif len(t_skel) >= 3:
                            score_name = max(score_name, fuzz.partial_ratio(q_skel, t_skel) * 0.88)

            best_score = max(score_id, score_name)
            if best_score >= FUZZY_THRESHOLD:
                fuzzy_hits.append((best_score, int(cr["id"])))

        if fuzzy_hits:
            fuzzy_hits.sort(key=lambda t: t[0], reverse=True)
            top_score = fuzzy_hits[0][0]
            page_ids = [item[1] for item in fuzzy_hits[max(0, offset): max(0, offset) + max(1, min(limit, 500))]]
            if not page_ids:
                return []
            ph = ",".join("?" for _ in page_ids)
            full_rows = conn.execute(
                f"SELECT {select_cols} FROM photos p LEFT JOIN classes c ON c.id = p.class_id WHERE p.id IN ({ph})",
                page_ids,
            ).fetchall()
            by_id = {int(r["id"]): r for r in full_rows}
            ordered_rows = [by_id[pid] for pid in page_ids if pid in by_id]
            conflicts = _find_cross_class_conflicts(conn, [r["person_id"] or "" for r in ordered_rows])
            return _group_photo_rows(
                ordered_rows,
                match_type="name_fuzzy",
                confidence=round(top_score / 100, 4),
                conflicts=conflicts,
            )

        return []
    finally:
        conn.close()


def _group_photo_rows(
    rows: list[sqlite3.Row],
    match_type: str,
    confidence: float,
    conflicts: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """Group rows by person into candidate groups with class info and cross-class duplicate flags."""
    groups: dict[str, dict[str, Any]] = {}
    conflicts_map = conflicts or {}
    for r in rows:
        kh = (r["person_name_khmer"] or "").strip()
        lat = (r["person_name_latin"] or "").strip()
        display_name = kh or lat or (r["person_name"] or "").strip() or "Not read"
        pid = (r["person_id"] or "").strip()
        cls_id = r["class_id"] if "class_id" in r.keys() else None
        cls_name = (r["class_name"] or "Unassigned") if "class_name" in r.keys() else "Unassigned"
        key = f"{pid}::cls={cls_id}" if pid else (
            f"{display_name}::cls={cls_id}" if display_name != "Not read" else f"photo_{r['id']}"
        )
        conflict_classes = conflicts_map.get(pid, []) if pid else []
        if key not in groups:
            groups[key] = {
                "officer_id": pid or (r["officer_id"] if r["officer_id"] != "unassigned" else "") or "Unassigned",
                "name": display_name,
                "name_khmer": kh,
                "name_latin": lat,
                "rank": r["rank"] or "",
                "squad": cls_name,
                "class_id": cls_id,
                "class_name": cls_name,
                "conflict_classes": conflict_classes,
                "duplicate_class_warning": (
                    f"Possible duplicate person or wrong read (ID appears in classes: {', '.join(conflict_classes)})"
                    if len(conflict_classes) > 1
                    else ""
                ),
                "match_type": match_type,
                "confidence": confidence,
                "photos": [],
            }
        groups[key]["photos"].append(_serialize_photo_row(r))
    return list(groups.values())


@app.get("/api/search")
def api_search(q: str = "", squad: str = "", class_id: int | None = None, limit: int = 100, offset: int = 0):
    """Search photos by person ID or name with class filter, plus matching class names."""
    resolved_cid = class_id
    if resolved_cid is None and squad.strip():
        if squad.strip().isdigit():
            resolved_cid = int(squad.strip())
        else:
            matches = [
                c for c in class_service.list_classes_with_counts(DB_PATH, query=squad)
                if c["name_normalized"] == class_service.normalize_class_name(squad)
            ]
            if matches:
                resolved_cid = int(matches[0]["id"])
    results = _search_photos_core(DB_PATH, q, class_id=resolved_cid, limit=limit, offset=offset)
    matching_classes = class_service.list_classes_with_counts(DB_PATH, query=q) if q.strip() else []
    write_audit(DB_PATH, "search", query_name=q, result_count=len(results), detail=f"class_id={resolved_cid or squad}")
    return JSONResponse({"results": results, "matching_classes": matching_classes})


@app.get("/api/search-by-id/{officer_id}")
def api_search_by_id(officer_id: str, class_id: int | None = None):
    """Look up photos by exact ID on the photos table (supports cross-class flagging)."""
    results = _search_photos_core(DB_PATH, officer_id, class_id=class_id)
    write_audit(DB_PATH, "search_by_id", query_id=officer_id, result_count=len(results))
    if not results:
        return JSONResponse({"status": "error", "detail": "Officer not found"}, status_code=404)
    return JSONResponse({"result": results[0]})


@app.get("/api/match")
def api_match(id: str = "", name: str = "", limit: int = 50, offset: int = 0):
    """Matching endpoint: reads ID and/or name, returning photos with confidence."""
    qid = id.strip() or None
    qname = name.strip() or None
    if not qid and not qname:
        return JSONResponse(
            {"status": "error", "detail": "Provide at least one of 'id' or 'name' query parameters."},
            status_code=422,
        )

    # Search by ID and Name
    conn = _connect(DB_PATH)
    try:
        rows = conn.execute(
            """
            SELECT id, officer_id, filename, filepath, thumbnail_path,
                   person_id, person_name, person_name_khmer, person_name_latin,
                   raw_text, name_search_norm, read_status
            FROM photos
            ORDER BY id DESC
            """
        ).fetchall()

        def _row_name(r):
            return (r["person_name_khmer"] or r["person_name_latin"] or r["person_name"] or "").strip()

        def _row_id(r):
            pid = r["person_id"] or ""
            if pid:
                return pid
            oid = r["officer_id"] or ""
            return "" if oid.lower() == "unassigned" else oid

        id_matches = [r for r in rows if qid and normalize_id(_row_id(r)) == normalize_id(qid)]
        name_matches = [
            r for r in rows
            if qname and normalize_text(qname) in {
                normalize_text(r["person_name_khmer"]),
                normalize_text(r["person_name_latin"]),
                normalize_text(r["person_name"]),
                normalize_text(r["name_search_norm"]),
            } - {""}
        ]

        # Conflict check
        if qid and qname and id_matches and name_matches:
            id_pids = {r["person_id"] for r in id_matches}
            name_pids = {r["person_id"] for r in name_matches}
            if not id_pids & name_pids:
                candidates = [
                    {"id": r["person_id"], "name": r["person_name"]}
                    for r in (id_matches[:1] + name_matches[:1])
                ]
                write_audit(DB_PATH, "match_conflict", query_id=qid, query_name=qname)
                return JSONResponse(
                    {
                        "conflict": True,
                        "candidates": candidates,
                        "photos": [],
                        "total": 0,
                    }
                )

        selected_matches = id_matches if id_matches else name_matches
        match_type = "id_exact" if id_matches else "name_exact"
        conf = 1.0 if id_matches else 0.95

        # Fallback to fuzzy name match if no exact match
        if not selected_matches and qname and fuzz:
            norm_q = normalize_text(qname)
            for r in rows:
                score = fuzz.WRatio(norm_q, normalize_text(_row_name(r)))
                if score >= FUZZY_THRESHOLD:
                    selected_matches.append(r)
            match_type = "name_fuzzy"
            conf = 0.85

        if not selected_matches:
            write_audit(DB_PATH, "match_none", query_id=qid, query_name=qname, result_count=0)
            return JSONResponse(
                {"person": None, "photos": [], "candidates": [], "conflict": False, "total": 0}
            )

        # Build candidate check: if several distinct people match, return candidates
        distinct_people = {(_row_id(r), _row_name(r)) for r in selected_matches}
        if len(distinct_people) > 1 and not qid:
            candidates = [{"id": p[0], "name": p[1]} for p in distinct_people]
            write_audit(DB_PATH, "match_ambiguous", query_name=qname, result_count=len(candidates))
            return JSONResponse(
                {
                    "person": None,
                    "photos": [],
                    "candidates": candidates,
                    "conflict": False,
                    "total": 0,
                }
            )

        target_row = selected_matches[0]
        person = {"id": _row_id(target_row), "name": _row_name(target_row)}
        paginated = selected_matches[offset : offset + limit]

        photo_list = []
        for r in paginated:
            oid = r["officer_id"] or r["person_id"] or "unassigned"
            photo_list.append(
                {
                    "photo_id": r["id"],
                    "path": r["filepath"],
                    "filename": r["filename"],
                    "thumbnail_url": f"/api/thumbnail/{quote(r['thumbnail_path'], safe='')}",
                    "full_url": f"/api/full-photo/{quote(oid, safe='')}/{quote(r['filename'], safe='')}",
                    "taken_at": None,
                    "match_type": match_type,
                    "confidence": conf,
                }
            )

        write_audit(DB_PATH, f"match_{match_type}", query_id=qid, query_name=qname, result_count=len(selected_matches))
        return JSONResponse(
            {
                "person": person,
                "photos": photo_list,
                "candidates": [],
                "conflict": False,
                "total": len(selected_matches),
            }
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# File Serving
# ---------------------------------------------------------------------------

@app.get("/api/thumbnail/{filename:path}")
def api_thumbnail(filename: str):
    """Serve a cached thumbnail image."""
    p = photo_manager.inside(THUMB_DIR, filename)
    if p is None or not p.is_file():
        return JSONResponse({"error": "Thumbnail not found"}, status_code=404)
    return FileResponse(p, media_type="image/jpeg")


@app.get("/api/full-photo/{officer_id}/{filename:path}")
def api_full_photo(officer_id: str, filename: str):
    """Serve the original high-resolution photo from inside photos/organized."""
    if not photo_manager.valid_officer_id(officer_id):
        return JSONResponse({"error": "Photo not found"}, status_code=404)
    p = photo_manager.inside(ORGANIZED_DIR, officer_id, filename)
    if p is None or not p.is_file() or p.suffix.lower() not in photo_manager.SUPPORTED_EXTENSIONS:
        return JSONResponse({"error": "Photo not found"}, status_code=404)
    return FileResponse(p, media_type=media_type(p), content_disposition_type="inline", filename=p.name)


@app.get("/api/photo-file/{photo_id}")
def api_photo_by_id(photo_id: int):
    """Directly serve an original photo using its database ID (supports copied and in-place files)."""
    conn = _connect(DB_PATH)
    try:
        r = conn.execute(
            "SELECT officer_id, filepath, filename, source_path, COALESCE(in_place, 0) AS in_place FROM photos WHERE id = ?",
            (photo_id,),
        ).fetchone()
        if not r:
            return JSONResponse({"error": "Photo not found"}, status_code=404)
        p = class_service.resolve_original_photo_path(r, ORGANIZED_DIR, RAW_DIR)
        if p is None or not p.is_file() or p.suffix.lower() not in photo_manager.SUPPORTED_EXTENSIONS:
            return JSONResponse({"error": "File missing on disk"}, status_code=404)
        return FileResponse(p, media_type=media_type(p), content_disposition_type="inline", filename=p.name)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Officers / People List
# ---------------------------------------------------------------------------

@app.get("/api/officers")
def api_officers(q: str = "", limit: int = 5000):
    """Distinct people extracted from indexed photos for the assign and search pickers."""
    conn = _connect(DB_PATH)
    try:
        sql = """
            SELECT person_id AS id, person_name AS name, '' AS rank, '' AS squad, COUNT(*) AS photos
            FROM photos
            WHERE person_id != ''
        """
        args = []
        if q.strip():
            pat = f"%{q.strip()}%"
            sql += " AND (person_id LIKE ? OR person_name LIKE ?)"
            args.extend([pat, pat])
        sql += " GROUP BY person_id ORDER BY person_id LIMIT ?"
        args.append(max(1, min(limit, 10000)))

        rows = conn.execute(sql, args).fetchall()
        return JSONResponse({"officers": [dict(r) for r in rows]})
    finally:
        conn.close()


class EditOfficerIn(BaseModel):
    name: str
    rank: str = ""
    squad: str = ""


@app.put("/api/officers/{officer_id}")
def api_edit_officer(officer_id: str, body: EditOfficerIn):
    """Update a person's name across all their indexed photos."""
    name = body.name.strip()
    if not name:
        return JSONResponse({"status": "error", "detail": "Name cannot be empty"}, status_code=400)
    ok = database.update_officer(DB_PATH, officer_id, name, rank=body.rank, squad=body.squad)
    conn = _connect(DB_PATH)
    try:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE person_id = ? OR officer_id = ?",
            (officer_id, officer_id),
        ).fetchone()[0]
    finally:
        conn.close()
    write_audit(DB_PATH, "edit_officer", query_id=officer_id, query_name=name, result_count=cnt if ok else 0)
    return JSONResponse({"status": "ok", "updated_photos": cnt if ok else 0})


# ---------------------------------------------------------------------------
# Inbox (Unsorted raw photos)
# ---------------------------------------------------------------------------

@app.get("/api/inbox")
def api_inbox(offset: int = 0, limit: int = 300):
    """Unsorted photos waiting in photos/raw_incoming, in shooting order."""
    items = photo_manager.list_inbox(RAW_DIR)
    page = items[max(0, offset) : max(0, offset) + max(1, min(limit, 1000))]
    for it in page:
        q = quote(it["name"], safe="")
        it["thumb_url"] = f"/api/inbox-thumb/{q}"
        it["full_url"] = f"/api/inbox-file/{q}"
    return JSONResponse({"total": len(items), "files": page})


@app.get("/api/inbox-thumb/{name:path}")
def api_inbox_thumb(name: str):
    t = photo_manager.inbox_thumb(RAW_DIR, THUMB_DIR, name)
    if t is None:
        return JSONResponse({"error": "Not found"}, status_code=404)
    return FileResponse(t, media_type="image/jpeg")


@app.get("/api/inbox-file/{name:path}")
def api_inbox_file(name: str):
    p = photo_manager.inside(RAW_DIR, name)
    if p is None or not p.is_file() or p.suffix.lower() not in photo_manager.SUPPORTED_EXTENSIONS:
        return JSONResponse({"error": "Not found"}, status_code=404)
    return FileResponse(p, media_type=media_type(p), content_disposition_type="inline", filename=p.name)


@app.delete("/api/inbox/{name:path}")
def api_inbox_delete(name: str):
    """Permanently delete one unmatched photo from the inbox."""
    p = photo_manager.inside(RAW_DIR, name)
    if p is None or not p.is_file() or p.suffix.lower() not in photo_manager.SUPPORTED_EXTENSIONS:
        return JSONResponse({"status": "error", "detail": "Photo not found"}, status_code=404)
    p.unlink()
    (THUMB_DIR / "_inbox" / f"{p.name}.jpg").unlink(missing_ok=True)
    write_audit(DB_PATH, "delete_inbox_photo", detail=f"filename={p.name}")
    return JSONResponse({"status": "ok", "deleted": p.name})


@app.post("/api/inbox/upload")
async def api_inbox_upload(files: list[UploadFile] = File(...)):
    """Upload photos straight into the inbox."""
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    saved, rejected = 0, []
    for f in files:
        name = photo_manager.safe_filename(f.filename or "")
        if Path(name).suffix.lower() not in photo_manager.SUPPORTED_EXTENSIONS:
            rejected.append(f"{name}: unsupported type (use JPG, PNG or WEBP)")
            continue
        data = await f.read()
        if len(data) > MAX_UPLOAD:
            rejected.append(f"{name}: file too large")
            continue
        photo_manager.unique_path(RAW_DIR, name).write_bytes(data)
        saved += 1
    write_audit(DB_PATH, "inbox_upload", result_count=saved)
    return JSONResponse({"status": "ok", "saved": saved, "rejected": rejected})


class AssignIn(BaseModel):
    files: list[str]
    officer_id: str


@app.post("/api/inbox/assign")
def api_inbox_assign(body: AssignIn):
    """Move selected inbox photos into photos/organized/<person_id>/ and index them without roster restrictions."""
    person_id = body.officer_id.strip()
    if not photo_manager.valid_officer_id(person_id):
        return JSONResponse({"status": "error", "detail": "Invalid officer/person ID"}, status_code=400)
    try:
        moved, problems = photo_manager.assign_inbox_files(
            DB_PATH, RAW_DIR, ORGANIZED_DIR, THUMB_DIR, person_id, body.files
        )
        # Update person_id on assigned photos
        conn = _connect(DB_PATH)
        try:
            conn.execute(
                "UPDATE photos SET person_id = ? WHERE officer_id = ? AND (person_id = '' OR person_id IS NULL)",
                (person_id, person_id),
            )
            conn.commit()
        finally:
            conn.close()

        write_audit(DB_PATH, "assign_inbox", query_id=person_id, result_count=moved)
        return JSONResponse({"status": "ok", "moved": moved, "problems": problems})
    except Exception as exc:
        logger.exception("Assign failed")
        return JSONResponse({"status": "error", "detail": str(exc)}, status_code=500)


# ---------------------------------------------------------------------------
# Dashboard UI
# ---------------------------------------------------------------------------

@app.get("/")
@app.get("/login")
@app.get("/setup")
def dashboard():
    """Serve the single-page app shell (shows setup/login screen when unauthenticated)."""
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html")


@app.get("/favicon.ico")
def favicon():
    """Serve the PAC crest logo for legacy browser /favicon.ico requests."""
    logo = STATIC_DIR / "pac-logo.png"
    if logo.is_file():
        return FileResponse(logo, media_type="image/png")
    return JSONResponse({"error": "Not found"}, status_code=404)


@app.get("/static/{asset_path:path}")
def static_asset(asset_path: str):
    """Serve public UI assets (logo and offline Khmer fonts) safely from static/, never index.html."""
    if Path(asset_path).name.lower() == "index.html":
        return JSONResponse({"error": "Asset not found"}, status_code=404)
    p = photo_manager.inside(STATIC_DIR, asset_path)
    if p is None or not p.is_file():
        return JSONResponse({"error": "Asset not found"}, status_code=404)
    ext = p.suffix.lower()
    mtype = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".svg": "image/svg+xml",
        ".ico": "image/x-icon",
        ".ttf": "font/ttf",
        ".woff2": "font/woff2",
        ".woff": "font/woff",
    }.get(ext, "application/octet-stream")
    return FileResponse(p, media_type=mtype)


if __name__ == "__main__":
    uvicorn.run(
        "app:app",
        host=os.environ.get("PAC_HOST", "127.0.0.1"),
        port=int(os.environ.get("PAC_PORT", "8000")),
        log_level="info",
    )
