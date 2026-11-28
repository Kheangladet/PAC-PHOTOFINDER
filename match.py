"""
match.py – Person-to-photo matching engine for PAC-PhotoFinder.

Matches directly against the photos table (person_id, person_name, filename).

Five-tier matching:
    1. ID exact match  (confidence 1.0)
    2. Name exact match after normalization  (0.95)
    3. Name fuzzy match via rapidfuzz  (score / 100)
    4. Filename/metadata match via regex  (0.7)
    5. Face-search fallback stub  (0.5)
"""

from __future__ import annotations

import logging
import re
import sqlite3
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, Field

try:
    from rapidfuzz import fuzz
except ImportError:
    fuzz = None

logger = logging.getLogger("pac-photofinder.match")

FUZZY_THRESHOLD: int = 85
FILENAME_ID_RE: str = r"(PAC[\-_]?\d+)"
FILENAME_NAME_RE: str = r"^([A-Za-z\u1780-\u17FF]+(?:[_ ][A-Za-z\u1780-\u17FF]+)+)"


# ---------------------------------------------------------------------------
# Pydantic response models
# ---------------------------------------------------------------------------

class PersonInfo(BaseModel):
    id: str
    name: str
    rank: str = ""
    squad: str = ""


class PhotoMatch(BaseModel):
    photo_id: int
    path: str
    filename: str
    thumbnail_url: str
    full_url: str
    taken_at: str | None = None
    match_type: str
    confidence: float


class MatchResult(BaseModel):
    person: PersonInfo | None = None
    photos: list[PhotoMatch] = Field(default_factory=list)
    candidates: list[PersonInfo] = Field(default_factory=list)
    conflict: bool = False
    total: int = 0
    query_id: str | None = None
    query_name: str | None = None


# ---------------------------------------------------------------------------
# Text normalization
# ---------------------------------------------------------------------------

_ZERO_WIDTH = re.compile(r"[\u200b\u200c\u200d\u200e\u200f\ufeff\u2060-\u2064]")
_KHMER_DIGITS = str.maketrans("០១២៣៤៥៦៧៨៩", "0123456789")


def normalize_text(text: str | None) -> str:
    """Trim, NFC, casefold, collapse whitespace, strip zero-width chars."""
    if not text:
        return ""
    text = unicodedata.normalize("NFC", str(text))
    text = _ZERO_WIDTH.sub("", text)
    text = text.casefold().strip()
    return re.sub(r"\s+", " ", text)


def normalize_id(text: str | None) -> str:
    """Normalize IDs: convert Khmer numerals ០-៩ to 0-9, remove separators, uppercase."""
    if not text:
        return ""
    s = normalize_text(text).translate(_KHMER_DIGITS)
    return re.sub(r"[\s\-_.]", "", s).upper()


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.row_factory = sqlite3.Row
    return conn


