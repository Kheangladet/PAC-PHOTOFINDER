"""
search.py – Search logic querying photos table directly for PAC-PhotoFinder.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    from rapidfuzz import fuzz
except ImportError:
    fuzz = None

FUZZY_THRESHOLD = 80
_ZERO_WIDTH = re.compile(r"[\u200b\u200c\u200d\u200e\u200f\ufeff\u2060-\u2064]")
_KHMER_DIGITS = str.maketrans("០១២៣៤៥៦៧៨៩", "0123456789")


def normalize_text(text: str | None) -> str:
    """Trim, Unicode NFC, casefold, collapse whitespace, strip zero-width characters."""
    if not text:
        return ""
    text = unicodedata.normalize("NFC", str(text))
    text = _ZERO_WIDTH.sub("", text)
    text = text.casefold().strip()
    return re.sub(r"\s+", " ", text)


def normalize_id(text: str | None) -> str:
    """Convert Khmer numerals to 0-9, strip spaces/separators, uppercase."""
    if not text:
        return ""
    s = normalize_text(text).translate(_KHMER_DIGITS)
    return re.sub(r"[\s\-_.]", "", s).upper()


def _connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def query_officer_photos(
    db_path: str | Path,
    raw_query: str,
    squad: str = "",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Search photos by person_id or person_name directly on the photos table.

    Exact match first, then fuzzy match with rapidfuzz. Accepts Khmer digits and 0-9.
    """
    norm_q = normalize_text(raw_query)
    id_q = normalize_id(raw_query)
    if not norm_q:
        return []

    conn = _connect(db_path)
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
        kh_col = "person_name_khmer" if "person_name_khmer" in cols else "'' AS person_name_khmer"
        lat_col = "person_name_latin" if "person_name_latin" in cols else "'' AS person_name_latin"
        norm_col = "name_search_norm" if "name_search_norm" in cols else "'' AS name_search_norm"
        rank_col = "rank" if "rank" in cols else "'' AS rank"
        raw_col = "raw_text" if "raw_text" in cols else "'' AS raw_text"
        reason_col = "read_reason" if "read_reason" in cols else "'' AS read_reason"
        del_filter = "WHERE COALESCE(deleted_at, '') = ''" if "deleted_at" in cols else ""

        rows = conn.execute(
            f"""
            SELECT id, officer_id, filename, filepath, thumbnail_path,
                   person_id, person_name, {kh_col}, {lat_col}, {norm_col},
                   {rank_col}, {raw_col}, read_status, read_confidence, {reason_col}
            FROM photos
            {del_filter}
            ORDER BY id DESC
            """
        ).fetchall()
        if not rows:
            return []

        # 1. Exact ID match (Khmer digits or Arabic 0-9)
        exact_id = [
            r for r in rows
            if id_q and (
                normalize_id(r["person_id"]) == id_q
                or normalize_id(r["officer_id"]) == id_q
                or normalize_id(r["raw_text"]) == id_q
            )
        ]
        if exact_id:
            return _group_photo_rows(exact_id, match_type="id_exact", confidence=1.0)

        # 2. Exact Name match (Khmer, Latin, or normalized column)
        exact_name = [
            r for r in rows
            if norm_q in {
                normalize_text(r["person_name"]),
                normalize_text(r["person_name_khmer"]),
                normalize_text(r["person_name_latin"]),
                normalize_text(r["name_search_norm"]),
            } - {""}
        ]
        if exact_name:
            return _group_photo_rows(exact_name, match_type="name_exact", confidence=0.95)

        # 3. Fuzzy match (list all matching people, do not guess)
        fuzzy_hits: list[tuple[float, sqlite3.Row]] = []
        for r in rows:
            norm_id = normalize_id(r["person_id"] or r["officer_id"])
            name_targets = [
                normalize_text(r["person_name_khmer"]),
                normalize_text(r["person_name_latin"]),
                normalize_text(r["person_name"]),
                normalize_text(r["name_search_norm"]),
            ]
            name_targets = [t for t in name_targets if t]

            score_id = fuzz.WRatio(id_q, norm_id) if (fuzz and id_q and norm_id) else (100 if (id_q and id_q in norm_id) else 0)
            if id_q and norm_id and id_q in norm_id:
                score_id = max(score_id, 92.0)

            score_name = 0.0
            for tgt in name_targets:
                s = fuzz.WRatio(norm_q, tgt) if fuzz else (100 if norm_q in tgt else 0)
                if norm_q in tgt:
                    s = max(s, 92.0)
                score_name = max(score_name, s)

            best_score = max(score_id, score_name)
            if best_score >= FUZZY_THRESHOLD:
                fuzzy_hits.append((best_score, r))

        if fuzzy_hits:
            fuzzy_hits.sort(key=lambda t: t[0], reverse=True)
            top_score = fuzzy_hits[0][0]
            matched_rows = [item[1] for item in fuzzy_hits]
            return _group_photo_rows(matched_rows, match_type="fuzzy", confidence=round(top_score / 100, 4))

        return []
    finally:
        conn.close()


def _group_photo_rows(rows: list[sqlite3.Row], match_type: str, confidence: float) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for r in rows:
        kh = (r["person_name_khmer"] or "").strip() if "person_name_khmer" in r.keys() else ""
        lat = (r["person_name_latin"] or "").strip() if "person_name_latin" in r.keys() else ""
        display_name = kh or lat or (r["person_name"] or "").strip() or (f"Officer {r['person_id']}" if r["person_id"] else "Not read")
        key = r["person_id"] or display_name or r["officer_id"] or f"photo_{r['id']}"
        if key not in groups:
            groups[key] = {
                "officer_id": r["person_id"] or (r["officer_id"] if r["officer_id"] != "unassigned" else "") or "Unassigned",
                "name": display_name,
                "name_khmer": kh,
                "name_latin": lat,
                "rank": r["rank"] if "rank" in r.keys() else "",
                "squad": "",
                "match_type": match_type,
                "confidence": confidence,
                "photos": [],
            }
        oid = r["officer_id"] or r["person_id"] or "unassigned"
        groups[key]["photos"].append(
            {
                "photo_id": r["id"],
                "filename": r["filename"],
                "thumbnail_url": f"/api/thumbnail/{quote(r['thumbnail_path'], safe='')}",
                "full_url": f"/api/full-photo/{quote(oid, safe='')}/{quote(r['filename'], safe='')}",
                "person_id": r["person_id"] or "",
                "person_name_khmer": kh,
                "person_name_latin": lat,
                "read_status": r["read_status"] or "unread",
                "read_reason": r["read_reason"] if "read_reason" in r.keys() else "",
            }
        )
    return list(groups.values())


def search_by_id(db_path: str | Path, officer_id: str) -> dict[str, Any] | None:
    """Look up an officer by exact ID on the photos table."""
    results = query_officer_photos(db_path, officer_id)
    return results[0] if results else None
