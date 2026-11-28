"""Class management, bulk import, people summary, and export helpers for PAC-PhotoFinder."""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import unicodedata
import uuid
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

import claude_reader
import database
import photo_manager

SUPPORTED_IMPORT_EXTENSIONS: set[str] = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}
_ZW_RE = re.compile(r"[\u200b-\u200f\ufeff\u2060\u00ad]")
_WS_RE = re.compile(r"\s+")
_WIN_INVALID_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def normalize_class_name(name: str) -> str:
    """Normalize a class name: Unicode NFC, zero-width removed, trimmed, collapsed spaces, casefolded."""
    s = unicodedata.normalize("NFC", name or "")
    s = _ZW_RE.sub("", s)
    s = _WS_RE.sub(" ", s).strip()
    return s.casefold()


def clean_class_display_name(name: str) -> str:
    """Clean display class name without changing case."""
    s = unicodedata.normalize("NFC", name or "")
    s = _ZW_RE.sub("", s)
    return _WS_RE.sub(" ", s).strip()


def compute_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest of a file in streaming chunks."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def extract_exif_taken_at(path: Path) -> str:
    """Extract original EXIF capture date as ISO string if present, else empty string."""
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            if not exif:
                return ""
            # 36867 = DateTimeOriginal, 36868 = DateTimeDigitized, 306 = DateTime
            for tag in (36867, 36868, 306):
                raw = exif.get(tag)
                if raw:
                    val = str(raw).strip()
                    # Convert "YYYY:MM:DD HH:MM:SS" to "YYYY-MM-DD HH:MM:SS"
                    if len(val) >= 10 and val[4] == ":" and val[7] == ":":
                        val = val[:4] + "-" + val[5:7] + "-" + val[8:]
                    return val
    except Exception:
        return ""
    return ""


def _connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    return conn


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def get_setting(db_path: str | Path, key: str, default: str = "") -> str:
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else default
    finally:
        conn.close()


def set_setting(db_path: str | Path, key: str, value: str) -> None:
    conn = _connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, str(value), _utc_now()),
        )
        conn.commit()
    finally:
        conn.close()


def ensure_unassigned_class(conn: sqlite3.Connection) -> int:
    norm = normalize_class_name("Unassigned")
    row = conn.execute("SELECT id FROM classes WHERE name_normalized = ?", (norm,)).fetchone()
    if row is not None:
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO classes (name, name_normalized, created_at, notes) VALUES (?, ?, ?, ?)",
        ("Unassigned", norm, _utc_now(), "Default class for unassigned photos"),
    )
    return int(cur.lastrowid)


def check_class_name_exists(db_path: str | Path, name: str) -> dict[str, Any]:
    """Check if a normalized class name already exists."""
    display = clean_class_display_name(name)
    norm = normalize_class_name(display)
    if not norm:
        return {"exists": False, "class_id": None, "name": "", "name_normalized": ""}
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT id, name, name_normalized, batch_year, notes FROM classes WHERE name_normalized = ?",
            (norm,),
        ).fetchone()
        if row is None:
            return {"exists": False, "class_id": None, "name": display, "name_normalized": norm}
        return {
            "exists": True,
            "class_id": int(row["id"]),
            "name": str(row["name"]),
            "name_normalized": str(row["name_normalized"]),
            "batch_year": str(row["batch_year"] or ""),
            "notes": str(row["notes"] or ""),
        }
    finally:
        conn.close()


def get_or_create_class_conn(
    conn: sqlite3.Connection,
    name: str,
    notes: str = "",
    batch_year: str = "",
) -> tuple[int, str, bool]:
    display = clean_class_display_name(name)
    if not display:
        display = "Unassigned"
    norm = normalize_class_name(display)
    row = conn.execute("SELECT id, name FROM classes WHERE name_normalized = ?", (norm,)).fetchone()
    if row is not None:
        return int(row["id"]), str(row["name"]), False
    now = _utc_now()
    cur = conn.execute(
        "INSERT INTO classes (name, name_normalized, created_at, updated_at, batch_year, notes) VALUES (?, ?, ?, ?, ?, ?)",
        (display, norm, now, now, (batch_year or "").strip(), notes or ""),
    )
    return int(cur.lastrowid), display, True


