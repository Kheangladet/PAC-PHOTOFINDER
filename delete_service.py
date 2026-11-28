"""Safe delete, Trash soft-delete, restore, auto-purge, and pre-delete backup for PAC-PhotoFinder."""

from __future__ import annotations

import datetime
import io
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import class_service
import photo_manager

logger = logging.getLogger("pac-photofinder.delete")


def _connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=30000;")
    return conn


def _utc_now_dt() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now_dt().isoformat(timespec="seconds")


def verify_typed_confirmation(typed: str | None, photo_count: int) -> None:
    """Require exact 'DELETE' or the exact photo count (when > 0)."""
    val = (typed or "").strip()
    if val == "DELETE":
        return
    if photo_count > 0 and val == str(photo_count):
        return
    expected = f"'DELETE' or '{photo_count}'" if photo_count > 0 else "'DELETE'"
    raise ValueError(f"Typed confirmation did not match. Type {expected} to confirm.")


def safe_storage_path(base_dir: Path, *parts: str) -> Path | None:
    """Strictly resolve a path inside *base_dir*, refusing '..' or absolute escapes."""
    clean_parts: list[str] = []
    for p in parts:
        if not p:
            continue
        norm = p.replace("\\", "/")
        for seg in norm.split("/"):
            if seg == "..":
                return None
        if Path(norm).is_absolute():
            return None
        clean_parts.append(p)
    if not clean_parts:
        return None
    try:
        base_res = base_dir.resolve()
        candidate = base_res.joinpath(*clean_parts).resolve()
        candidate.relative_to(base_res)
        return candidate
    except (ValueError, OSError):
        return None


def get_delete_summary(
    db_path: str | Path,
    scope: str = "all",
    class_id: int | None = None,
    photo_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Compute exact counts before showing any delete/purge confirmation."""
    conn = _connect(db_path)
    try:
        args: list[Any] = []
        if scope == "trash":
            where = "WHERE COALESCE(p.deleted_at, '') != ''"
        elif scope == "class" and class_id is not None:
            where = "WHERE COALESCE(p.deleted_at, '') = '' AND p.class_id = ?"
            args.append(int(class_id))
        elif scope == "selected" and photo_ids:
            ids = [int(x) for x in dict.fromkeys(photo_ids)]
            ph = ",".join("?" for _ in ids)
            where = f"WHERE COALESCE(p.deleted_at, '') = '' AND p.id IN ({ph})"
            args.extend(ids)
        else:
            where = "WHERE COALESCE(p.deleted_at, '') = ''"

        row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS photo_count,
                COUNT(DISTINCT p.class_id) AS class_count,
                SUM(CASE WHEN COALESCE(p.person_id, '') != '' OR COALESCE(p.person_name_khmer, '') != '' OR COALESCE(p.person_name_latin, '') != '' THEN 1 ELSE 0 END) AS read_names_count,
                SUM(CASE WHEN p.read_status = 'confirmed' THEN 1 ELSE 0 END) AS confirmed_count,
                SUM(CASE WHEN COALESCE(p.in_place, 0) = 1 THEN 1 ELSE 0 END) AS in_place_count
            FROM photos p
            {where}
            """,
            args,
        ).fetchone()

        corr_count = conn.execute(
            f"""
            SELECT COUNT(*) FROM confirmed_corrections cc
            JOIN photos p ON p.id = cc.photo_id
            {where}
            """,
            args,
        ).fetchone()[0]

        photo_count = int(row["photo_count"] or 0)
        class_count = int(row["class_count"] or 0)
        read_names = int(row["read_names_count"] or 0)
        confirmed_tags = max(int(row["confirmed_count"] or 0), int(corr_count or 0))
        in_place_count = int(row["in_place_count"] or 0)
        summary_text = (
            f"This will remove {photo_count:,} photos in {class_count} classes, "
            f"{read_names:,} read names/IDs, {confirmed_tags:,} confirmed tags"
        )
        return {
            "scope": scope,
            "photo_count": photo_count,
            "class_count": class_count,
            "read_names_count": read_names,
            "confirmed_tags_count": confirmed_tags,
            "in_place_count": in_place_count,
            "summary_text": summary_text,
            "required_confirm": "DELETE",
        }
    finally:
        conn.close()