def ensure_match_schema(db_path: str | Path) -> None:
    """Create audit_log table and extra indexes if they don't exist."""
    conn = _connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                ts           TEXT    NOT NULL,
                action       TEXT    NOT NULL,
                query_id     TEXT,
                query_name   TEXT,
                result_count INTEGER DEFAULT 0,
                detail       TEXT DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_photos_person_name
                ON photos(person_name COLLATE NOCASE);

            CREATE INDEX IF NOT EXISTS idx_photos_filename
                ON photos(filename);

            CREATE INDEX IF NOT EXISTS idx_audit_ts
                ON audit_log(ts);
            """
        )
        conn.commit()
    finally:
        conn.close()


def _write_audit(
    db_path: str | Path,
    action: str,
    query_id: str | None,
    query_name: str | None,
    result_count: int,
    detail: str = "",
) -> None:
    conn = _connect(db_path)
    try:
        conn.execute(
            "INSERT INTO audit_log (ts, action, query_id, query_name, result_count, detail) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                datetime.utcnow().isoformat(timespec="seconds"),
                action,
                query_id,
                query_name,
                result_count,
                detail,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def require_permission(user: Any = None) -> None:
    pass


def face_search(
    db_path: str | Path,
    officer_id: str,
    limit: int = 50,
) -> list[dict[str, Any]]:
    return []


# ---------------------------------------------------------------------------
# Internal fetch helpers
# ---------------------------------------------------------------------------

def _photo_row_to_match(
    row: sqlite3.Row, match_type: str, confidence: float
) -> PhotoMatch:
    oid = row["officer_id"] or row["person_id"] or "unassigned"
    fname = row["filename"]
    return PhotoMatch(
        photo_id=row["id"],
        path=f"{oid}/{fname}",
        filename=fname,
        thumbnail_url=f"/api/thumbnail/{quote(row['thumbnail_path'], safe='')}",
        full_url=f"/api/full-photo/{quote(oid, safe='')}/{quote(fname, safe='')}",
        taken_at=None,
        match_type=match_type,
        confidence=round(confidence, 4),
    )


def _fetch_photos(
    conn: sqlite3.Connection,
    person_id: str,
    match_type: str,
    confidence: float,
    limit: int,
    offset: int,
) -> tuple[list[PhotoMatch], int]:
    total = conn.execute(
        "SELECT COUNT(*) FROM photos WHERE (person_id = ? OR officer_id = ?) AND COALESCE(deleted_at, '') = ''",
        (person_id, person_id),
    ).fetchone()[0]
    rows = conn.execute(
        "SELECT id, officer_id, person_id, filename, thumbnail_path "
        "FROM photos WHERE (person_id = ? OR officer_id = ?) AND COALESCE(deleted_at, '') = '' ORDER BY filename DESC "
        "LIMIT ? OFFSET ?",
        (person_id, person_id, limit, offset),
    ).fetchall()
    return [_photo_row_to_match(r, match_type, confidence) for r in rows], total


def _get_distinct_persons(conn: sqlite3.Connection) -> list[dict[str, str]]:
    """Return distinct active people from the photos table."""
    rows = conn.execute(
        """
        SELECT person_id AS id,
               MAX(CASE WHEN person_name != '' THEN person_name ELSE '' END) AS name,
               '' AS rank,
               '' AS squad
        FROM photos
        WHERE (person_id != '' OR person_name != '') AND COALESCE(deleted_at, '') = ''
        GROUP BY person_id
        """
    ).fetchall()
    persons = []
    for r in rows:
        pname = r["name"] or f"Officer {r['id']}"
        persons.append({"id": r["id"], "name": pname, "rank": "", "squad": ""})
    return persons


# ---------------------------------------------------------------------------
# Tier helpers
# ---------------------------------------------------------------------------

def _tier1_id_exact(conn: sqlite3.Connection, query_id: str) -> dict[str, str] | None:
    qid = normalize_id(query_id)
    if not qid:
        return None
    rows = conn.execute(
        "SELECT person_id, officer_id, person_name, person_name_khmer, person_name_latin FROM photos "
        "WHERE (person_id != '' OR officer_id != '') AND COALESCE(deleted_at, '') = ''"
    ).fetchall()
    for r in rows:
        pid = r["person_id"] or r["officer_id"]
        if normalize_id(pid) == qid or normalize_id(r["officer_id"]) == qid:
            pname = r["person_name_khmer"] or r["person_name_latin"] or r["person_name"] or f"Officer {pid}"
            return {"id": pid, "name": pname, "rank": "", "squad": ""}
    return None


def _tier2_name_exact(conn: sqlite3.Connection, norm_name: str) -> list[dict[str, str]]:
    persons = _get_distinct_persons(conn)
    return [p for p in persons if normalize_text(p["name"]) == norm_name]


def _tier3_name_fuzzy(
    conn: sqlite3.Connection, norm_name: str, threshold: int
) -> list[tuple[dict[str, str], float]]:
    if not fuzz:
        return []
    persons = _get_distinct_persons(conn)
    results: list[tuple[dict[str, str], float]] = []
    for p in persons:
        score = fuzz.WRatio(norm_name, normalize_text(p["name"]))
        if score >= threshold:
            results.append((p, score))
    results.sort(key=lambda t: t[1], reverse=True)
    return results


def _tier4_filename(
    conn: sqlite3.Connection,
    query_id: str | None,
    query_name: str | None,
    limit: int,
    offset: int,
) -> tuple[PersonInfo | None, list[PhotoMatch], int]:
    photos: list[PhotoMatch] = []
    person: PersonInfo | None = None

    if query_id:
        pattern = re.compile(re.escape(query_id.strip()), re.IGNORECASE)
        rows = conn.execute(
            "SELECT id, officer_id, person_id, filename, thumbnail_path FROM photos WHERE COALESCE(deleted_at, '') = '' ORDER BY filename DESC"
        ).fetchall()
        matched = [r for r in rows if pattern.search(r["filename"])]
        total = len(matched)
        for r in matched[offset : offset + limit]:
            photos.append(_photo_row_to_match(r, "filename_id", 0.7))
        if matched:
            pid = matched[0]["person_id"] or matched[0]["officer_id"]
            person = PersonInfo(id=pid, name=f"Officer {pid}")
        return person, photos, total

    if query_name:
        norm = normalize_text(query_name)
        tokens = norm.split()
        rows = conn.execute(
            "SELECT id, officer_id, person_id, filename, thumbnail_path FROM photos WHERE COALESCE(deleted_at, '') = '' ORDER BY filename DESC"
        ).fetchall()
        matched = []
        for r in rows:
            fn_clean = re.sub(r"[^a-z\u1780-\u17ff]+", " ", r["filename"].casefold())
            if all(t in fn_clean for t in tokens):
                matched.append(r)
        total = len(matched)
        for r in matched[offset : offset + limit]:
            photos.append(_photo_row_to_match(r, "filename_name", 0.7))
        return None, photos, total

    return None, [], 0


# ---------------------------------------------------------------------------
# Main matching function
# ---------------------------------------------------------------------------

def match_person_to_photos(
    query_id: str | None = None,
    query_name: str | None = None,
    db: str | Path = "pac_photos.db",
    limit: int = 50,
    offset: int = 0,
    fuzzy_threshold: int = FUZZY_THRESHOLD,
) -> MatchResult:
    require_permission()

    qid = (query_id or "").strip() or None
    qname = (query_name or "").strip() or None
    norm_name = normalize_text(qname) if qname else ""

    result = MatchResult(query_id=qid, query_name=qname)

    conn = _connect(db)
    try:
        id_person: dict[str, str] | None = None
        name_persons: list[dict[str, str]] = []

        if qid:
            id_person = _tier1_id_exact(conn, qid)
        if norm_name:
            name_persons = _tier2_name_exact(conn, norm_name)

        # Conflict check
        if qid and qname and id_person and name_persons:
            id_set = {id_person["id"]}
            name_set = {r["id"] for r in name_persons}
            if not id_set & name_set:
                result.conflict = True
                result.candidates = [PersonInfo(**id_person)] + [
                    PersonInfo(**r) for r in name_persons
                ]
                _write_audit(
                    db,
                    "match_conflict",
                    qid,
                    qname,
                    0,
                    f"id→{id_person['id']} name→{[r['id'] for r in name_persons]}",
                )
                return result

        # Tier 1: ID exact
        if qid and id_person:
            result.person = PersonInfo(**id_person)
            photos, total = _fetch_photos(
                conn, id_person["id"], "id_exact", 1.0, limit, offset
            )
            if photos:
                result.photos = photos
                result.total = total
                _write_audit(db, "match_id_exact", qid, qname, total)
                return result

        # Tier 2: Name exact
        if norm_name and name_persons:
            if len(name_persons) == 1:
                person = name_persons[0]
                result.person = PersonInfo(**person)
                photos, total = _fetch_photos(
                    conn, person["id"], "name_exact", 0.95, limit, offset
                )
                result.photos = photos
                result.total = total
                _write_audit(db, "match_name_exact", qid, qname, total)
                return result
            else:
                result.candidates = [PersonInfo(**r) for r in name_persons]
                _write_audit(db, "match_ambiguous", qid, qname, 0)
                return result

        # Tier 3: Name fuzzy
        if norm_name:
            fuzzy_hits = _tier3_name_fuzzy(conn, norm_name, fuzzy_threshold)
            if fuzzy_hits:
                if len(fuzzy_hits) == 1 or (
                    len(fuzzy_hits) > 1 and fuzzy_hits[0][1] - fuzzy_hits[1][1] >= 5
                ):
                    person, score = fuzzy_hits[0]
                    result.person = PersonInfo(**person)
                    photos, total = _fetch_photos(
                        conn, person["id"], "name_fuzzy", round(score / 100, 4), limit, offset
                    )
                    result.photos = photos
                    result.total = total
                    _write_audit(db, "match_name_fuzzy", qid, qname, total)
                    return result
                else:
                    result.candidates = [PersonInfo(**r) for r, _ in fuzzy_hits]
                    _write_audit(db, "match_ambiguous_fuzzy", qid, qname, 0)
                    return result

        # Tier 4: Filename match
        person, photos, total = _tier4_filename(conn, qid, qname, limit, offset)
        if photos:
            result.person = person
            result.photos = photos
            result.total = total
            _write_audit(db, "match_filename", qid, qname, total)
            return result

        # Tier 5: Face fallback
        if qid:
            face_results = face_search(db, qid, limit=limit)
            if face_results:
                if id_person and result.person is None:
                    result.person = PersonInfo(**id_person)
                for fr in face_results[offset : offset + limit]:
                    score = min(fr.get("score", 0.5), 0.5)
                    oid = fr.get("officer_id") or "unassigned"
                    fname = fr.get("filename") or ""
                    result.photos.append(
                        PhotoMatch(
                            photo_id=fr["photo_id"],
                            path=fr.get("filepath", f"{oid}/{fname}"),
                            filename=fname,
                            thumbnail_url=f"/api/thumbnail/{quote(fr.get('thumbnail_path', ''), safe='')}",
                            full_url=f"/api/full-photo/{quote(oid, safe='')}/{quote(fname, safe='')}",
                            taken_at=None,
                            match_type="face_suggested",
                            confidence=round(score, 4),
                        )
                    )
                result.total = len(face_results)
                _write_audit(db, "match_face_fallback", qid, qname, len(face_results))
                return result

        _write_audit(db, "match_none", qid, qname, 0)
        return result
    finally:
        conn.close()