def create_class(
    db_path: str | Path,
    name: str,
    notes: str = "",
    batch_year: str = "",
) -> dict[str, Any]:
    display = clean_class_display_name(name)
    if not display:
        raise ValueError("Class name cannot be empty.")
    norm = normalize_class_name(display)
    conn = _connect(db_path)
    try:
        existing = conn.execute("SELECT id, name FROM classes WHERE name_normalized = ?", (norm,)).fetchone()
        if existing is not None:
            raise ValueError(f"Class '{existing['name']}' already exists.")
        now = _utc_now()
        cur = conn.execute(
            "INSERT INTO classes (name, name_normalized, created_at, updated_at, batch_year, notes) VALUES (?, ?, ?, ?, ?, ?)",
            (display, norm, now, now, (batch_year or "").strip(), notes or ""),
        )
        cid = int(cur.lastrowid)
        conn.commit()
        row = conn.execute("SELECT * FROM classes WHERE id = ?", (cid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def list_classes_with_counts(db_path: str | Path, query: str = "") -> list[dict[str, Any]]:
    norm_q = normalize_class_name(query)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT
                c.id,
                c.name,
                c.name_normalized,
                c.created_at,
                COALESCE(NULLIF(c.updated_at, ''), c.created_at) AS updated_at,
                COALESCE(c.last_imported_at, '') AS last_imported_at,
                COALESCE(c.batch_year, '') AS batch_year,
                c.notes,
                COUNT(p.id) AS total_count,
                SUM(CASE WHEN COALESCE(NULLIF(p.read_status, ''), 'unread') IN ('read', 'confirmed') THEN 1 ELSE 0 END) AS read_count,
                SUM(CASE WHEN p.read_status = 'confirmed' THEN 1 ELSE 0 END) AS confirmed_count,
                SUM(CASE WHEN p.read_status = 'needs_review' THEN 1 ELSE 0 END) AS needs_review_count,
                SUM(CASE WHEN p.read_status = 'failed' THEN 1 ELSE 0 END) AS failed_count,
                SUM(CASE WHEN p.id IS NOT NULL AND COALESCE(NULLIF(p.read_status, ''), 'unread') = 'unread' THEN 1 ELSE 0 END) AS unread_count
            FROM classes c
            LEFT JOIN photos p ON p.class_id = c.id AND COALESCE(p.deleted_at, '') = ''
            GROUP BY c.id
            ORDER BY CASE WHEN c.name_normalized = 'unassigned' THEN 0 ELSE 1 END, c.name COLLATE NOCASE ASC
            """
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            for k in ("total_count", "read_count", "confirmed_count", "needs_review_count", "failed_count", "unread_count"):
                item[k] = int(item[k] or 0)
            if norm_q and norm_q not in (item["name_normalized"] or ""):
                continue
            out.append(item)
        return out
    finally:
        conn.close()


def rename_class(
    db_path: str | Path,
    class_id: int,
    new_name: str,
    notes: str | None = None,
    batch_year: str | None = None,
) -> dict[str, Any]:
    display = clean_class_display_name(new_name)
    if not display:
        raise ValueError("New class name cannot be empty.")
    norm = normalize_class_name(display)
    conn = _connect(db_path)
    try:
        cur_row = conn.execute("SELECT * FROM classes WHERE id = ?", (class_id,)).fetchone()
        if cur_row is None:
            raise LookupError("Class not found.")
        if cur_row["name_normalized"] == "unassigned" and norm != "unassigned":
            raise ValueError("Cannot rename the default 'Unassigned' class.")
        dup = conn.execute(
            "SELECT id, name FROM classes WHERE name_normalized = ? AND id != ?",
            (norm, class_id),
        ).fetchone()
        if dup is not None:
            raise ValueError(f"Another class '{dup['name']}' already uses this name.")
        new_notes = cur_row["notes"] if notes is None else notes
        new_batch = (cur_row["batch_year"] if "batch_year" in cur_row.keys() else "") if batch_year is None else batch_year
        conn.execute(
            "UPDATE classes SET name = ?, name_normalized = ?, notes = ?, batch_year = ?, updated_at = ? WHERE id = ?",
            (display, norm, new_notes, (new_batch or "").strip(), _utc_now(), class_id),
        )
        conn.commit()
        return dict(conn.execute("SELECT * FROM classes WHERE id = ?", (class_id,)).fetchone())
    finally:
        conn.close()


def merge_classes(db_path: str | Path, source_class_ids: list[int], target_class_id: int) -> dict[str, Any]:
    src_ids = [int(x) for x in dict.fromkeys(source_class_ids) if int(x) != int(target_class_id)]
    if not src_ids:
        raise ValueError("Select at least one source class different from target class.")
    conn = _connect(db_path)
    try:
        target = conn.execute("SELECT * FROM classes WHERE id = ?", (target_class_id,)).fetchone()
        if target is None:
            raise LookupError("Target class not found.")
        moved_total = 0
        deleted_names: list[str] = []
        for sid in src_ids:
            srow = conn.execute("SELECT * FROM classes WHERE id = ?", (sid,)).fetchone()
            if srow is None:
                continue
            cur = conn.execute(
                "UPDATE photos SET class_id = ? WHERE class_id = ?",
                (target_class_id, sid),
            )
            moved_total += int(cur.rowcount or 0)
            if srow["name_normalized"] != "unassigned":
                conn.execute("DELETE FROM classes WHERE id = ?", (sid,))
                deleted_names.append(str(srow["name"]))
        conn.commit()
        return {
            "target_class_id": target_class_id,
            "target_class_name": target["name"],
            "moved_photos": moved_total,
            "merged_classes": deleted_names,
        }
    finally:
        conn.close()


def delete_class_to_unassigned(db_path: str | Path, class_id: int) -> dict[str, Any]:
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT * FROM classes WHERE id = ?", (class_id,)).fetchone()
        if row is None:
            raise LookupError("Class not found.")
        if row["name_normalized"] == "unassigned":
            raise ValueError("Cannot delete the default 'Unassigned' class.")
        unassigned_id = ensure_unassigned_class(conn)
        cur = conn.execute(
            "UPDATE photos SET class_id = ? WHERE class_id = ?",
            (unassigned_id, class_id),
        )
        moved = int(cur.rowcount or 0)
        conn.execute("DELETE FROM classes WHERE id = ?", (class_id,))
        conn.commit()
        return {
            "deleted_class_id": class_id,
            "deleted_class_name": row["name"],
            "moved_to_unassigned": moved,
        }
    finally:
        conn.close()


def move_photos_to_class(
    db_path: str | Path,
    target_class_id: int,
    photo_ids: list[int] | None = None,
    from_class_id: int | None = None,
) -> dict[str, Any]:
    conn = _connect(db_path)
    try:
        target = conn.execute("SELECT id, name FROM classes WHERE id = ?", (target_class_id,)).fetchone()
        if target is None:
            raise LookupError("Target class not found.")
        if photo_ids:
            clean_ids = [int(pid) for pid in dict.fromkeys(photo_ids)]
            placeholders = ",".join("?" for _ in clean_ids)
            cur = conn.execute(
                f"UPDATE photos SET class_id = ? WHERE id IN ({placeholders})",
                [target_class_id, *clean_ids],
            )
            moved = int(cur.rowcount or 0)
        elif from_class_id is not None:
            cur = conn.execute(
                "UPDATE photos SET class_id = ? WHERE class_id = ?",
                (target_class_id, int(from_class_id)),
            )
            moved = int(cur.rowcount or 0)
        else:
            raise ValueError("Specify photo_ids or from_class_id to move photos.")
        conn.commit()
        return {
            "target_class_id": int(target["id"]),
            "target_class_name": str(target["name"]),
            "moved_count": moved,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Bulk import preview + background resumable worker
# ---------------------------------------------------------------------------

def _load_existing_hashes(db_path: str | Path) -> dict[str, str]:
    """Return mapping of sha256 -> class_name for all hashed photos already in DB."""
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT p.sha256, COALESCE(c.name, 'Unassigned') AS class_name
            FROM photos p
            LEFT JOIN classes c ON c.id = p.class_id
            WHERE COALESCE(p.sha256, '') != '' AND COALESCE(p.deleted_at, '') = ''
            """
        ).fetchall()
        return {str(r["sha256"]): str(r["class_name"]) for r in rows}
    finally:
        conn.close()


def _resolve_folder_items(root: Path) -> list[dict[str, Any]]:
    """Scan local folder where direct subfolders become class names (nested subfolders included)."""
    if not root.exists() or not root.is_dir():
        raise ValueError(f"Folder not found: {root}")
    items: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name.casefold()):
        if entry.is_file():
            if entry.suffix.lower() in SUPPORTED_IMPORT_EXTENSIONS:
                items.append(
                    {
                        "source": str(entry.resolve()),
                        "filename": entry.name,
                        "class_name": "Unassigned",
                        "rel_display": entry.name,
                    }
                )
        elif entry.is_dir():
            cls_name = clean_class_display_name(entry.name) or "Unassigned"
            for f in sorted(entry.rglob("*")):
                if f.is_file() and f.suffix.lower() in SUPPORTED_IMPORT_EXTENSIONS:
                    items.append(
                        {
                            "source": str(f.resolve()),
                            "filename": f.name,
                            "class_name": cls_name,
                            "rel_display": str(f.relative_to(root)).replace("\\", "/"),
                        }
                    )
    return items


def _normalize_rel_parts(rel_path: str) -> list[str]:
    clean = rel_path.replace("\\", "/").lstrip("/")
    return [part for part in clean.split("/") if part and part not in (".", "..")]


def _class_name_from_parts(parts: list[str], strip_single_root: str | None = None) -> str:
    work = list(parts)
    if strip_single_root and len(work) > 1 and work[0] == strip_single_root:
        work = work[1:]
    if len(work) <= 1:
        return "Unassigned"
    return clean_class_display_name(work[0]) or "Unassigned"