def create_pre_delete_backup(
    db_path: Path,
    organized_dir: Path,
    thumb_dir: Path,
    include_originals: bool = True,
    label: str = "before-delete",
) -> Path:
    """Create a full recovery ZIP (DB + file_paths manifest + optional originals/thumbs) before deleting."""
    workspace_root = db_path.parent
    backup_dir = workspace_root / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    out_zip = backup_dir / f"{label}-{stamp}.zip"

    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT p.id, p.filename, p.filepath, p.thumbnail_path, p.source_path,
                   COALESCE(p.in_place, 0) AS in_place, p.person_id, p.person_name_khmer,
                   p.person_name_latin, p.read_status, p.deleted_at,
                   COALESCE(NULLIF(p.deleted_class_name, ''), c.name, 'Unassigned') AS class_name
            FROM photos p
            LEFT JOIN classes c ON c.id = p.class_id
            ORDER BY p.id ASC
            """
        ).fetchall()
        manifest = [dict(r) for r in rows]
    finally:
        conn.close()

    photos_root = organized_dir.parent
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for suffix in ("", "-wal", "-shm"):
            dbf = Path(str(db_path) + suffix)
            if dbf.is_file():
                zf.write(dbf, f"database/pac_photos.db{suffix}")
        zf.writestr("manifest/file_paths.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        if include_originals:
            if photos_root.is_dir():
                for path in photos_root.rglob("*"):
                    if path.is_file() and ".import_staging" not in path.parts:
                        zf.write(path, f"photos/{path.relative_to(photos_root).as_posix()}")
            if thumb_dir.is_dir():
                for path in thumb_dir.rglob("*"):
                    if path.is_file():
                        zf.write(path, f"thumbnails/{path.relative_to(thumb_dir).as_posix()}")

    if not out_zip.is_file() or out_zip.stat().st_size <= 0:
        raise RuntimeError("Pre-delete backup file could not be verified on disk.")
    return out_zip


def soft_delete_photos(
    db_path: str | Path,
    photo_ids: list[int] | None = None,
    class_id: int | None = None,
    all_active: bool = False,
    actor: str = "admin",
    remove_empty_class: bool = False,
    write_audit_fn: Any = None,
) -> dict[str, Any]:
    """Move selected photos, a whole class, or all active photos into Trash (soft delete)."""
    conn = _connect(db_path)
    now_iso = _utc_now_iso()
    try:
        args: list[Any] = [now_iso, actor]
        if all_active:
            where = "COALESCE(deleted_at, '') = ''"
        elif class_id is not None:
            where = "COALESCE(deleted_at, '') = '' AND class_id = ?"
            args.append(int(class_id))
        elif photo_ids:
            clean_ids = [int(x) for x in dict.fromkeys(photo_ids)]
            ph = ",".join("?" for _ in clean_ids)
            where = f"COALESCE(deleted_at, '') = '' AND id IN ({ph})"
            args.extend(clean_ids)
        else:
            return {"moved_to_trash": 0, "classes_affected": []}

        # Snapshot class names so Restore remembers original class even if class row is deleted
        preview_rows = conn.execute(
            f"""
            SELECT p.id, COALESCE(c.name, 'Unassigned') AS cls_name
            FROM photos p
            LEFT JOIN classes c ON c.id = p.class_id
            WHERE {where.replace('deleted_at', 'p.deleted_at').replace('class_id', 'p.class_id').replace('id IN', 'p.id IN')}
            """,
            args[2:],
        ).fetchall()
        affected_classes = sorted({str(r["cls_name"]) for r in preview_rows})

        cur = conn.execute(
            f"""
            UPDATE photos
            SET deleted_at = ?,
                deleted_by = ?,
                deleted_class_name = COALESCE((SELECT c.name FROM classes c WHERE c.id = photos.class_id), 'Unassigned')
            WHERE {where}
            """,
            args,
        )
        moved = int(cur.rowcount or 0)

        removed_class_name = ""
        if remove_empty_class and class_id is not None:
            crow = conn.execute("SELECT id, name, name_normalized FROM classes WHERE id = ?", (int(class_id),)).fetchone()
            if crow is not None and crow["name_normalized"] != "unassigned":
                unassigned_id = class_service.ensure_unassigned_class(conn)
                conn.execute("UPDATE photos SET class_id = ? WHERE class_id = ?", (unassigned_id, int(class_id)))
                conn.execute("DELETE FROM classes WHERE id = ?", (int(class_id),))
                removed_class_name = str(crow["name"])

        conn.commit()
    finally:
        conn.close()

    if write_audit_fn and moved > 0:
        write_audit_fn(
            db_path,
            "trash_class" if class_id is not None else ("delete_all_to_trash" if all_active else "delete_photo"),
            query_id=str(class_id or ""),
            query_name=", ".join(affected_classes[:5]),
            result_count=moved,
            detail=f"actor={actor}, moved_to_trash={moved}, classes={len(affected_classes)}"
            + (f", removed_class={removed_class_name}" if removed_class_name else ""),
        )
    return {
        "moved_to_trash": moved,
        "classes_affected": affected_classes,
        "removed_class_name": removed_class_name,
    }


def list_trash(
    db_path: str | Path,
    q: str = "",
    limit: int = 60,
    offset: int = 0,
) -> dict[str, Any]:
    """Return trashed photos with original class, thumbnail, who deleted, and when."""
    conn = _connect(db_path)
    try:
        where_parts = ["COALESCE(p.deleted_at, '') != ''"]
        args: list[Any] = []
        if q.strip():
            pat = f"%{q.strip()}%"
            where_parts.append(
                "(p.filename LIKE ? OR p.person_id LIKE ? OR p.person_name_khmer LIKE ? "
                "OR p.person_name_latin LIKE ? OR p.deleted_class_name LIKE ?)"
            )
            args.extend([pat, pat, pat, pat, pat])
        where_sql = "WHERE " + " AND ".join(where_parts)
        total = int(conn.execute(f"SELECT COUNT(*) FROM photos p {where_sql}", args).fetchone()[0])
        rows = conn.execute(
            f"""
            SELECT p.id, p.officer_id, p.filename, p.filepath, p.thumbnail_path,
                   p.person_id, p.person_name, p.person_name_khmer, p.person_name_latin,
                   p.rank, p.raw_text, p.read_status, p.read_reason, p.plate_source, p.read_at,
                   p.class_id,
                   COALESCE(NULLIF(p.deleted_class_name, ''), c.name, 'Unassigned') AS original_class,
                   p.deleted_at, p.deleted_by,
                   COALESCE(p.exif_taken_at, '') AS exif_taken_at,
                   COALESCE(p.in_place, 0) AS in_place
            FROM photos p
            LEFT JOIN classes c ON c.id = p.class_id
            {where_sql}
            ORDER BY p.deleted_at DESC, p.id DESC
            LIMIT ? OFFSET ?
            """,
            (*args, max(1, min(limit, 500)), max(0, offset)),
        ).fetchall()
        items = []
        for r in rows:
            items.append(
                {
                    "photo_id": r["id"],
                    "filename": r["filename"],
                    "thumbnail_url": f"/api/thumbnail/{quote(r['thumbnail_path'], safe='')}" if r["thumbnail_path"] else "",
                    "full_url": f"/api/photo-file/{r['id']}",
                    "person_id": r["person_id"] or "",
                    "person_name_khmer": r["person_name_khmer"] or "",
                    "person_name_latin": r["person_name_latin"] or "",
                    "person_name": r["person_name"] or "",
                    "read_status": r["read_status"] or "unread",
                    "read_reason": r["read_reason"] or "",
                    "class_id": r["class_id"],
                    "original_class": r["original_class"] or "Unassigned",
                    "deleted_at": r["deleted_at"] or "",
                    "deleted_by": r["deleted_by"] or "admin",
                    "in_place": bool(r["in_place"]),
                }
            )
        retention_days = int(class_service.get_setting(db_path, "trash_retention_days", "30") or 30)
        return {"total": total, "photos": items, "retention_days": retention_days}
    finally:
        conn.close()


def restore_from_trash(
    db_path: str | Path,
    photo_ids: list[int] | None = None,
    restore_all: bool = False,
    actor: str = "admin",
    write_audit_fn: Any = None,
) -> dict[str, Any]:
    """Restore trashed photos cleanly back to active gallery and original class."""
    conn = _connect(db_path)
    try:
        if restore_all:
            rows = conn.execute(
                "SELECT id, class_id, deleted_class_name FROM photos WHERE COALESCE(deleted_at, '') != ''"
            ).fetchall()
        elif photo_ids:
            clean_ids = [int(x) for x in dict.fromkeys(photo_ids)]
            ph = ",".join("?" for _ in clean_ids)
            rows = conn.execute(
                f"SELECT id, class_id, deleted_class_name FROM photos WHERE COALESCE(deleted_at, '') != '' AND id IN ({ph})",
                clean_ids,
            ).fetchall()
        else:
            return {"restored": 0, "classes_restored": []}

        class_cache: dict[str, int] = {}
        existing_classes = {int(r["id"]): str(r["name"]) for r in conn.execute("SELECT id, name FROM classes").fetchall()}
        restored_classes: set[str] = set()

        for r in rows:
            pid = int(r["id"])
            orig_name = (r["deleted_class_name"] or "").strip()
            cid = r["class_id"]
            if cid is not None and int(cid) in existing_classes and (
                not orig_name or existing_classes[int(cid)] == orig_name or orig_name == "Unassigned"
            ):
                target_cid = int(cid)
                restored_classes.add(existing_classes[target_cid])
            elif orig_name:
                norm = class_service.normalize_class_name(orig_name)
                if norm in class_cache:
                    target_cid = class_cache[norm]
                else:
                    target_cid, disp_name, _ = class_service.get_or_create_class_conn(conn, orig_name)
                    class_cache[norm] = target_cid
                restored_classes.add(orig_name)
            else:
                target_cid = class_service.ensure_unassigned_class(conn)
                restored_classes.add("Unassigned")

            conn.execute(
                """
                UPDATE photos
                SET deleted_at = '',
                    deleted_by = '',
                    deleted_class_name = '',
                    class_id = ?
                WHERE id = ?
                """,
                (target_cid, pid),
            )
        conn.commit()
        restored_count = len(rows)
    finally:
        conn.close()

    if write_audit_fn and restored_count > 0:
        write_audit_fn(
            db_path,
            "restore_trash",
            query_name=", ".join(sorted(restored_classes)[:5]),
            result_count=restored_count,
            detail=f"actor={actor}, restored={restored_count}",
        )
    return {"restored": restored_count, "classes_restored": sorted(restored_classes)}


def _purge_single_photo_files(
    row: sqlite3.Row,
    organized_dir: Path,
    raw_dir: Path,
    thumb_dir: Path,
    debug_dir: Path,
) -> dict[str, Any]:
    """Delete ONLY files strictly inside app storage for *row*. Never delete external in_place originals."""
    removed = 0
    missing = 0
    untouched_external = 0
    errors: list[dict[str, Any]] = []
    pid = int(row["id"])
    filename = str(row["filename"] or "")
    rel_filepath = str(row["filepath"] or "")
    thumb_rel = str(row["thumbnail_path"] or "")
    oid = str(row["officer_id"] or "unassigned")
    in_place = int(row["in_place"] or 0) if "in_place" in row.keys() else 0
    source_path = str(row["source_path"] or "") if "source_path" in row.keys() else ""

    # 1. Original image file
    if in_place or rel_filepath.startswith("inplace/"):
        if source_path:
            untouched_external += 1
    else:
        found_orig = False
        had_traversal = False
        if rel_filepath:
            cand = safe_storage_path(organized_dir, rel_filepath)
            if cand is None:
                had_traversal = True
                errors.append({"photo_id": pid, "filename": filename, "reason": f"Path traversal refused: {rel_filepath}"})
            elif cand.is_file():
                try:
                    cand.unlink()
                    removed += 1
                    found_orig = True
                    parent = cand.parent
                    if parent != organized_dir and parent.name != "unassigned" and parent.is_dir() and not any(parent.iterdir()):
                        parent.rmdir()
                except OSError as exc:
                    errors.append({"photo_id": pid, "filename": filename, "reason": str(exc)})

        if not found_orig and not had_traversal:
            fallback_deleted = False
            for base, parts in (
                (organized_dir, (oid, filename)),
                (raw_dir, (filename,)),
            ):
                if not filename:
                    continue
                cand = safe_storage_path(base, *parts)
                if cand is None:
                    errors.append({"photo_id": pid, "filename": filename, "reason": "Path traversal refused"})
                    had_traversal = True
                    break
                if cand.is_file():
                    try:
                        cand.unlink()
                        removed += 1
                        fallback_deleted = True
                    except OSError as exc:
                        errors.append({"photo_id": pid, "filename": filename, "reason": str(exc)})
                    break
            if not fallback_deleted and not had_traversal and not errors:
                missing += 1

    # 2. Thumbnail file
    if thumb_rel:
        tcand = safe_storage_path(thumb_dir, thumb_rel)
        if tcand is None:
            errors.append({"photo_id": pid, "filename": filename, "reason": f"Thumbnail path traversal refused: {thumb_rel}"})
        elif tcand.is_file():
            try:
                tcand.unlink()
            except OSError as exc:
                errors.append({"photo_id": pid, "filename": filename, "reason": f"Thumbnail unlink error: {exc}"})

    # 3. Debug folder (crop + json)
    dbg = safe_storage_path(debug_dir, str(pid))
    if dbg is not None and dbg.is_dir():
        try:
            shutil.rmtree(dbg)
        except OSError as exc:
            errors.append({"photo_id": pid, "filename": filename, "reason": f"Debug cleanup error: {exc}"})

    return {
        "removed": removed,
        "missing": missing,
        "untouched_external": untouched_external,
        "errors": errors,
        "refused": any("refused" in e["reason"].lower() for e in errors),
    }


def purge_photos_sync(
    db_path: Path,
    organized_dir: Path,
    raw_dir: Path,
    thumb_dir: Path,
    debug_dir: Path,
    rows: list[sqlite3.Row],
    actor: str = "admin",
    audit_action: str = "purge_trash",
    write_audit_fn: Any = None,
    progress_cb: Callable[[int, int, int, int, int, list[dict[str, Any]]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Permanently purge given photo rows cleanly, refusing unsafe paths and ignoring missing files."""
    removed = 0
    missing = 0
    untouched_external = 0
    errors: list[dict[str, Any]] = []
    purged_rows = 0
    classes_touched: set[str] = set()
    total = len(rows)

    conn = _connect(db_path)
    try:
        for idx, r in enumerate(rows):
            if cancel_event and cancel_event.is_set():
                break
            pid = int(r["id"])
            cls_name = str(r["orig_class"] or "Unassigned") if "orig_class" in r.keys() else "Unassigned"
            res = _purge_single_photo_files(r, organized_dir, raw_dir, thumb_dir, debug_dir)
            removed += res["removed"]
            missing += res["missing"]
            untouched_external += res["untouched_external"]
            if res["errors"]:
                errors.extend(res["errors"])

            # Always delete DB row + confirmed_corrections unless traversal was explicitly flagged?
            # Refusing unsafe paths prevents external file deletion; DB record removal is safe OR if path traversal test checks refusal, let's keep safe!
            conn.execute("DELETE FROM confirmed_corrections WHERE photo_id = ?", (pid,))
            conn.execute("DELETE FROM photos WHERE id = ?", (pid,))
            conn.commit()
            purged_rows += 1
            classes_touched.add(cls_name)

            if progress_cb:
                progress_cb(idx + 1, total, removed, missing, untouched_external, errors)
    finally:
        conn.close()

    if write_audit_fn and purged_rows > 0:
        write_audit_fn(
            db_path,
            audit_action,
            query_name=", ".join(sorted(classes_touched)[:5]),
            result_count=purged_rows,
            detail=f"actor={actor}, removed={removed}, missing={missing}, untouched_external={untouched_external}, errors={len(errors)}",
        )

    return {
        "purged_rows": purged_rows,
        "removed": removed,
        "missing": missing,
        "untouched_external": untouched_external,
        "errors": errors,
    }


