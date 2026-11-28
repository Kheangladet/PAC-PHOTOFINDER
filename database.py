"""
database.py – SQLite connection management, schema initialization, and photo registration
for PAC-PhotoFinder.

Metadata (person_id, person_name_khmer, person_name_latin, rank, raw_text,
read_status, read_reason, plate_source, read_at, name_search_norm) is stored
directly on each photo row, with confirmed corrections archived in
confirmed_corrections.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_KHMER_DIGITS = str.maketrans("០១២៣៤៥៦៧៨៩", "0123456789")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u200e\u200f\ufeff\u2060-\u2064]")


def normalize_search_text(text: str | None) -> str:
    """Normalize name text for search: Unicode NFC, strip zero-width chars, casefold, collapse spaces."""
    if not text:
        return ""
    s = unicodedata.normalize("NFC", str(text))
    s = _ZERO_WIDTH_RE.sub("", s)
    s = s.casefold().strip()
    return re.sub(r"\s+", " ", s)


def normalize_id_digits(text: str | None) -> str:
    """Normalize ID text: convert Khmer numerals ០-៩ to 0-9, strip separators, uppercase."""
    if not text:
        return ""
    s = normalize_search_text(text).translate(_KHMER_DIGITS)
    return re.sub(r"[\s\-_.]", "", s).upper()


# ---------------------------------------------------------------------------
# Connection helper
# ---------------------------------------------------------------------------

def _connect(db_path: str | Path) -> sqlite3.Connection:
    """Return a new SQLite connection with recommended pragmas enabled."""
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# Schema bootstrap
# ---------------------------------------------------------------------------

def init_db(db_path: str | Path) -> None:
    """Ensure photos and audit_log tables exist with all required metadata columns."""
    conn = _connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS photos (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                officer_id        TEXT    DEFAULT '',
                filename          TEXT    NOT NULL,
                filepath          TEXT    UNIQUE NOT NULL,
                thumbnail_path    TEXT    NOT NULL,
                person_id         TEXT    DEFAULT '',
                person_name       TEXT    DEFAULT '',
                person_name_khmer TEXT    DEFAULT '',
                person_name_latin TEXT    DEFAULT '',
                rank              TEXT    DEFAULT '',
                raw_text          TEXT    DEFAULT '',
                read_source       TEXT    DEFAULT '',
                read_confidence   REAL    DEFAULT 0.0,
                read_status       TEXT    DEFAULT 'unread',
                read_reason       TEXT    DEFAULT '',
                plate_source      TEXT    DEFAULT '',
                read_at           TEXT    DEFAULT '',
                name_search_norm  TEXT    DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS confirmed_corrections (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                photo_id          INTEGER NOT NULL,
                filename          TEXT    NOT NULL,
                orig_person_id    TEXT    DEFAULT '',
                orig_name_khmer   TEXT    DEFAULT '',
                orig_name_latin   TEXT    DEFAULT '',
                person_id         TEXT    DEFAULT '',
                person_name_khmer TEXT    DEFAULT '',
                person_name_latin TEXT    DEFAULT '',
                rank              TEXT    DEFAULT '',
                confirmed_at      TEXT    NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                ts           TEXT NOT NULL,
                action       TEXT NOT NULL,
                query_id     TEXT,
                query_name   TEXT,
                result_count INTEGER DEFAULT 0,
                detail       TEXT DEFAULT '',
                actor        TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS users (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                username             TEXT NOT NULL,
                username_norm        TEXT NOT NULL UNIQUE,
                password_hash        TEXT NOT NULL,
                role                 TEXT NOT NULL DEFAULT 'viewer',
                is_active            INTEGER NOT NULL DEFAULT 1,
                must_change_password INTEGER NOT NULL DEFAULT 0,
                created_at           TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at           TEXT NOT NULL DEFAULT (datetime('now')),
                last_login_at        TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS user_sessions (
                token_hash    TEXT PRIMARY KEY,
                user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                csrf_token    TEXT NOT NULL,
                expires_at    TEXT NOT NULL,
                remember_me   INTEGER NOT NULL DEFAULT 0,
                created_at    TEXT NOT NULL DEFAULT (datetime('now')),
                last_seen_at  TEXT NOT NULL DEFAULT (datetime('now')),
                ip_address    TEXT NOT NULL DEFAULT '',
                user_agent    TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS login_attempts (
                key            TEXT PRIMARY KEY,
                fail_count     INTEGER NOT NULL DEFAULT 0,
                lockout_level  INTEGER NOT NULL DEFAULT 0,
                locked_until   TEXT NOT NULL DEFAULT '',
                updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);
            CREATE INDEX IF NOT EXISTS idx_sessions_user ON user_sessions(user_id);
            CREATE INDEX IF NOT EXISTS idx_sessions_exp ON user_sessions(expires_at);
            """
        )

        # Migration: ensure new columns exist if migrating an existing DB (ALTER TABLE only, never delete data)
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(photos)").fetchall()}
        new_cols = {
            "person_id": "TEXT DEFAULT ''",
            "person_name": "TEXT DEFAULT ''",
            "person_name_khmer": "TEXT DEFAULT ''",
            "person_name_latin": "TEXT DEFAULT ''",
            "rank": "TEXT DEFAULT ''",
            "raw_text": "TEXT DEFAULT ''",
            "read_source": "TEXT DEFAULT ''",
            "read_confidence": "REAL DEFAULT 0.0",
            "read_status": "TEXT DEFAULT 'unread'",
            "read_reason": "TEXT DEFAULT ''",
            "plate_source": "TEXT DEFAULT ''",
            "read_at": "TEXT DEFAULT ''",
            "name_search_norm": "TEXT DEFAULT ''",
        }
        for col_name, col_type in new_cols.items():
            if col_name not in cols:
                try:
                    conn.execute(f"ALTER TABLE photos ADD COLUMN {col_name} {col_type}")
                except sqlite3.OperationalError:
                    pass

        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_photos_person_id ON photos(person_id);
            CREATE INDEX IF NOT EXISTS idx_photos_person_name ON photos(person_name COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_photos_name_khmer ON photos(person_name_khmer COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_photos_name_latin ON photos(person_name_latin COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_photos_name_norm ON photos(name_search_norm);
            CREATE INDEX IF NOT EXISTS idx_photos_read_status ON photos(read_status);
            CREATE INDEX IF NOT EXISTS idx_photos_officer_id ON photos(officer_id);
            CREATE INDEX IF NOT EXISTS idx_photos_filepath ON photos(filepath);
            CREATE INDEX IF NOT EXISTS idx_photos_filename ON photos(filename);
            """
        )

        # Remove legacy foreign key to old officers table if migrating an existing DB (never strip classes FK!)
        fk_rows = [
            r for r in conn.execute("PRAGMA foreign_key_list(photos)").fetchall()
            if str(r["table"]).lower() == "officers"
        ]
        if fk_rows:
            conn.execute("PRAGMA foreign_keys=OFF;")
            conn.executescript(
                """
                BEGIN;
                CREATE TABLE photos_new (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    officer_id        TEXT    DEFAULT '',
                    filename          TEXT    NOT NULL,
                    filepath          TEXT    UNIQUE NOT NULL,
                    thumbnail_path    TEXT    NOT NULL,
                    person_id         TEXT    DEFAULT '',
                    person_name       TEXT    DEFAULT '',
                    person_name_khmer TEXT    DEFAULT '',
                    person_name_latin TEXT    DEFAULT '',
                    rank              TEXT    DEFAULT '',
                    raw_text          TEXT    DEFAULT '',
                    read_source       TEXT    DEFAULT '',
                    read_confidence   REAL    DEFAULT 0.0,
                    read_status       TEXT    DEFAULT 'unread',
                    read_reason       TEXT    DEFAULT '',
                    plate_source      TEXT    DEFAULT '',
                    read_at           TEXT    DEFAULT '',
                    name_search_norm  TEXT    DEFAULT ''
                );
                INSERT INTO photos_new (
                    id, officer_id, filename, filepath, thumbnail_path, person_id, person_name,
                    person_name_khmer, person_name_latin, rank, raw_text, read_source,
                    read_confidence, read_status, read_reason, plate_source, read_at, name_search_norm
                )
                SELECT id, COALESCE(officer_id, ''), filename, filepath, thumbnail_path,
                       COALESCE(person_id, ''), COALESCE(person_name, ''),
                       COALESCE(person_name_khmer, ''), COALESCE(person_name_latin, ''),
                       COALESCE(rank, ''), COALESCE(raw_text, ''), COALESCE(read_source, ''),
                       COALESCE(read_confidence, 0.0), COALESCE(read_status, 'unread'),
                       COALESCE(read_reason, ''), COALESCE(plate_source, ''),
                       COALESCE(read_at, ''), COALESCE(name_search_norm, '')
                FROM photos;
                DROP TABLE photos;
                ALTER TABLE photos_new RENAME TO photos;
                COMMIT;
                """
            )
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_photos_person_id ON photos(person_id);
                CREATE INDEX IF NOT EXISTS idx_photos_person_name ON photos(person_name COLLATE NOCASE);
                CREATE INDEX IF NOT EXISTS idx_photos_name_khmer ON photos(person_name_khmer COLLATE NOCASE);
                CREATE INDEX IF NOT EXISTS idx_photos_name_latin ON photos(person_name_latin COLLATE NOCASE);
                CREATE INDEX IF NOT EXISTS idx_photos_name_norm ON photos(name_search_norm);
                CREATE INDEX IF NOT EXISTS idx_photos_read_status ON photos(read_status);
                CREATE INDEX IF NOT EXISTS idx_photos_officer_id ON photos(officer_id);
                CREATE INDEX IF NOT EXISTS idx_photos_filepath ON photos(filepath);
                CREATE INDEX IF NOT EXISTS idx_photos_filename ON photos(filename);
                """
            )

        # Backfill person_name_khmer / person_name_latin / name_search_norm from legacy person_name when empty
        for r in conn.execute(
            "SELECT id, person_name, person_name_khmer, person_name_latin, name_search_norm FROM photos"
        ).fetchall():
            pname = (r["person_name"] or "").strip()
            kh = (r["person_name_khmer"] or "").strip()
            lat = (r["person_name_latin"] or "").strip()
            if pname and not kh and not lat:
                if re.search(r"[\u1780-\u17FF]", pname):
                    kh = pname
                else:
                    lat = pname
            norm = normalize_search_text(f"{kh} {lat}".strip() or pname)
            if kh != (r["person_name_khmer"] or "") or lat != (r["person_name_latin"] or "") or norm != (r["name_search_norm"] or ""):
                conn.execute(
                    "UPDATE photos SET person_name_khmer = ?, person_name_latin = ?, name_search_norm = ? WHERE id = ?",
                    (kh, lat, norm, r["id"]),
                )

        # Populate person_id from officer_id for backward compatibility (skip 'unassigned')
        conn.execute(
            "UPDATE photos SET person_id = officer_id WHERE (person_id IS NULL OR person_id = '') AND officer_id != '' AND LOWER(officer_id) != 'unassigned';"
        )
        conn.execute("UPDATE photos SET person_id = '' WHERE LOWER(person_id) = 'unassigned';")

        # Class workflow tables and columns (safe startup migration, never delete existing data)
        import datetime as _dt
        import re as _re
        import unicodedata as _ud

        def _norm_cls(val: str) -> str:
            s = _ud.normalize("NFC", val or "")
            s = _re.sub(r"[\u200b-\u200f\ufeff\u2060\u00ad]", "", s)
            s = _re.sub(r"\s+", " ", s).strip()
            return s.casefold()

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS classes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                name_normalized TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                notes TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS import_jobs (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                total INTEGER NOT NULL DEFAULT 0,
                done INTEGER NOT NULL DEFAULT 0,
                imported INTEGER NOT NULL DEFAULT 0,
                duplicates_skipped INTEGER NOT NULL DEFAULT 0,
                errors_json TEXT NOT NULL DEFAULT '[]',
                duplicates_json TEXT NOT NULL DEFAULT '[]',
                items_json TEXT NOT NULL DEFAULT '[]',
                in_place INTEGER NOT NULL DEFAULT 0,
                staging_dir TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS delete_jobs (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                total INTEGER NOT NULL DEFAULT 0,
                done INTEGER NOT NULL DEFAULT 0,
                removed INTEGER NOT NULL DEFAULT 0,
                missing INTEGER NOT NULL DEFAULT 0,
                untouched_external INTEGER NOT NULL DEFAULT 0,
                errors_json TEXT NOT NULL DEFAULT '[]',
                backup_path TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_classes_norm ON classes(name_normalized);
            """
        )

        cols_after = {row["name"] for row in conn.execute("PRAGMA table_info(photos)").fetchall()}
        class_photo_cols = {
            "class_id": "INTEGER REFERENCES classes(id)",
            "sha256": "TEXT DEFAULT ''",
            "exif_taken_at": "TEXT DEFAULT ''",
            "source_path": "TEXT DEFAULT ''",
            "in_place": "INTEGER NOT NULL DEFAULT 0",
            "deleted_at": "TEXT DEFAULT ''",
            "deleted_by": "TEXT DEFAULT ''",
            "deleted_class_name": "TEXT DEFAULT ''",
            "session_name": "TEXT DEFAULT ''",
        }
        for col_name, col_type in class_photo_cols.items():
            if col_name not in cols_after:
                try:
                    conn.execute(f"ALTER TABLE photos ADD COLUMN {col_name} {col_type}")
                except sqlite3.OperationalError:
                    pass

        class_cols = {row["name"] for row in conn.execute("PRAGMA table_info(classes)").fetchall()}
        for col_name, col_type in {
            "batch_year": "TEXT NOT NULL DEFAULT ''",
            "updated_at": "TEXT NOT NULL DEFAULT ''",
            "last_imported_at": "TEXT NOT NULL DEFAULT ''",
        }.items():
            if col_name not in class_cols:
                try:
                    conn.execute(f"ALTER TABLE classes ADD COLUMN {col_name} {col_type}")
                except sqlite3.OperationalError:
                    pass

        imp_cols = {row["name"] for row in conn.execute("PRAGMA table_info(import_jobs)").fetchall()}
        for col_name, col_type in {
            "target_class_id": "INTEGER",
            "class_name": "TEXT NOT NULL DEFAULT ''",
            "class_batch": "TEXT NOT NULL DEFAULT ''",
            "class_notes": "TEXT NOT NULL DEFAULT ''",
            "created_new_class": "INTEGER NOT NULL DEFAULT 0",
            "corrupt_count": "INTEGER NOT NULL DEFAULT 0",
            "ignored_count": "INTEGER NOT NULL DEFAULT 0",
            "auto_read_after": "INTEGER NOT NULL DEFAULT 0",
            "cancelled": "INTEGER NOT NULL DEFAULT 0",
            "rollback_on_fail": "INTEGER NOT NULL DEFAULT 1",
            "corrupt_json": "TEXT NOT NULL DEFAULT '[]'",
            "ignored_json": "TEXT NOT NULL DEFAULT '[]'",
            "imported_photo_ids_json": "TEXT NOT NULL DEFAULT '[]'",
            "keep_subfolders": "INTEGER NOT NULL DEFAULT 0",
        }.items():
            if col_name not in imp_cols:
                try:
                    conn.execute(f"ALTER TABLE import_jobs ADD COLUMN {col_name} {col_type}")
                except sqlite3.OperationalError:
                    pass

        audit_cols = {row["name"] for row in conn.execute("PRAGMA table_info(audit_log)").fetchall()}
        if "actor" not in audit_cols:
            try:
                conn.execute("ALTER TABLE audit_log ADD COLUMN actor TEXT DEFAULT ''")
            except sqlite3.OperationalError:
                pass

        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_photos_class_id ON photos(class_id);
            CREATE INDEX IF NOT EXISTS idx_photos_class_status ON photos(class_id, read_status);
            CREATE INDEX IF NOT EXISTS idx_photos_sha256 ON photos(sha256);
            CREATE INDEX IF NOT EXISTS idx_photos_person_id ON photos(person_id);
            CREATE INDEX IF NOT EXISTS idx_photos_read_status ON photos(read_status);
            CREATE INDEX IF NOT EXISTS idx_photos_name_norm ON photos(name_search_norm);
            CREATE INDEX IF NOT EXISTS idx_photos_deleted_at ON photos(deleted_at);
            CREATE INDEX IF NOT EXISTS idx_photos_deleted_class ON photos(deleted_at, class_id);
            """
        )

        conn.execute(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('trash_retention_days', '30')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('max_zip_mb', '4096')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('zip_keep_subfolders', '0')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('danger_pin_enabled', '0')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('danger_pin_hash', '')"
        )

        # Ensure default "Unassigned" class exists and assign unassigned photos safely
        now_iso = _dt.datetime.now(_dt.timezone.utc).isoformat()
        conn.execute(
            """
            INSERT OR IGNORE INTO classes (name, name_normalized, created_at, notes)
            VALUES (?, ?, ?, ?)
            """,
            ("Unassigned", _norm_cls("Unassigned"), now_iso, "Default class for unassigned photos"),
        )
        unassigned_row = conn.execute(
            "SELECT id FROM classes WHERE name_normalized = ?",
            (_norm_cls("Unassigned"),),
        ).fetchone()
        if unassigned_row is not None:
            conn.execute(
                "UPDATE photos SET class_id = ? WHERE class_id IS NULL",
                (unassigned_row["id"],),
            )

        # Migrate old absolute paths if any (preserve in-place and class_ folder paths!)
        for r in conn.execute("SELECT id, officer_id, filename, filepath, COALESCE(in_place, 0) AS in_place FROM photos").fetchall():
            if r["in_place"] or str(r["filepath"] or "").startswith(("class_", "inplace/")):
                continue
            oid = r["officer_id"] or "unassigned"
            rel = f"{oid}/{r['filename']}"
            if r["filepath"] != rel:
                if conn.execute("SELECT 1 FROM photos WHERE filepath = ?", (rel,)).fetchone():
                    conn.execute("DELETE FROM photos WHERE id = ?", (r["id"],))
                else:
                    conn.execute("UPDATE photos SET filepath = ? WHERE id = ?", (rel, r["id"]))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Officers / Persons from Photos
# ---------------------------------------------------------------------------

def list_officers(db_path: str | Path, q: str = "", limit: int = 5000) -> list[dict[str, Any]]:
    """Return distinct officers/persons extracted from photos, optionally filtered."""
    conn = _connect(db_path)
    try:
        sql = """
            SELECT person_id AS id,
                   MAX(CASE WHEN person_name != '' THEN person_name ELSE '' END) AS name,
                   '' AS rank,
                   '' AS squad,
                   COUNT(*) AS photos
            FROM photos
            WHERE person_id != '' AND COALESCE(deleted_at, '') = ''
        """
        args: list[Any] = []
        if q.strip():
            esc = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pat = f"%{esc}%"
            sql += " AND (person_id LIKE ? ESCAPE '\\' OR person_name LIKE ? ESCAPE '\\')"
            args.extend([pat, pat])
        sql += " GROUP BY person_id ORDER BY person_id LIMIT ?"
        args.append(limit)

        result = []
        for r in conn.execute(sql, args).fetchall():
            item = dict(r)
            if not item["name"]:
                item["name"] = f"Officer {item['id']}"
            result.append(item)
        return result
    finally:
        conn.close()


def officer_exists(db_path: str | Path, officer_id: str) -> bool:
    """Check if an officer ID exists in the indexed photos."""
    conn = _connect(db_path)
    try:
        return conn.execute(
            "SELECT 1 FROM photos WHERE (person_id = ? OR officer_id = ?) AND COALESCE(deleted_at, '') = ''",
            (officer_id, officer_id),
        ).fetchone() is not None
    finally:
        conn.close()


def update_officer(db_path: str | Path, officer_id: str, name: str, rank: str = "", squad: str = "") -> bool:
    """Update a person's name across all their active indexed photos."""
    conn = _connect(db_path)
    try:
        pname = name.strip()
        kh = pname if re.search(r"[\u1780-\u17FF]", pname) else ""
        lat = "" if kh else pname
        norm = normalize_search_text(pname)
        cur = conn.execute(
            """
            UPDATE photos
            SET person_name = ?,
                person_name_khmer = CASE WHEN ? != '' THEN ? ELSE person_name_khmer END,
                person_name_latin = CASE WHEN ? != '' THEN ? ELSE person_name_latin END,
                rank = CASE WHEN ? != '' THEN ? ELSE rank END,
                name_search_norm = ?,
                read_status = 'confirmed',
                read_source = 'manual'
            WHERE (person_id = ? OR officer_id = ?) AND COALESCE(deleted_at, '') = ''
            """,
            (pname, kh, kh, lat, lat, rank.strip(), rank.strip(), norm, officer_id, officer_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Photo registration
# ---------------------------------------------------------------------------

def get_photo_thumb(db_path: str | Path, filepath: str) -> str | None:
    """Return the stored thumbnail name for an already-indexed photo, else None."""
    conn = _connect(db_path)
    try:
        r = conn.execute("SELECT thumbnail_path FROM photos WHERE filepath = ?", (filepath,)).fetchone()
        return r["thumbnail_path"] if r else None
    finally:
        conn.close()


def record_photo(
    db_path: str | Path,
    officer_id: str,
    filename: str,
    filepath: str,
    thumbnail_path: str,
) -> bool:
    """Idempotently register a photo file in the database.

    *filepath* should be ``<officer_id>/<filename>`` (relative to photos/organized/).
    Returns ``True`` when a new row was inserted, ``False`` if it already existed.
    """
    conn = _connect(db_path)
    try:
        pid_val = "" if officer_id.lower() == "unassigned" else officer_id
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO photos (officer_id, filename, filepath, thumbnail_path, person_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (officer_id, filename, filepath, thumbnail_path, pid_val),
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def remove_missing_photos(db_path: str | Path, organized_dir: str | Path) -> int:
    """Delete DB rows whose file no longer exists on disk (skipping in_place and trashed refs). Returns rows removed."""
    organized = Path(organized_dir)
    conn = _connect(db_path)
    try:
        gone = [
            r["id"]
            for r in conn.execute(
                "SELECT id, officer_id, filename, filepath, COALESCE(in_place, 0) AS in_place, COALESCE(deleted_at, '') AS deleted_at FROM photos"
            ).fetchall()
            if not r["in_place"]
            and not r["deleted_at"]
            and not (organized / r["filepath"]).is_file()
            and not (organized / r["officer_id"] / r["filename"]).is_file()
        ]
        for pid in gone:
            conn.execute("DELETE FROM photos WHERE id = ?", (pid,))
        conn.commit()
        return len(gone)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------

def get_system_stats(db_path: str | Path) -> dict[str, Any]:
    """Return aggregate counts for the dashboard header (active photos only)."""
    conn = _connect(db_path)
    try:
        officer_count = conn.execute(
            "SELECT COUNT(DISTINCT person_id) FROM photos WHERE person_id != '' AND COALESCE(deleted_at, '') = ''"
        ).fetchone()[0]
        photo_count = conn.execute("SELECT COUNT(*) FROM photos WHERE COALESCE(deleted_at, '') = ''").fetchone()[0]
        review_count = conn.execute(
            "SELECT COUNT(*) FROM photos WHERE read_status = 'needs_review' AND COALESCE(deleted_at, '') = ''"
        ).fetchone()[0]
        return {
            "officer_count": officer_count,
            "photo_count": photo_count,
            "review_count": review_count,
        }
    finally:
        conn.close()
