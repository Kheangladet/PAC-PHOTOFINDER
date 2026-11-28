"""
test_match.py – Tests for the person-to-photo matching engine.

Uses a temporary folder so it never touches the real database.

Run:
    python test_match.py                       (standalone)
    python -m pytest test_match.py -v          (with pytest)
"""

from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from PIL import Image

import database
import match
import photo_manager

# ---------------------------------------------------------------------------
# Shared temp environment
# ---------------------------------------------------------------------------

TMP = Path(tempfile.mkdtemp(prefix="pac_match_"))
DB = TMP / "t.db"
ORG = TMP / "organized"
RAW = TMP / "raw"
THUMBS = TMP / "thumbs"

for d in (ORG, RAW, THUMBS):
    d.mkdir()


def _jpg(path: Path, color=(120, 80, 40)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (300, 400), color).save(path, "JPEG")


def _setup():
    """Populate the test database with photos and person metadata."""
    database.init_db(DB)
    match.ensure_match_schema(DB)

    # Photos for PAC12345
    for i in range(5):
        _jpg(ORG / "PAC12345" / f"DSC_{i:04d}.jpg", (i * 40, 80, 40))
    # Photos for PAC12346, PAC12347, PAC12348, PAC12349, PAC12350
    _jpg(ORG / "PAC12346" / "DSC_0001.jpg")
    _jpg(ORG / "PAC12347" / "DSC_0001.jpg")
    _jpg(ORG / "PAC12348" / "DSC_0001.jpg")
    _jpg(ORG / "PAC12349" / "DSC_0001.jpg")
    # A photo with the officer ID in its filename (for tier 4)
    _jpg(ORG / "PAC12350" / "PAC12350_001.jpg")
    # A photo with a name-like filename
    _jpg(ORG / "PAC12350" / "Heng_Borey_01.jpg")

    photo_manager.sync_organized_directory(DB, ORG, THUMBS)

    people = [
        ("PAC12345", "Sok Dara"),
        ("PAC12346", "Sok Darith"),
        ("PAC12347", "Chan Vireak"),
        ("PAC12348", "Sok Maly"),
        ("PAC12349", "Sok Vannak"),
        ("PAC12350", "Heng Borey"),
    ]
    conn = database._connect(DB)
    for pid, pname in people:
        conn.execute(
            "UPDATE photos SET person_id = ?, person_name = ?, read_status = 'confirmed' WHERE officer_id = ?",
            (pid, pname, pid),
        )
    conn.commit()
    conn.close()


_setup()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_tier1_id_exact():
    """Tier 1: exact ID match returns person + photos at confidence 1.0."""
    r = match.match_person_to_photos(query_id="PAC12345", db=DB)
    assert r.person is not None
    assert r.person.id == "PAC12345"
    assert r.person.name == "Sok Dara"
    assert len(r.photos) == 5
    assert r.total == 5
    for p in r.photos:
        assert p.match_type == "id_exact"
        assert p.confidence == 1.0
    assert not r.conflict
    assert r.candidates == []


def test_tier2_name_exact_normalized():
    """Tier 2: extra spaces + lowercase → normalized exact match at 0.95."""
    r = match.match_person_to_photos(query_name="sok dara ", db=DB)
    assert r.person is not None
    assert r.person.id == "PAC12345"
    assert len(r.photos) == 5
    for p in r.photos:
        assert p.match_type == "name_exact"
        assert p.confidence == 0.95


def test_tier3_name_fuzzy():
    """Tier 3: 'Sokdara' fuzzy-matches 'Sok Dara' with confidence ~0.9."""
    r = match.match_person_to_photos(query_name="Sokdara", db=DB)
    # Should find a match via fuzzy (or possibly name-exact if normalization
    # collapses; either way the person should be PAC12345)
    assert r.person is not None
    assert r.person.id == "PAC12345"
    assert len(r.photos) > 0
    for p in r.photos:
        assert p.match_type in ("name_exact", "name_fuzzy")
        assert p.confidence >= 0.80


def test_tier3_khmer_name():
    """Tier 3 / Tier 2: Khmer name handling after normalization."""
    _jpg(ORG / "PAC-KH01" / "kh.jpg")
    photo_manager.sync_organized_directory(DB, ORG, THUMBS)
    conn = database._connect(DB)
    conn.execute("UPDATE photos SET person_id = 'PAC-KH01', person_name = 'សុខ សោភា', read_status = 'confirmed' WHERE officer_id = 'PAC-KH01'")
    conn.commit()
    conn.close()

    r = match.match_person_to_photos(query_name="សុខ សោភា", db=DB)
    assert r.person is not None
    assert r.person.id == "PAC-KH01"
    assert r.person.name == "សុខ សោភា"
    assert len(r.photos) >= 1