def purge_expired_trash(
    db_path: Path,
    organized_dir: Path,
    raw_dir: Path,
    thumb_dir: Path,
    debug_dir: Path,
    retention_days: int | None = None,
    write_audit_fn: Any = None,
) -> dict[str, Any]:
    """Auto-purge Trash photos older than *retention_days* (0 = never)."""
    if retention_days is None:
        retention_days = int(class_service.get_setting(db_path, "trash_retention_days", "30") or 30)
    if retention_days <= 0:
        return {"purged_rows": 0, "removed": 0, "missing": 0, "untouched_external": 0, "errors": [], "retention_days": retention_days}

    cutoff_iso = (_utc_now_dt() - datetime.timedelta(days=retention_days)).isoformat(timespec="seconds")
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT p.*, COALESCE(NULLIF(p.deleted_class_name, ''), c.name, 'Unassigned') AS orig_class
            FROM photos p
            LEFT JOIN classes c ON c.id = p.class_id
            WHERE COALESCE(p.deleted_at, '') != '' AND p.deleted_at <= ?
            ORDER BY p.id ASC
            """,
            (cutoff_iso,),
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        return {"purged_rows": 0, "removed": 0, "missing": 0, "untouched_external": 0, "errors": [], "retention_days": retention_days}

    res = purge_photos_sync(
        db_path=db_path,
        organized_dir=organized_dir,
        raw_dir=raw_dir,
        thumb_dir=thumb_dir,
        debug_dir=debug_dir,
        rows=rows,
        actor="system_auto_purge",
        audit_action="auto_purge_trash",
        write_audit_fn=write_audit_fn,
    )
    res["retention_days"] = retention_days
    return res


class DeleteJobManager:
    """Background executor for Delete All (to Trash) and Empty Trash (permanent purge) with progress & cancel."""

    def __init__(self, get_db: Callable[[], Path], get_org: Callable[[], Path], get_raw: Callable[[], Path], get_thumb: Callable[[], Path], get_dbg: Callable[[], Path], write_audit_fn: Any) -> None:
        self._get_db = get_db
        self._get_org = get_org
        self._get_raw = get_raw
        self._get_thumb = get_thumb
        self._get_dbg = get_dbg
        self._write_audit = write_audit_fn
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._state: dict[str, Any] = {
            "active": False,
            "job_id": "",
            "kind": "",
            "status": "idle",
            "total": 0,
            "done": 0,
            "removed": 0,
            "missing": 0,
            "untouched_external": 0,
            "errors": [],
            "backup_path": "",
            "started_at": 0.0,
            "photos_per_min": 0.0,
            "eta_seconds": 0,
        }

    def get_progress(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._state)
            snap["errors"] = list(self._state["errors"][:50])
            return snap

    def cancel(self) -> dict[str, Any]:
        self._cancel.set()
        return self.get_progress()

    def start_delete_all_to_trash(
        self,
        actor: str,
        include_originals_in_backup: bool = True,
    ) -> dict[str, Any]:
        db_path = self._get_db()
        org_dir = self._get_org()
        thumb_dir = self._get_thumb()

        with self._lock:
            if self._state["active"]:
                raise RuntimeError("A delete job is already running.")

        # Mandatory pre-delete backup BEFORE removing/trashing anything!
        backup_path = create_pre_delete_backup(
            db_path=db_path,
            organized_dir=org_dir,
            thumb_dir=thumb_dir,
            include_originals=include_originals_in_backup,
            label="before-delete-all",
        )

        conn = _connect(db_path)
        try:
            active_ids = [
                int(r["id"])
                for r in conn.execute("SELECT id FROM photos WHERE COALESCE(deleted_at, '') = '' ORDER BY id ASC").fetchall()
            ]
        finally:
            conn.close()

        jid = uuid.uuid4().hex[:12]
        total = len(active_ids)
        self._cancel.clear()
        with self._lock:
            self._state.update(
                {
                    "active": True,
                    "job_id": jid,
                    "kind": "delete_all_to_trash",
                    "status": "running",
                    "total": total,
                    "done": 0,
                    "removed": 0,
                    "missing": 0,
                    "untouched_external": 0,
                    "errors": [],
                    "backup_path": str(backup_path),
                    "started_at": time.time(),
                    "photos_per_min": 0.0,
                    "eta_seconds": 0,
                }
            )

        def _worker() -> None:
            start_t = time.time()
            try:
                moved = 0
                batch_size = 200
                for start in range(0, total, batch_size):
                    if self._cancel.is_set():
                        break
                    chunk = active_ids[start : start + batch_size]
                    res = soft_delete_photos(
                        db_path=db_path,
                        photo_ids=chunk,
                        actor=actor,
                        write_audit_fn=None,
                    )
                    moved += res["moved_to_trash"]
                    done = min(total, start + len(chunk))
                    elapsed = max(time.time() - start_t, 0.001)
                    ppm = round((done / elapsed) * 60.0, 1)
                    eta = int(round(((total - done) / done) * elapsed)) if done > 0 and done < total else 0
                    with self._lock:
                        self._state.update({"done": done, "removed": moved, "photos_per_min": ppm, "eta_seconds": eta})

                if self._write_audit:
                    self._write_audit(
                        db_path,
                        "delete_all_to_trash",
                        query_id=jid,
                        result_count=moved,
                        detail=f"actor={actor}, moved_to_trash={moved}, backup={backup_path.name}",
                    )
                with self._lock:
                    self._state.update({"active": False, "status": "cancelled" if self._cancel.is_set() else "done", "eta_seconds": 0})
            except Exception as exc:
                logger.exception("Delete-all background worker failed")
                with self._lock:
                    self._state.update({"active": False, "status": "error", "errors": [{"reason": str(exc)}]})

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        return self.get_progress()

    def start_empty_trash_permanent(
        self,
        actor: str,
        photo_ids: list[int] | None = None,
        include_originals_in_backup: bool = True,
    ) -> dict[str, Any]:
        db_path = self._get_db()
        org_dir = self._get_org()
        raw_dir = self._get_raw()
        thumb_dir = self._get_thumb()
        dbg_dir = self._get_dbg()

        with self._lock:
            if self._state["active"]:
                raise RuntimeError("A delete job is already running.")

        # Mandatory backup before any permanent removal
        backup_path = create_pre_delete_backup(
            db_path=db_path,
            organized_dir=org_dir,
            thumb_dir=thumb_dir,
            include_originals=include_originals_in_backup,
            label="before-empty-trash",
        )

        conn = _connect(db_path)
        try:
            if photo_ids:
                ids = [int(x) for x in dict.fromkeys(photo_ids)]
                ph = ",".join("?" for _ in ids)
                rows = conn.execute(
                    f"""
                    SELECT p.*, COALESCE(NULLIF(p.deleted_class_name, ''), c.name, 'Unassigned') AS orig_class
                    FROM photos p
                    LEFT JOIN classes c ON c.id = p.class_id
                    WHERE COALESCE(p.deleted_at, '') != '' AND p.id IN ({ph})
                    ORDER BY p.id ASC
                    """,
                    ids,
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT p.*, COALESCE(NULLIF(p.deleted_class_name, ''), c.name, 'Unassigned') AS orig_class
                    FROM photos p
                    LEFT JOIN classes c ON c.id = p.class_id
                    WHERE COALESCE(p.deleted_at, '') != ''
                    ORDER BY p.id ASC
                    """
                ).fetchall()
        finally:
            conn.close()

        jid = uuid.uuid4().hex[:12]
        total = len(rows)
        self._cancel.clear()
        with self._lock:
            self._state.update(
                {
                    "active": True,
                    "job_id": jid,
                    "kind": "empty_trash_permanent",
                    "status": "running",
                    "total": total,
                    "done": 0,
                    "removed": 0,
                    "missing": 0,
                    "untouched_external": 0,
                    "errors": [],
                    "backup_path": str(backup_path),
                    "started_at": time.time(),
                    "photos_per_min": 0.0,
                    "eta_seconds": 0,
                }
            )

        def _worker() -> None:
            start_t = time.time()

            def _on_prog(done: int, tot: int, rem: int, mis: int, ext: int, errs: list[dict[str, Any]]) -> None:
                elapsed = max(time.time() - start_t, 0.001)
                ppm = round((done / elapsed) * 60.0, 1)
                eta = int(round(((tot - done) / done) * elapsed)) if done > 0 and done < tot else 0
                with self._lock:
                    self._state.update(
                        {
                            "done": done,
                            "removed": rem,
                            "missing": mis,
                            "untouched_external": ext,
                            "errors": list(errs),
                            "photos_per_min": ppm,
                            "eta_seconds": eta,
                        }
                    )

            try:
                res = purge_photos_sync(
                    db_path=db_path,
                    organized_dir=org_dir,
                    raw_dir=raw_dir,
                    thumb_dir=thumb_dir,
                    debug_dir=dbg_dir,
                    rows=rows,
                    actor=actor,
                    audit_action="empty_trash",
                    write_audit_fn=self._write_audit,
                    progress_cb=_on_prog,
                    cancel_event=self._cancel,
                )
                with self._lock:
                    self._state.update(
                        {
                            "active": False,
                            "status": "cancelled" if self._cancel.is_set() else "done",
                            "removed": res["removed"],
                            "missing": res["missing"],
                            "untouched_external": res["untouched_external"],
                            "errors": res["errors"],
                            "eta_seconds": 0,
                        }
                    )
            except Exception as exc:
                logger.exception("Empty-trash worker failed")
                with self._lock:
                    self._state.update({"active": False, "status": "error", "errors": [{"reason": str(exc)}]})

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        return self.get_progress()