def _analyze_preview_items(
    db_path: str | Path,
    raw_items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Hash items, separate duplicates vs new imports, compute summary."""
    existing_hashes = _load_existing_hashes(db_path)
    seen_in_batch: dict[str, str] = {}
    ready_items: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    class_counts: dict[str, int] = {}

    for it in raw_items:
        src = Path(it["source"])
        try:
            digest = it.get("sha256") or compute_sha256(src)
        except Exception as exc:
            duplicates.append(
                {
                    "filename": it["filename"],
                    "class_name": it["class_name"],
                    "existing_class": f"Unreadable: {exc}",
                    "reason": str(exc),
                }
            )
            continue

        if digest in existing_hashes:
            duplicates.append(
                {
                    "filename": it["filename"],
                    "class_name": it["class_name"],
                    "existing_class": existing_hashes[digest],
                    "sha256": digest,
                }
            )
            continue
        if digest in seen_in_batch:
            duplicates.append(
                {
                    "filename": it["filename"],
                    "class_name": it["class_name"],
                    "existing_class": f"{seen_in_batch[digest]} (duplicate inside import)",
                    "sha256": digest,
                }
            )
            continue

        seen_in_batch[digest] = it["class_name"]
        entry = {
            "source": str(src),
            "filename": it["filename"],
            "class_name": it["class_name"],
            "rel_display": it.get("rel_display", it["filename"]),
            "sha256": digest,
        }
        ready_items.append(entry)
        class_counts[it["class_name"]] = class_counts.get(it["class_name"], 0) + 1

    # Merge existing DB class existence info for display
    conn = _connect(db_path)
    try:
        existing_classes = {
            r["name_normalized"]: r["name"]
            for r in conn.execute("SELECT name, name_normalized FROM classes").fetchall()
        }
    finally:
        conn.close()

    classes_summary = [
        {
            "name": cname,
            "count": cnt,
            "already_exists": normalize_class_name(cname) in existing_classes,
        }
        for cname, cnt in sorted(class_counts.items(), key=lambda x: x[0].casefold())
    ]

    return {
        "total_scanned": len(raw_items),
        "ready_count": len(ready_items),
        "duplicate_count": len(duplicates),
        "class_count": len(classes_summary),
        "classes": classes_summary,
        "duplicates": duplicates[:200],
        "items": ready_items,
    }


def _cleanup_old_staging(staging_root: Path, keep_job_ids: set[str] | None = None) -> None:
    if not staging_root.exists():
        return
    keep = keep_job_ids or set()
    now = time.time()
    for child in staging_root.iterdir():
        if not child.is_dir() or child.name in keep:
            continue
        try:
            age_hours = (now - child.stat().st_mtime) / 3600.0
            if age_hours > 12:
                shutil.rmtree(child, ignore_errors=True)
        except Exception:
            pass


def create_staged_preview_job(
    db_path: str | Path,
    staging_root: Path,
    kind: str,
    raw_items: list[dict[str, Any]],
    in_place: bool = False,
    staging_dir: Path | None = None,
    job_id: str | None = None,
) -> dict[str, Any]:
    analysis = _analyze_preview_items(db_path, raw_items)
    jid = job_id or uuid.uuid4().hex[:12]
    conn = _connect(db_path)
    try:
        # Keep active/previewed job folders intact
        active_rows = conn.execute(
            "SELECT id FROM import_jobs WHERE status IN ('preview', 'running', 'interrupted')"
        ).fetchall()
        keep_ids = {str(r["id"]) for r in active_rows} | {jid}
        _cleanup_old_staging(staging_root, keep_ids)

        conn.execute(
            """
            INSERT INTO import_jobs (
                id, kind, status, total, done, imported, duplicates_skipped,
                errors_json, duplicates_json, items_json, in_place, staging_dir,
                created_at, updated_at
            ) VALUES (?, ?, 'preview', ?, 0, 0, ?, '[]', ?, ?, ?, ?, ?, ?)
            """,
            (
                jid,
                kind,
                len(analysis["items"]),
                len(analysis["duplicates"]),
                json.dumps(analysis["duplicates"], ensure_ascii=False),
                json.dumps(analysis["items"], ensure_ascii=False),
                1 if in_place else 0,
                str(staging_dir) if staging_dir else "",
                _utc_now(),
                _utc_now(),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "job_id": jid,
        "kind": kind,
        "in_place": bool(in_place),
        "class_count": analysis["class_count"],
        "ready_count": analysis["ready_count"],
        "duplicate_count": analysis["duplicate_count"],
        "total_scanned": analysis["total_scanned"],
        "classes": analysis["classes"],
        "duplicates": analysis["duplicates"],
    }


def preview_folder_import(
    db_path: str | Path,
    staging_root: Path,
    folder_path: str,
    in_place: bool = False,
) -> dict[str, Any]:
    root = Path(folder_path.strip().strip('"').strip("'"))
    raw_items = _resolve_folder_items(root)
    return create_staged_preview_job(
        db_path=db_path,
        staging_root=staging_root,
        kind="folder",
        raw_items=raw_items,
        in_place=in_place,
    )


_ZIP_JUNK_NAMES = {"thumbs.db", ".ds_store", "desktop.ini"}
MAX_ZIP_ENTRY_COUNT = 25000
MAX_ZIP_UNCOMPRESSED_BYTES = 16 * 1024 * 1024 * 1024  # 16 GB zip bomb hard ceiling
MAX_SINGLE_ZIP_ENTRY_BYTES = 250 * 1024 * 1024  # 250 MB per image entry


def decode_zip_member_name(info: zipfile.ZipInfo) -> str:
    """Decode zip entry names safely, recovering Khmer / UTF-8 encoded names when UTF-8 flag is unset."""
    raw_name = info.filename or ""
    if not (info.flag_bits & 0x800):
        try:
            raw_bytes = raw_name.encode("cp437")
            try:
                raw_name = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                raw_name = raw_bytes.decode("cp874", errors="replace")
        except Exception:
            pass
    return unicodedata.normalize("NFC", raw_name)


def validate_zip_entry_safety(info: zipfile.ZipInfo, decoded_name: str) -> list[str]:
    """Enforce path traversal, absolute path, and symlink rejection on a ZIP entry."""
    import stat as _stat

    if "\x00" in decoded_name:
        raise ValueError(f"Unsafe null byte in zip entry name: {decoded_name!r}")
    mode = (info.external_attr >> 16) & 0xFFFF
    if mode and _stat.S_ISLNK(mode):
        raise ValueError(f"Symlink inside ZIP archive is not allowed: {decoded_name}")

    norm = decoded_name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ValueError(f"Absolute path inside ZIP is not allowed: {decoded_name}")

    raw_parts = [p for p in norm.split("/") if p]
    if any(p == ".." for p in raw_parts):
        raise ValueError(f"Path traversal ('..') inside ZIP is not allowed: {decoded_name}")

    return [p for p in raw_parts if p != "."]


def _is_zip_junk_entry(parts: list[str]) -> bool:
    if not parts:
        return True
    if any(p == "__MACOSX" or p.startswith("._") for p in parts):
        return True
    return parts[-1].casefold() in _ZIP_JUNK_NAMES


def get_max_zip_bytes(db_path: str | Path) -> int:
    raw = get_setting(db_path, "max_zip_mb", "4096")
    try:
        mb = max(1, int(raw or 4096))
    except ValueError:
        mb = 4096
    return mb * 1024 * 1024


def init_chunked_zip_upload(
    db_path: str | Path,
    staging_root: Path,
    filename: str,
    total_size: int,
    class_name: str = "",
    target_class_id: int | None = None,
    batch_year: str = "",
    notes: str = "",
    keep_subfolders: bool | None = None,
    upload_id: str | None = None,
) -> dict[str, Any]:
    """Initialize or resume a chunked .zip upload session in staging."""
    clean_fname = Path(filename or "").name
    if not clean_fname.lower().endswith(".zip"):
        raise ValueError("Only .zip archives are accepted.")
    max_bytes = get_max_zip_bytes(db_path)
    if total_size < 0 or total_size > max_bytes:
        limit_mb = max_bytes // (1024 * 1024)
        raise ValueError(f"ZIP file exceeds the {limit_mb} MB configured limit.")

    staging_root.mkdir(parents=True, exist_ok=True)
    if keep_subfolders is None:
        keep_subfolders = get_setting(db_path, "zip_keep_subfolders", "0") == "1"

    uid = re.sub(r"[^A-Za-z0-9_-]", "", upload_id or "") or uuid.uuid4().hex[:14]
    up_dir = staging_root / f"up_{uid}"
    meta_file = up_dir / "meta.json"
    part_file = up_dir / "archive.zip.part"

    # Resume existing partial upload if metadata matches
    if up_dir.is_dir() and meta_file.is_file() and part_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            if int(meta.get("total_size", -1)) == int(total_size) and meta.get("filename") == clean_fname:
                uploaded = part_file.stat().st_size
                return {
                    "upload_id": uid,
                    "uploaded_bytes": uploaded,
                    "total_size": int(total_size),
                    "resumed": True,
                }
        except Exception:
            pass

    up_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "upload_id": uid,
        "filename": clean_fname,
        "total_size": int(total_size),
        "class_name": clean_class_display_name(class_name),
        "target_class_id": int(target_class_id) if target_class_id is not None else None,
        "batch_year": (batch_year or "").strip(),
        "notes": notes or "",
        "keep_subfolders": bool(keep_subfolders),
        "created_at": _utc_now(),
    }
    meta_file.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    part_file.write_bytes(b"")
    return {
        "upload_id": uid,
        "uploaded_bytes": 0,
        "total_size": int(total_size),
        "resumed": False,
    }


def append_zip_chunk(
    db_path: str | Path,
    staging_root: Path,
    upload_id: str,
    offset: int,
    chunk_bytes: bytes,
) -> dict[str, Any]:
    uid = re.sub(r"[^A-Za-z0-9_-]", "", upload_id or "")
    up_dir = staging_root / f"up_{uid}"
    meta_file = up_dir / "meta.json"
    part_file = up_dir / "archive.zip.part"
    if not meta_file.is_file() or not part_file.is_file():
        raise LookupError("Upload session not found or was cancelled.")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    max_bytes = get_max_zip_bytes(db_path)
    total_size = int(meta["total_size"])
    cur_size = part_file.stat().st_size
    if offset < 0 or offset > cur_size:
        raise ValueError(f"Chunk offset {offset} out of sync with received {cur_size} bytes.")
    if offset + len(chunk_bytes) > max(total_size, max_bytes):
        raise ValueError("Uploaded data exceeds declared/configured ZIP limit.")
    with part_file.open("r+b") as fh:
        fh.seek(offset)
        fh.write(chunk_bytes)
        fh.truncate(max(cur_size, offset + len(chunk_bytes)))
    return {
        "upload_id": uid,
        "uploaded_bytes": part_file.stat().st_size,
        "total_size": total_size,
    }


def cancel_chunked_zip_upload(staging_root: Path, upload_id: str) -> None:
    uid = re.sub(r"[^A-Za-z0-9_-]", "", upload_id or "")
    if not uid:
        return
    up_dir = staging_root / f"up_{uid}"
    if up_dir.is_dir():
        shutil.rmtree(up_dir, ignore_errors=True)


def scan_staged_zip_archive(
    db_path: str | Path,
    staging_root: Path,
    upload_id: str,
) -> dict[str, Any]:
    """Scan a finished chunked ZIP upload, verify safety & image integrity, and stage preview."""
    uid = re.sub(r"[^A-Za-z0-9_-]", "", upload_id or "")
    up_dir = staging_root / f"up_{uid}"
    meta_file = up_dir / "meta.json"
    part_file = up_dir / "archive.zip.part"
    if not meta_file.is_file() or not part_file.is_file():
        raise LookupError("Uploaded ZIP session not found.")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    return scan_zip_path_for_class_wizard(
        db_path=db_path,
        staging_root=staging_root,
        zip_path=part_file,
        class_name=meta.get("class_name", ""),
        target_class_id=meta.get("target_class_id"),
        batch_year=meta.get("batch_year", ""),
        notes=meta.get("notes", ""),
        keep_subfolders=bool(meta.get("keep_subfolders", False)),
        wizard_mode=True,
        cleanup_source_dir=up_dir,
    )


def scan_zip_path_for_class_wizard(
    db_path: str | Path,
    staging_root: Path,
    zip_path: Path,
    class_name: str = "",
    target_class_id: int | None = None,
    batch_year: str = "",
    notes: str = "",
    keep_subfolders: bool = False,
    wizard_mode: bool = True,
    cleanup_source_dir: Path | None = None,
) -> dict[str, Any]:
    """Scan any ZIP file on disk with full zip-slip, symlink, zip-bomb, corrupt image, and Khmer checks."""
    jid = uuid.uuid4().hex[:12]
    stage_dir = staging_root / jid
    stage_dir.mkdir(parents=True, exist_ok=True)
    stage_resolved = stage_dir.resolve()

    resolved_target_id: int | None = None
    resolved_target_name = clean_class_display_name(class_name)
    if target_class_id is not None:
        conn = _connect(db_path)
        try:
            row = conn.execute("SELECT id, name FROM classes WHERE id = ?", (int(target_class_id),)).fetchone()
            if row is None:
                raise LookupError("Target class not found.")
            resolved_target_id = int(row["id"])
            resolved_target_name = str(row["name"])
        finally:
            conn.close()
    elif wizard_mode:
        if not resolved_target_name:
            raise ValueError("Class name is required.")
        chk = check_class_name_exists(db_path, resolved_target_name)
        if chk["exists"]:
            raise ValueError(f"Class '{chk['name']}' already exists.")

    ignored_files: list[str] = []
    corrupt_files: list[dict[str, str]] = []
    candidate_entries: list[tuple[list[str], zipfile.ZipInfo, str]] = []
    declared_uncompressed = 0

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRY_COUNT:
                raise ValueError(f"ZIP archive contains too many entries ({len(infos)} > {MAX_ZIP_ENTRY_COUNT}).")

            for info in infos:
                decoded = decode_zip_member_name(info)
                parts = validate_zip_entry_safety(info, decoded)
                if info.is_dir() or _is_zip_junk_entry(parts):
                    continue
                declared_uncompressed += max(0, int(info.file_size))
                if declared_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES or info.file_size > MAX_SINGLE_ZIP_ENTRY_BYTES:
                    raise ValueError("ZIP archive rejected: unpacked size exceeds safety limit (possible zip bomb).")
                if info.compress_size > 0 and info.file_size > 50 * 1024 * 1024 and (info.file_size / info.compress_size) > 200:
                    raise ValueError("ZIP archive rejected: suspicious compression ratio (possible zip bomb).")

                ext = Path(parts[-1]).suffix.lower()
                if ext not in SUPPORTED_IMPORT_EXTENSIONS:
                    ignored_files.append("/".join(parts))
                    continue
                candidate_entries.append((parts, info, decoded))

            strip_root: str | None = None
            top_names = {p[0] for p, _, _ in candidate_entries if len(p) >= 2}
            if len(top_names) == 1:
                only_top = next(iter(top_names))
                if not wizard_mode:
                    if any(len(p) >= 3 and p[0] == only_top for p, _, _ in candidate_entries) and not any(len(p) == 1 for p, _, _ in candidate_entries):
                        strip_root = only_top
                else:
                    if not any(len(p) == 1 for p, _, _ in candidate_entries):
                        strip_root = only_top

            actual_extracted = 0
            raw_items: list[dict[str, Any]] = []
            for idx, (parts, info, _decoded) in enumerate(candidate_entries):
                work_parts = parts[1:] if (strip_root and len(parts) > 1 and parts[0] == strip_root) else parts
                if wizard_mode:
                    cls_name = resolved_target_name or "Unassigned"
                    session_name = clean_class_display_name(work_parts[0]) if (keep_subfolders and len(work_parts) >= 2) else ""
                else:
                    cls_name = _class_name_from_parts(parts, strip_single_root=strip_root)
                    session_name = ""

                safe_name = photo_manager.safe_filename(parts[-1])
                dest = (stage_dir / f"{idx:05d}_{safe_name}").resolve()
                if dest.parent != stage_resolved:
                    raise ValueError("Unsafe staged destination path.")

                # Stream copy with live zip-bomb byte counter (catches spoofed header file_size)
                entry_bytes = 0
                with zf.open(info, "r") as src_f, dest.open("wb") as out_f:
                    while True:
                        buf = src_f.read(512 * 1024)
                        if not buf:
                            break
                        entry_bytes += len(buf)
                        actual_extracted += len(buf)
                        if entry_bytes > MAX_SINGLE_ZIP_ENTRY_BYTES or actual_extracted > MAX_ZIP_UNCOMPRESSED_BYTES:
                            raise ValueError("ZIP archive rejected while unpacking: zip bomb size limit exceeded.")
                        out_f.write(buf)

                # Verify real image integrity before preview
                try:
                    with Image.open(dest) as im:
                        im.verify()
                except Exception as exc:
                    corrupt_files.append({"filename": "/".join(parts), "reason": f"Corrupt image: {exc}"})
                    dest.unlink(missing_ok=True)
                    continue

                raw_items.append(
                    {
                        "source": str(dest),
                        "filename": safe_name,
                        "class_name": cls_name,
                        "session_name": session_name,
                        "rel_display": "/".join(parts),
                        "size_bytes": entry_bytes,
                    }
                )
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    finally:
        if cleanup_source_dir and cleanup_source_dir.is_dir():
            shutil.rmtree(cleanup_source_dir, ignore_errors=True)

    analysis = _analyze_preview_items(db_path, raw_items)
    # Preserve size_bytes and session_name from raw_items onto ready items
    by_src = {it["source"]: it for it in raw_items}
    estimated_bytes = 0
    preview_files = []
    for i, entry in enumerate(analysis["items"]):
        src_meta = by_src.get(entry["source"], {})
        sz = int(src_meta.get("size_bytes", 0))
        entry["size_bytes"] = sz
        entry["session_name"] = src_meta.get("session_name", "")
        estimated_bytes += sz
        if i < 200:
            preview_files.append(
                {
                    "index": i,
                    "filename": entry["filename"],
                    "rel_display": entry["rel_display"],
                    "size_bytes": sz,
                    "session_name": entry["session_name"],
                }
            )

    conn = _connect(db_path)
    try:
        active_rows = conn.execute(
            "SELECT id FROM import_jobs WHERE status IN ('preview', 'running', 'interrupted')"
        ).fetchall()
        keep_ids = {str(r["id"]) for r in active_rows} | {jid}
        _cleanup_old_staging(staging_root, keep_ids)

        conn.execute(
            """
            INSERT INTO import_jobs (
                id, kind, status, total, done, imported, duplicates_skipped,
                corrupt_count, ignored_count,
                errors_json, duplicates_json, items_json, corrupt_json, ignored_json,
                in_place, staging_dir,
                target_class_id, class_name, class_batch, class_notes, keep_subfolders,
                created_at, updated_at
            ) VALUES (?, ?, 'preview', ?, 0, 0, ?, ?, ?, '[]', ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                jid,
                "zip_wizard" if wizard_mode else "zip",
                len(analysis["items"]),
                len(analysis["duplicates"]),
                len(corrupt_files),
                len(ignored_files),
                json.dumps(analysis["duplicates"], ensure_ascii=False),
                json.dumps(analysis["items"], ensure_ascii=False),
                json.dumps(corrupt_files[:200], ensure_ascii=False),
                json.dumps(ignored_files[:200], ensure_ascii=False),
                str(stage_dir),
                resolved_target_id,
                resolved_target_name,
                (batch_year or "").strip(),
                notes or "",
                1 if keep_subfolders else 0,
                _utc_now(),
                _utc_now(),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "job_id": jid,
        "kind": "zip_wizard" if wizard_mode else "zip",
        "in_place": False,
        "target_class_id": resolved_target_id,
        "class_name": resolved_target_name,
        "keep_subfolders": bool(keep_subfolders),
        "found_count": len(raw_items),
        "class_count": analysis["class_count"] if not wizard_mode else (1 if raw_items else 0),
        "ready_count": analysis["ready_count"],
        "duplicate_count": analysis["duplicate_count"],
        "ignored_count": len(ignored_files),
        "corrupt_count": len(corrupt_files),
        "estimated_bytes": estimated_bytes,
        "total_scanned": len(raw_items),
        "classes": analysis["classes"],
        "duplicates": analysis["duplicates"],
        "corrupt_files": corrupt_files[:50],
        "ignored_files": ignored_files[:50],
        "preview_files": preview_files,
        "first_20_names": [f["rel_display"] for f in preview_files[:20]],
    }


def preview_zip_import(
    db_path: str | Path,
    staging_root: Path,
    zip_bytes: bytes,
) -> dict[str, Any]:
    """Legacy/multi-class ZIP preview endpoint backed by full zip safety verification."""
    staging_root.mkdir(parents=True, exist_ok=True)
    tmp_dir = staging_root / f"rawzip_{uuid.uuid4().hex[:10]}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_zip = tmp_dir / "upload.zip"
    tmp_zip.write_bytes(zip_bytes)
    return scan_zip_path_for_class_wizard(
        db_path=db_path,
        staging_root=staging_root,
        zip_path=tmp_zip,
        wizard_mode=False,
        cleanup_source_dir=tmp_dir,
    )


def preview_uploaded_files(
    db_path: str | Path,
    staging_root: Path,
    uploaded_files: list[tuple[str, bytes]],
) -> dict[str, Any]:
    """Stage uploaded files (filename may include relative webkitRelativePath) for preview."""
    jid = uuid.uuid4().hex[:12]
    stage_dir = staging_root / jid
    stage_dir.mkdir(parents=True, exist_ok=True)
    parsed: list[tuple[list[str], bytes]] = []
    for rel_name, data in uploaded_files:
        parts = _normalize_rel_parts(rel_name)
        if not parts:
            continue
        if Path(parts[-1]).suffix.lower() not in SUPPORTED_IMPORT_EXTENSIONS:
            continue
        parsed.append((parts, data))

    # Browser directory upload (webkitRelativePath) always includes picked root dir as parts[0]
    strip_root: str | None = None
    top_names = {p[0] for p, _ in parsed if len(p) >= 2}
    if len(top_names) == 1:
        only_top = next(iter(top_names))
        if any(len(p) >= 3 and p[0] == only_top for p, _ in parsed):
            strip_root = only_top

    raw_items: list[dict[str, Any]] = []
    for idx, (parts, data) in enumerate(parsed):
        cls_name = _class_name_from_parts(parts, strip_single_root=strip_root)
        safe_name = photo_manager.safe_filename(parts[-1])
        dest = stage_dir / f"{idx:05d}_{safe_name}"
        dest.write_bytes(data)
        raw_items.append(
            {
                "source": str(dest.resolve()),
                "filename": safe_name,
                "class_name": cls_name,
                "rel_display": "/".join(parts),
            }
        )

    return create_staged_preview_job(
        db_path=db_path,
        staging_root=staging_root,
        kind="upload",
        raw_items=raw_items,
        in_place=False,
        staging_dir=stage_dir,
        job_id=jid,
    )


class BulkImportManager:
    """Thread-safe background executor for crash-resumable class bulk imports with rollback."""

    def __init__(self, db_path: Any, organized_dir: Any, thumb_dir: Any) -> None:
        self._db_path_ref = db_path
        self._organized_dir_ref = organized_dir
        self._thumb_dir_ref = thumb_dir
        self._lock = threading.Lock()
        self._cancel_requested = False
        self._cancel_rollback = True
        self._state: dict[str, Any] = {
            "active": False,
            "job_id": "",
            "status": "idle",
            "total": 0,
            "done": 0,
            "imported": 0,
            "duplicates_skipped": 0,
            "corrupt_count": 0,
            "ignored_count": 0,
            "errors": [],
            "started_at": 0.0,
            "photos_per_min": 0.0,
            "eta_seconds": 0,
            "last_error": "",
            "target_class_id": None,
            "class_name": "",
            "imported_photo_ids": [],
            "auto_read_after": False,
            "rolled_back": False,
            "report_message": "",
        }

    @property
    def db_path(self) -> Path:
        return Path(self._db_path_ref() if callable(self._db_path_ref) else self._db_path_ref)

    @property
    def organized_dir(self) -> Path:
        return Path(self._organized_dir_ref() if callable(self._organized_dir_ref) else self._organized_dir_ref)

    @property
    def thumb_dir(self) -> Path:
        return Path(self._thumb_dir_ref() if callable(self._thumb_dir_ref) else self._thumb_dir_ref)

    def mark_interrupted_on_startup(self) -> None:
        conn = _connect(self.db_path)
        try:
            conn.execute(
                "UPDATE import_jobs SET status = 'interrupted', updated_at = ? WHERE status = 'running'",
                (_utc_now(),),
            )
            conn.commit()
        finally:
            conn.close()

    def get_resumable_jobs(self) -> list[dict[str, Any]]:
        conn = _connect(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT id, kind, status, total, done, imported, duplicates_skipped, in_place, class_name, created_at, updated_at
                FROM import_jobs
                WHERE status IN ('interrupted', 'running') AND done < total AND COALESCE(cancelled, 0) = 0
                ORDER BY updated_at DESC
                LIMIT 5
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_progress(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._state)
            snap["errors"] = list(self._state["errors"][-50:])
            snap["imported_photo_ids"] = list(self._state["imported_photo_ids"])
        snap["resumable_jobs"] = self.get_resumable_jobs() if not snap["active"] else []
        return snap

    def cancel_job(self, job_id: str | None = None, rollback: bool = True) -> dict[str, Any]:
        with self._lock:
            if not self._state["active"]:
                raise RuntimeError("No active import job to cancel.")
            if job_id and self._state["job_id"] != job_id:
                raise LookupError("Active import job ID does not match.")
            self._cancel_requested = True
            self._cancel_rollback = bool(rollback)
        return self.get_progress()

    def start_job(
        self,
        job_id: str,
        excluded_indexes: list[int] | None = None,
        excluded_paths: list[str] | None = None,
        auto_read: bool = False,
        actor: str = "admin",
    ) -> dict[str, Any]:
        with self._lock:
            if self._state["active"]:
                raise RuntimeError("A bulk import job is already running.")
            self._cancel_requested = False
            self._cancel_rollback = True

        conn = _connect(self.db_path)
        try:
            job = conn.execute("SELECT * FROM import_jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                raise LookupError("Import job not found.")
            if job["status"] == "done":
                raise ValueError("Import job is already completed.")

            items = json.loads(job["items_json"] or "[]")
            excl_idx_set = set(excluded_indexes or [])
            excl_path_set = set(excluded_paths or [])
            if job["status"] == "preview" and (excl_idx_set or excl_path_set):
                items = [
                    it for i, it in enumerate(items)
                    if i not in excl_idx_set and (it.get("rel_display") or it.get("filename")) not in excl_path_set
                ]
                conn.execute(
                    "UPDATE import_jobs SET items_json = ?, total = ? WHERE id = ?",
                    (json.dumps(items, ensure_ascii=False), len(items), job_id),
                )

            conn.execute(
                "UPDATE import_jobs SET status = 'running', auto_read_after = ?, cancelled = 0, updated_at = ? WHERE id = ?",
                (1 if auto_read else int(job["auto_read_after"] or 0), _utc_now(), job_id),
            )
            conn.commit()
            total = len(items)
            done = int(job["done"] or 0)
            imported = int(job["imported"] or 0)
            dups = int(job["duplicates_skipped"] or 0)
            corrupt_cnt = int(job["corrupt_count"] or 0) if "corrupt_count" in job.keys() else 0
            ignored_cnt = int(job["ignored_count"] or 0) if "ignored_count" in job.keys() else 0
            errors = json.loads(job["errors_json"] or "[]")
            imported_ids = json.loads(job["imported_photo_ids_json"] or "[]") if "imported_photo_ids_json" in job.keys() else []
            t_cid = job["target_class_id"] if "target_class_id" in job.keys() else None
            c_name = str(job["class_name"] or "") if "class_name" in job.keys() else ""
            auto_r = bool(auto_read or (int(job["auto_read_after"] or 0) if "auto_read_after" in job.keys() else 0))
        finally:
            conn.close()

        with self._lock:
            self._state.update(
                {
                    "active": True,
                    "job_id": job_id,
                    "status": "running",
                    "total": total,
                    "done": done,
                    "imported": imported,
                    "duplicates_skipped": dups,
                    "corrupt_count": corrupt_cnt,
                    "ignored_count": ignored_cnt,
                    "errors": errors,
                    "started_at": time.time(),
                    "photos_per_min": 0.0,
                    "eta_seconds": 0,
                    "last_error": "",
                    "target_class_id": t_cid,
                    "class_name": c_name,
                    "imported_photo_ids": imported_ids,
                    "auto_read_after": auto_r,
                    "rolled_back": False,
                    "report_message": "",
                }
            )

        t = threading.Thread(target=self._run_worker, args=(job_id, actor), daemon=True)
        t.start()
        return self.get_progress()

    def _rollback_job_changes(
        self,
        conn: sqlite3.Connection,
        imported_photo_ids: list[int],
        created_files: list[Path],
        created_thumbs: list[Path],
        created_class_id: int | None,
    ) -> None:
        if imported_photo_ids:
            ph = ",".join("?" for _ in imported_photo_ids)
            conn.execute(f"DELETE FROM photos WHERE id IN ({ph})", imported_photo_ids)
        if created_class_id is not None:
            remaining = conn.execute("SELECT COUNT(*) FROM photos WHERE class_id = ?", (created_class_id,)).fetchone()[0]
            if remaining == 0:
                conn.execute("DELETE FROM classes WHERE id = ?", (created_class_id,))
        conn.commit()

        org_root = self.organized_dir.resolve()
        thumb_root = self.thumb_dir.resolve()
        for f in created_files:
            try:
                rf = f.resolve()
                if rf.is_relative_to(org_root) and rf.is_file():
                    rf.unlink(missing_ok=True)
            except Exception:
                pass
        for th in created_thumbs:
            try:
                rt = th.resolve()
                if rt.is_relative_to(thumb_root) and rt.is_file():
                    rt.unlink(missing_ok=True)
            except Exception:
                pass

    def _run_worker(self, job_id: str, actor: str = "admin") -> None:
        db_path = self.db_path
        organized_dir = self.organized_dir
        thumb_dir = self.thumb_dir
        conn = _connect(db_path)
        start_time = time.time()
        created_files: list[Path] = []
        created_thumbs: list[Path] = []
        created_new_class_id: int | None = None
        imported_photo_ids: list[int] = []
        try:
            job = conn.execute("SELECT * FROM import_jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                return
            items = json.loads(job["items_json"] or "[]")
            in_place = bool(job["in_place"])
            start_idx = int(job["done"] or 0)
            imported = int(job["imported"] or 0)
            dups = int(job["duplicates_skipped"] or 0)
            corrupt_cnt = int(job["corrupt_count"] or 0) if "corrupt_count" in job.keys() else 0
            ignored_cnt = int(job["ignored_count"] or 0) if "ignored_count" in job.keys() else 0
            errors: list[dict[str, str]] = json.loads(job["errors_json"] or "[]")
            imported_photo_ids = json.loads(job["imported_photo_ids_json"] or "[]") if "imported_photo_ids_json" in job.keys() else []
            staging_dir = str(job["staging_dir"] or "")
            target_cid = job["target_class_id"] if "target_class_id" in job.keys() else None
            wizard_cls_name = str(job["class_name"] or "") if "class_name" in job.keys() else ""
            wizard_batch = str(job["class_batch"] or "") if "class_batch" in job.keys() else ""
            wizard_notes = str(job["class_notes"] or "") if "class_notes" in job.keys() else ""

            if target_cid is None and wizard_cls_name and job["kind"] == "zip_wizard":
                cid, _cname, was_created = get_or_create_class_conn(
                    conn, wizard_cls_name, notes=wizard_notes, batch_year=wizard_batch
                )
                target_cid = cid
                if was_created:
                    created_new_class_id = cid
                conn.execute(
                    "UPDATE import_jobs SET target_class_id = ?, created_new_class = ? WHERE id = ?",
                    (cid, 1 if was_created else 0, job_id),
                )
                conn.commit()
                with self._lock:
                    self._state["target_class_id"] = cid
            elif job["created_new_class"] and target_cid:
                created_new_class_id = int(target_cid)

            existing_hashes = {
                str(r["sha256"]): int(r["id"])
                for r in conn.execute("SELECT id, sha256 FROM photos WHERE COALESCE(sha256, '') != '' AND COALESCE(deleted_at, '') = ''").fetchall()
            }

            class_cache: dict[str, int] = {}
            touched_class_ids: set[int] = set()
            if target_cid is not None:
                touched_class_ids.add(int(target_cid))

            for idx in range(start_idx, len(items)):
                with self._lock:
                    if self._cancel_requested:
                        break

                item = items[idx]
                src = Path(item["source"])
                cls_name = item.get("class_name") or wizard_cls_name or "Unassigned"
                filename = photo_manager.safe_filename(item.get("filename") or src.name)
                digest = item.get("sha256") or ""
                session_name = str(item.get("session_name") or "")

                try:
                    if not src.exists() or not src.is_file():
                        raise FileNotFoundError(f"Source file missing: {src}")

                    if not digest:
                        digest = compute_sha256(src)

                    if digest in existing_hashes:
                        dups += 1
                    else:
                        if target_cid is not None and job["kind"] == "zip_wizard":
                            class_id = int(target_cid)
                        else:
                            cls_norm = normalize_class_name(cls_name)
                            if cls_norm in class_cache:
                                class_id = class_cache[cls_norm]
                            else:
                                class_id, _, _ = get_or_create_class_conn(conn, cls_name)
                                class_cache[cls_norm] = class_id
                        touched_class_ids.add(class_id)

                        exif_date = extract_exif_taken_at(src)
                        folder_tag = f"class_{class_id}"

                        if in_place:
                            rel_key = f"inplace/{uuid.uuid4().hex[:10]}_{filename}"
                            stored_filepath = rel_key
                            source_path = str(src.resolve())
                            thumb_input = src
                            final_filename = filename
                            in_place_flag = 1
                        else:
                            target_dir = organized_dir / folder_tag
                            target_dir.mkdir(parents=True, exist_ok=True)
                            dest = photo_manager.unique_path(target_dir, filename)
                            shutil.copy2(src, dest)
                            created_files.append(dest)
                            final_filename = dest.name
                            stored_filepath = f"{folder_tag}/{final_filename}"
                            source_path = str(src)
                            thumb_input = dest
                            in_place_flag = 0

                        thumb_name = f"cls_{class_id}_{uuid.uuid4().hex[:8]}_{Path(final_filename).stem}.jpg"
                        thumb_out = thumb_dir / thumb_name
                        photo_manager.create_thumbnail(thumb_input, thumb_out)
                        created_thumbs.append(thumb_out)

                        cur = conn.execute(
                            """
                            INSERT INTO photos (
                                officer_id, filename, filepath, thumbnail_path,
                                class_id, sha256, exif_taken_at, source_path, in_place,
                                session_name, read_status
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unread')
                            """,
                            (
                                "unassigned",
                                final_filename,
                                stored_filepath,
                                thumb_name,
                                class_id,
                                digest,
                                exif_date,
                                source_path,
                                in_place_flag,
                                session_name,
                            ),
                        )
                        new_pid = int(cur.lastrowid)
                        imported_photo_ids.append(new_pid)
                        existing_hashes[digest] = class_id
                        imported += 1

                except Exception as exc:
                    errors.append(
                        {
                            "filename": item.get("rel_display") or filename,
                            "class_name": cls_name,
                            "reason": str(exc),
                        }
                    )

                done = idx + 1
                elapsed = max(time.time() - start_time, 0.001)
                processed_now = done - start_idx
                ppm = round((processed_now / elapsed) * 60.0, 1) if processed_now > 0 else 0.0
                remaining = max(len(items) - done, 0)
                eta = int(round((remaining / processed_now) * elapsed)) if processed_now > 0 and remaining > 0 else 0

                conn.execute(
                    """
                    UPDATE import_jobs
                    SET done = ?, imported = ?, duplicates_skipped = ?, errors_json = ?, imported_photo_ids_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        done,
                        imported,
                        dups,
                        json.dumps(errors, ensure_ascii=False),
                        json.dumps(imported_photo_ids),
                        _utc_now(),
                        job_id,
                    ),
                )
                conn.commit()

                with self._lock:
                    self._state.update(
                        {
                            "done": done,
                            "imported": imported,
                            "duplicates_skipped": dups,
                            "errors": errors,
                            "photos_per_min": ppm,
                            "eta_seconds": eta,
                            "imported_photo_ids": list(imported_photo_ids),
                        }
                    )
            else:
                do_rb = False

            with self._lock:
                cancelled = self._cancel_requested
                do_rb = self._cancel_rollback if cancelled else False

            if cancelled:
                if do_rb:
                    self._rollback_job_changes(conn, imported_photo_ids, created_files, created_thumbs, created_new_class_id)
                    imported_photo_ids = []
                    imported = 0
                    status_val = "rolled_back"
                    msg = f"Cancelled and rolled back cleanly ({wizard_cls_name or 'import'} removed, no orphan files kept)."
                else:
                    status_val = "cancelled"
                    msg = f"Cancelled; kept {imported} already imported photo(s)."
                conn.execute(
                    "UPDATE import_jobs SET status = ?, cancelled = 1, imported = ?, imported_photo_ids_json = ?, updated_at = ? WHERE id = ?",
                    (status_val, imported, json.dumps(imported_photo_ids), _utc_now(), job_id),
                )
                conn.execute(
                    "INSERT INTO audit_log (ts, action, query_id, query_name, result_count, detail, actor) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (_utc_now(), "import_cancelled", job_id, wizard_cls_name, imported, msg, actor),
                )
                conn.commit()
                if staging_dir and Path(staging_dir).exists():
                    shutil.rmtree(staging_dir, ignore_errors=True)
                with self._lock:
                    self._state.update(
                        {
                            "active": False,
                            "status": status_val,
                            "imported": imported,
                            "imported_photo_ids": [],
                            "rolled_back": do_rb,
                            "report_message": msg,
                            "eta_seconds": 0,
                        }
                    )
                return

            if imported == 0 and errors and created_new_class_id is not None:
                self._rollback_job_changes(conn, imported_photo_ids, created_files, created_thumbs, created_new_class_id)
                msg = f"Import failed (0 imported, {len(errors)} error(s)); rolled back new class '{wizard_cls_name}' cleanly."
                conn.execute(
                    "UPDATE import_jobs SET status = 'error', imported = 0, imported_photo_ids_json = '[]', updated_at = ? WHERE id = ?",
                    (_utc_now(), job_id),
                )
                conn.execute(
                    "INSERT INTO audit_log (ts, action, query_id, query_name, result_count, detail, actor) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (_utc_now(), "import_failed_rollback", job_id, wizard_cls_name, 0, msg, actor),
                )
                conn.commit()
                if staging_dir and Path(staging_dir).exists():
                    shutil.rmtree(staging_dir, ignore_errors=True)
                with self._lock:
                    self._state.update(
                        {
                            "active": False,
                            "status": "error",
                            "imported": 0,
                            "imported_photo_ids": [],
                            "rolled_back": True,
                            "last_error": errors[0].get("reason", "All files failed"),
                            "report_message": msg,
                            "eta_seconds": 0,
                        }
                    )
                return

            now_ts = _utc_now()
            for cid_upd in touched_class_ids:
                conn.execute(
                    "UPDATE classes SET updated_at = ?, last_imported_at = ? WHERE id = ?",
                    (now_ts, now_ts, cid_upd),
                )

            report_msg = (
                f"Imported {imported} photo(s), skipped {dups} duplicate(s), "
                f"{corrupt_cnt} corrupt, {ignored_cnt} non-image ignored, {len(errors)} error(s)."
            )
            conn.execute(
                "UPDATE import_jobs SET status = 'done', imported_photo_ids_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(imported_photo_ids), now_ts, job_id),
            )
            conn.execute(
                "INSERT INTO audit_log (ts, action, query_id, query_name, result_count, detail, actor) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    now_ts,
                    "bulk_import_class",
                    job_id,
                    wizard_cls_name,
                    imported,
                    f"imported={imported}, duplicates_skipped={dups}, corrupt={corrupt_cnt}, ignored={ignored_cnt}, errors={len(errors)}, in_place={in_place}",
                    actor,
                ),
            )
            conn.commit()

            if staging_dir and Path(staging_dir).exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

            with self._lock:
                self._state.update(
                    {
                        "active": False,
                        "status": "done",
                        "eta_seconds": 0,
                        "target_class_id": target_cid,
                        "imported_photo_ids": list(imported_photo_ids),
                        "report_message": report_msg,
                    }
                )
        except Exception as fatal:
            # Roll back newly created class & half-imported files on fatal failure so no half-created class survives
            try:
                self._rollback_job_changes(conn, imported_photo_ids, created_files, created_thumbs, created_new_class_id)
                rolled = True
            except Exception:
                rolled = False
            conn.execute(
                "UPDATE import_jobs SET status = 'error', imported = 0, imported_photo_ids_json = '[]', updated_at = ? WHERE id = ?",
                (_utc_now(), job_id),
            )
            conn.commit()
            if staging_dir and Path(staging_dir).exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            with self._lock:
                self._state.update(
                    {
                        "active": False,
                        "status": "error",
                        "imported": 0,
                        "imported_photo_ids": [],
                        "rolled_back": rolled,
                        "last_error": str(fatal),
                        "report_message": f"Import failed and rolled back cleanly: {fatal}",
                    }
                )
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Per-class People summary + ZIP / CSV exports (Steps 7 & 8)
# ---------------------------------------------------------------------------

def get_class_people_summary(db_path: str | Path, class_id: int) -> dict[str, Any]:
    """Build per-class People list sorted by ID with problem highlights."""
    conn = _connect(db_path)
    try:
        cls = conn.execute("SELECT id, name FROM classes WHERE id = ?", (class_id,)).fetchone()
        if cls is None:
            raise LookupError("Class not found.")
        rows = conn.execute(
            """
            SELECT id, filename, person_id, person_name, person_name_khmer, person_name_latin,
                   read_status, read_reason
            FROM photos
            WHERE class_id = ? AND COALESCE(deleted_at, '') = ''
            ORDER BY person_id ASC, id ASC
            """,
            (class_id,),
        ).fetchall()
    finally:
        conn.close()

    by_id: dict[str, list[sqlite3.Row]] = {}
    missing_id_photos: list[dict[str, Any]] = []
    name_to_ids: dict[str, set[str]] = {}

    for r in rows:
        pid = database.normalize_id_digits(r["person_id"] or "")
        display_name = (r["person_name_khmer"] or r["person_name_latin"] or r["person_name"] or "").strip()
        norm_name = database.normalize_search_text(display_name)
        if pid and norm_name:
            name_to_ids.setdefault(norm_name, set()).add(pid)
        if not pid:
            missing_id_photos.append(
                {
                    "photo_id": r["id"],
                    "filename": r["filename"],
                    "name": display_name or "Not read",
                    "read_status": r["read_status"] or "unread",
                    "read_reason": r["read_reason"] or "",
                }
            )
            continue
        by_id.setdefault(pid, []).append(r)

    id_re = re.compile(claude_reader.ID_PATTERN)
    people: list[dict[str, Any]] = []

    for pid in sorted(by_id.keys()):
        group = by_id[pid]
        names_seen: list[str] = []
        norm_names: set[str] = set()
        statuses: dict[str, int] = {}
        photo_ids: list[int] = []

        for r in group:
            photo_ids.append(int(r["id"]))
            nm = (r["person_name_khmer"] or r["person_name_latin"] or r["person_name"] or "").strip()
            if nm and nm not in names_seen:
                names_seen.append(nm)
            if nm:
                norm_names.add(database.normalize_search_text(nm))
            st = (r["read_status"] or "unread").strip()
            statuses[st] = statuses.get(st, 0) + 1

        problems: list[str] = []
        if len(norm_names) > 1:
            problems.append("ID has multiple different names")
        for nn in norm_names:
            if len(name_to_ids.get(nn, set())) > 1:
                problems.append("Name appears with different IDs")
                break
        if not id_re.search(pid):
            problems.append(f"ID does not match pattern ({claude_reader.ID_PATTERN})")

        primary_status = "confirmed" if statuses.get("confirmed") else (
            "needs_review" if statuses.get("needs_review") else (
                "failed" if statuses.get("failed") else (
                    "read" if statuses.get("read") else "unread"
                )
            )
        )
        people.append(
            {
                "person_id": pid,
                "name": " / ".join(names_seen) if names_seen else "Not read",
                "names": names_seen,
                "photo_count": len(group),
                "photo_ids": photo_ids,
                "status": primary_status,
                "statuses": statuses,
                "problems": problems,
            }
        )

    return {
        "class_id": int(cls["id"]),
        "class_name": str(cls["name"]),
        "id_pattern": claude_reader.ID_PATTERN,
        "people": people,
        "missing_id_photos": missing_id_photos,
        "problem_count": sum(1 for p in people if p["problems"]) + len(missing_id_photos),
    }


def sanitize_export_segment(val: str, fallback: str = "Unknown") -> str:
    """Create a Windows-safe path segment while preserving Khmer and Latin letters."""
    s = unicodedata.normalize("NFC", val or "")
    s = _ZW_RE.sub("", s)
    s = _WIN_INVALID_RE.sub("_", s)
    s = _WS_RE.sub(" ", s).strip().rstrip(". ")
    return s or fallback


def resolve_original_photo_path(
    row: sqlite3.Row | dict[str, Any],
    organized_dir: Path,
    raw_dir: Path,
) -> Path | None:
    """Resolve original photo path on disk without ever returning thumbnails."""
    in_place = int(row["in_place"] or 0) if "in_place" in row.keys() else 0
    src_path = str(row["source_path"] or "") if "source_path" in row.keys() else ""
    if in_place and src_path:
        p = Path(src_path)
        if p.exists() and p.is_file():
            return p

    rel = str(row["filepath"] or "")
    if rel and not rel.startswith("inplace/"):
        cand = photo_manager.inside(organized_dir, rel)
        if cand is not None and cand.is_file():
            return cand

    oid = str(row["officer_id"] or "unassigned")
    fname = str(row["filename"] or "")
    if fname:
        for base in (organized_dir / oid / fname, raw_dir / fname):
            if base.exists() and base.is_file():
                return base
    return None


def build_class_zip_file(
    db_path: str | Path,
    class_id: int,
    organized_dir: Path,
    raw_dir: Path,
    layout: str = "flat",
) -> tuple[str, Path]:
    """Write a temporary ZIP of original class photos and return (download_filename, temp_path)."""
    conn = _connect(db_path)
    try:
        cls = conn.execute("SELECT id, name FROM classes WHERE id = ?", (class_id,)).fetchone()
        if cls is None:
            raise LookupError("Class not found.")
        rows = conn.execute(
            """
            SELECT id, officer_id, filename, filepath, person_id, person_name,
                   person_name_khmer, person_name_latin, source_path, in_place
            FROM photos
            WHERE class_id = ? AND COALESCE(deleted_at, '') = ''
            ORDER BY id ASC
            """,
            (class_id,),
        ).fetchall()
    finally:
        conn.close()

    safe_cls = sanitize_export_segment(str(cls["name"]), fallback=f"Class_{class_id}")
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f"pac_export_{class_id}_", suffix=".zip")
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)

    used_arcnames: set[str] = set()
    with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for r in rows:
            orig = resolve_original_photo_path(r, organized_dir, raw_dir)
            if orig is None:
                continue
            pid = sanitize_export_segment(database.normalize_id_digits(r["person_id"] or ""), fallback="NO_ID")
            pname = sanitize_export_segment(
                (r["person_name_khmer"] or r["person_name_latin"] or r["person_name"] or "").strip(),
                fallback="Not_read",
            )
            fname = sanitize_export_segment(orig.name, fallback=f"photo_{r['id']}{orig.suffix}")
            if layout == "id":
                arc = f"{safe_cls}/{pid}/{fname}"
            elif layout == "id_name":
                folder = f"{pid}_{pname}" if pname != "Not_read" else pid
                arc = f"{safe_cls}/{sanitize_export_segment(folder, fallback=pid)}/{fname}"
            else:
                arc = f"{safe_cls}/{fname}"

            # Ensure unique archive path inside zip
            if arc in used_arcnames:
                stem = Path(arc).stem
                ext = Path(arc).suffix
                parent = str(Path(arc).parent).replace("\\", "/")
                n = 2
                while f"{parent}/{stem}_{n}{ext}" in used_arcnames:
                    n += 1
                arc = f"{parent}/{stem}_{n}{ext}"
            used_arcnames.add(arc)
            zf.write(orig, arcname=arc)

    return f"{safe_cls}.zip", tmp_path


def build_csv_export(db_path: str | Path, class_id: int | None = None) -> tuple[str, bytes]:
    """Return (filename, utf8_bom_csv_bytes) for one class or all classes."""
    conn = _connect(db_path)
    try:
        cls_label = "all_classes"
        params: list[Any] = []
        where_parts = ["COALESCE(p.deleted_at, '') = ''"]
        if class_id is not None:
            cls = conn.execute("SELECT id, name FROM classes WHERE id = ?", (class_id,)).fetchone()
            if cls is None:
                raise LookupError("Class not found.")
            cls_label = sanitize_export_segment(str(cls["name"]), fallback=f"class_{class_id}")
            where_parts.append("p.class_id = ?")
            params.append(int(class_id))
        where = "WHERE " + " AND ".join(where_parts)

        rows = conn.execute(
            f"""
            SELECT p.filename, COALESCE(c.name, 'Unassigned') AS class_name,
                   p.person_id, p.person_name_khmer, p.person_name_latin,
                   p.person_name, p.read_status
            FROM photos p
            LEFT JOIN classes c ON c.id = p.class_id
            {where}
            ORDER BY c.name COLLATE NOCASE ASC, p.id ASC
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["filename", "class", "ID", "name", "status"])
    for r in rows:
        name = (r["person_name_khmer"] or r["person_name_latin"] or r["person_name"] or "").strip()
        writer.writerow(
            [
                r["filename"] or "",
                r["class_name"] or "Unassigned",
                database.normalize_id_digits(r["person_id"] or ""),
                name,
                r["read_status"] or "unread",
            ]
        )
    return f"pac_photos_{cls_label}.csv", buf.getvalue().encode("utf-8-sig")