def test_ambiguous_name():
    """Multiple people match 'Sok' → returns candidates[], no photos."""
    r = match.match_person_to_photos(query_name="Sok", db=DB)
    # "Sok" should fuzzy-match several people (Sok Dara, Sok Darith, Sok Maly, Sok Vannak)
    assert r.person is None
    assert len(r.candidates) >= 2
    assert r.photos == []


def test_conflict_id_name_mismatch():
    """ID and name point to different people → conflict=True + candidates."""
    r = match.match_person_to_photos(
        query_id="PAC12345", query_name="Chan Vireak", db=DB,
    )
    assert r.conflict is True
    assert len(r.candidates) >= 2
    ids = {c.id for c in r.candidates}
    assert "PAC12345" in ids
    assert "PAC12347" in ids
    assert r.photos == []


def test_not_found():
    """Non-existent ID returns empty result (no crash)."""
    r = match.match_person_to_photos(query_id="DOESNOTEXIST", db=DB)
    assert r.person is None
    assert r.photos == []
    assert r.total == 0


def test_face_fallback_stub():
    """Tier 5: face-search fallback fires when ID exists but has no photos."""
    original = match.face_search

    def fake_face_search(db_path, officer_id, limit=50):
        return [{
            "photo_id": 9999,
            "filepath": "PAC12347/DSC_0001.jpg",
            "filename": "DSC_0001.jpg",
            "thumbnail_path": "thumb_PAC12347_DSC_0001.jpg.jpg",
            "officer_id": "PAC12347",
            "score": 0.78,
        }]

    match.face_search = fake_face_search
    try:
        r = match.match_person_to_photos(query_id="FACE001", db=DB)
        assert len(r.photos) == 1
        assert r.photos[0].match_type == "face_suggested"
        # Score capped at 0.5 per the requirement
        assert r.photos[0].confidence <= 0.5
    finally:
        match.face_search = original


def test_pagination():
    """Pagination returns correct subsets."""
    r1 = match.match_person_to_photos(query_id="PAC12345", db=DB, limit=2, offset=0)
    r2 = match.match_person_to_photos(query_id="PAC12345", db=DB, limit=2, offset=2)
    assert len(r1.photos) == 2
    assert len(r2.photos) == 2
    assert r1.total == 5
    assert r2.total == 5
    # No overlap
    ids1 = {p.photo_id for p in r1.photos}
    ids2 = {p.photo_id for p in r2.photos}
    assert ids1.isdisjoint(ids2)


def test_audit_log_written():
    """Every search writes to the audit log."""
    conn = match._connect(DB)
    try:
        before = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    finally:
        conn.close()

    match.match_person_to_photos(query_id="PAC12345", db=DB)

    conn = match._connect(DB)
    try:
        after = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    finally:
        conn.close()

    assert after > before


def test_empty_input_via_api():
    """GET /api/match with no params returns 422."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        print("[SKIP] httpx not installed; skipping API test")
        return

    import app as A
    A.DB_PATH = DB
    A.ORGANIZED_DIR, A.RAW_DIR, A.THUMB_DIR = ORG, RAW, THUMBS
    os.environ.pop("PAC_PASSWORD", None)

    with TestClient(A.app) as c:
        assert c.get("/api/match").status_code == 401
        st = c.get("/api/auth/status").json()
        if st.get("needs_setup"):
            c.post(
                "/api/auth/setup",
                json={"username": "admin", "password": "TestPassword!23", "confirm_password": "TestPassword!23"},
            )
        r = c.get("/api/match")
        assert r.status_code == 422
        assert "id" in r.json()["detail"].lower() or "name" in r.json()["detail"].lower()

        r = c.get("/api/match", params={"id": "PAC12345"})
        assert r.status_code == 200
        data = r.json()
        assert data["person"]["id"] == "PAC12345"
        assert data["total"] == 5

        r = c.get("/api/match", params={"name": "sok dara "})
        assert r.status_code == 200
        assert r.json()["person"]["id"] == "PAC12345"


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def _run_all():
    tests = [
        test_tier1_id_exact,
        test_tier2_name_exact_normalized,
        test_tier3_name_fuzzy,
        test_tier3_khmer_name,
        test_ambiguous_name,
        test_conflict_id_name_mismatch,
        test_not_found,
        test_face_fallback_stub,
        test_pagination,
        test_audit_log_written,
        test_empty_input_via_api,
    ]
    passed, failed = 0, 0
    for t in tests:
        try:
            t()
            print(f"[OK] {t.__name__}")
            passed += 1
        except Exception as exc:
            print(f"[FAIL] {t.__name__}: {exc}")
            failed += 1
    print(f"\n{'=== ALL MATCH TESTS PASSED ===' if not failed else f'=== {failed} FAILED, {passed} passed ==='}")
    return failed


if __name__ == "__main__":
    try:
        _run_all()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
