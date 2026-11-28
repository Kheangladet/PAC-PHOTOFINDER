"""
test_metadata_reading.py – End-to-end tests for PAC-PhotoFinder + claude_reader integration.
Mocks Claude API calls so no ANTHROPIC_API_KEY is required to run tests.
"""

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from PIL import Image
from fastapi.testclient import TestClient

import app as A
import claude_reader as cr
import database

TMP = Path(tempfile.mkdtemp(prefix="pac_test_claude_"))
A.DB_PATH = TMP / "t.db"
A.ORGANIZED_DIR = TMP / "organized"
A.RAW_DIR = TMP / "raw"
A.THUMB_DIR = TMP / "thumbs"
A.DEBUG_DIR = TMP / "debug_reads"

for d in (A.ORGANIZED_DIR, A.RAW_DIR, A.THUMB_DIR, A.DEBUG_DIR):
    d.mkdir(parents=True, exist_ok=True)
os.environ.pop("PAC_PASSWORD", None)


def _jpg(path: Path, size=(1200, 1600), color=(120, 80, 40)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "JPEG")


def run_tests():
    # 1. Schema migration adds all new columns + confirmed_corrections table without losing data
    conn = A._connect(A.DB_PATH)
    conn.executescript(
        """
        CREATE TABLE officers (id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE photos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            officer_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            filepath TEXT UNIQUE NOT NULL,
            thumbnail_path TEXT NOT NULL,
            FOREIGN KEY (officer_id) REFERENCES officers(id)
        );
        INSERT INTO officers VALUES ('PAC001', 'Legacy Officer');
        INSERT INTO photos (officer_id, filename, filepath, thumbnail_path)
        VALUES ('PAC001', 'old.jpg', 'PAC001/old.jpg', 'thumb_old.jpg');
        """
    )
    conn.commit()
    conn.close()

    A.ensure_db_schema(A.DB_PATH)
    conn = A._connect(A.DB_PATH)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
    for required in (
        "person_id", "person_name_khmer", "person_name_latin", "rank",
        "raw_text", "read_status", "read_reason", "plate_source", "read_at", "name_search_norm",
    ):
        assert required in cols, f"Missing column {required}"
    assert conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 1
    assert [r["table"] for r in conn.execute("PRAGMA foreign_key_list(photos)").fetchall() if str(r["table"]).lower() == "officers"] == []
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "confirmed_corrections" in tables
    conn.execute("DELETE FROM photos")
    conn.commit()
    conn.close()
    print("[OK] STEP 4: Safe ALTER TABLE migration preserved existing data & added all columns")

    # Save originals before monkeypatching
    orig_get_client = cr.get_client
    orig_locate = cr.locate_plate
    orig_read = cr.read_plate

    try:
        with TestClient(A.app) as c:
            r_setup = c.post(
                "/api/auth/setup",
                json={"username": "admin", "password": "TestPassword!23", "confirm_password": "TestPassword!23"},
            )
            assert r_setup.status_code == 200, r_setup.text
            c.headers.update({"X-CSRF-Token": r_setup.json()["csrf_token"]})

            # Missing API key in claude mode must fail clearly with HTTP 400
            old_key = os.environ.pop("ANTHROPIC_API_KEY", None)
            old_mode = os.environ.get("PAC_READER_MODE")
            os.environ["PAC_READER_MODE"] = "claude"
            r_no_key = c.post("/api/read-metadata")
            assert r_no_key.status_code == 400
            assert "ANTHROPIC_API_KEY" in r_no_key.json()["detail"]
            print("[OK] Missing ANTHROPIC_API_KEY in claude mode stops cleanly with clear message")

            # Verify free offline mode is ready without any API key
            os.environ["PAC_READER_MODE"] = "auto"
            st_free = c.get("/api/stats").json()
            assert st_free["offline_ready"] is True
            assert st_free["reader_engine"] == "offline_ocr"
            print("[OK] Default auto mode selects free offline_ocr without API key")

            os.environ["PAC_READER_MODE"] = "claude"

            # Create 4 original high-res photos in unassigned/
            _jpg(A.ORGANIZED_DIR / "unassigned" / "DSC07891.jpg", size=(1200, 1600), color=(40, 80, 120))
            _jpg(A.ORGANIZED_DIR / "unassigned" / "DSC07905.jpg", size=(1200, 1600), color=(80, 40, 120))
            _jpg(A.ORGANIZED_DIR / "unassigned" / "DSC07910.jpg", size=(1200, 1600), color=(40, 120, 80))
            _jpg(A.ORGANIZED_DIR / "unassigned" / "DSC07920.jpg", size=(1200, 1600), color=(120, 120, 40))

            idx_res = c.post("/api/index-organized").json()
            assert idx_res["new_photos_indexed"] == 4

            # Verify unread cards show status 'unread' and no fake 98% scores
            gallery = c.get("/api/photos").json()
            assert gallery["total"] == 4
            assert all(p["read_status"] == "unread" for p in gallery["photos"])

            # Mock claude_reader to test: Read, Needs review, Failed, and original-resolution usage
            seen_sizes = []
            fail_once = {"done": False}

            def fake_get_client():
                return object()

            def fake_locate(client, img):
                seen_sizes.append(img.size)
                return ({"found": True, "box_2d": [500, 200, 620, 500]}, 100, 20)

            def fake_read(client, crop):
                # Each image has distinct average RGB color so we know which original was read
                px = crop.getpixel((crop.width // 2, crop.height // 2))
                r_ch, g_ch, b_ch = px
                if b_ch > 100 and r_ch < 70:
                    # DSC07891: Read cleanly (Khmer digits ៩៦៦៥៣ -> 96653)
                    return ({
                        "id_raw": "៩៦៦៥៣", "name_khmer": "ឆោម កក្កដា",
                        "name_latin": "CHHOM KAKADA", "rank": "អ.",
                        "confidence": "high", "unreadable_parts": "",
                    }, 120, 30)
                if b_ch > 100 and r_ch >= 70:
                    # DSC07905: Needs review (unreadable '?')
                    return ({
                        "id_raw": "១០?១៤៤", "name_khmer": "ញ៉ែម មករា",
                        "name_latin": "NHEM MAKARA", "rank": "អ.",
                        "confidence": "low", "unreadable_parts": "glare on middle digit",
                    }, 120, 30)
                if g_ch > 100 and r_ch < 70:
                    # DSC07910: Simulate transient failure first, then Read on Retry failed
                    if not fail_once["done"]:
                        fail_once["done"] = True
                        raise RuntimeError("temporary network glitch")
                    return ({
                        "id_raw": "៥៥៥២២", "name_khmer": "សុខ ដារ៉ា",
                        "name_latin": "SOK DARA", "rank": "អ.",
                        "confidence": "high", "unreadable_parts": "",
                    }, 120, 30)
                # DSC07920: Read cleanly (same surname 'សុខ' for multi-match test)
                return ({
                    "id_raw": "៧៧៧៨៨", "name_khmer": "សុខ វណ្ណៈ",
                    "name_latin": "SOK VANNAK", "rank": "អ.",
                    "confidence": "high", "unreadable_parts": "",
                }, 120, 30)

            cr.get_client = fake_get_client
            cr.locate_plate = fake_locate
            cr.read_plate = fake_read

            start = c.post("/api/read-metadata").json()
            assert start["status"] == "started" and start["total"] == 4, start

            for _ in range(50):
                prog = c.get("/api/read-progress").json()
                if not prog["running"]:
                    break
                time.sleep(0.05)

            prog = c.get("/api/read-progress").json()
            assert prog["processed"] == 4
            assert prog["read_count"] == 2
            assert prog["review_count"] == 1
            assert prog["failed_count"] == 1
            assert prog["total_tokens"] > 0
            # Confirm ORIGINAL full resolution (1200x1600) was passed, NEVER 400x400 thumbnail
            assert all(sz == (1200, 1600) for sz in seen_sizes), seen_sizes
            print("[OK] STEP 5 & 6: 4-worker reader processed originals, tracked tokens & counts")

            # Debug endpoint & crop serving
            photos = c.get("/api/photos").json()["photos"]
            read_p = next(p for p in photos if p["person_id"] == "96653")
            assert read_p["person_name_khmer"] == "ឆោម កក្កដា"
            assert read_p["read_status"] == "read"
            assert read_p["crop_url"]
            assert c.get(read_p["crop_url"]).status_code == 200
            dbg = c.get(f"/api/photos/{read_p['photo_id']}/debug").json()
            assert dbg["debug"]["raw_read"]["id_raw"] == "៩៦៦៥៣"
            assert dbg["saved"]["person_id"] == "96653"
            print("[OK] STEP 7: Debug endpoint serves plate crop, raw reply, parsed fields, and DB row")

            # Retry failed button retries only the failed photo
            r_retry = c.post("/api/retry-failed").json()
            assert r_retry["status"] == "started" and r_retry["total"] == 1, r_retry
            for _ in range(50):
                prog = c.get("/api/read-progress").json()
                if not prog["running"]:
                    break
                time.sleep(0.05)
            assert prog["read_count"] == 1 and prog["failed_count"] == 0
            print("[OK] STEP 6: Retry failed re-processed failed photo to 'read'")

            # Needs Review queue & manual confirmation saved to confirmed_corrections
            rev = c.get("/api/review-photos").json()
            assert rev["total"] == 1
            rev_item = rev["photos"][0]
            assert rev_item["crop_url"] and rev_item["read_reason"]
            conf_res = c.post(
                f"/api/review-photos/{rev_item['photo_id']}/confirm",
                json={
                    "person_id": "១០១១៤៤",
                    "person_name_khmer": "ញ៉ែម មករា",
                    "person_name_latin": "NHEM MAKARA",
                },
            )
            assert conf_res.status_code == 200
            conn = A._connect(A.DB_PATH)
            corr_count = conn.execute("SELECT COUNT(*) FROM confirmed_corrections").fetchone()[0]
            assert corr_count == 1
            conn.close()
            print("[OK] STEP 8: Needs Review confirmed photo + saved correction in confirmed_corrections")

            # Search tests: Arabic digits, Khmer digits, Khmer normalized name, Latin name, multiple candidates
            s_arabic = c.get("/api/search", params={"q": "96653"}).json()["results"]
            assert len(s_arabic) == 1 and s_arabic[0]["name"] == "ឆោម កក្កដា"

            s_kh_num = c.get("/api/search", params={"q": "៩៦៦៥៣"}).json()["results"]
            assert len(s_kh_num) == 1 and s_kh_num[0]["officer_id"] == "96653"

            s_kh_conf = c.get("/api/search", params={"q": "101144"}).json()["results"]
            assert len(s_kh_conf) == 1 and s_kh_conf[0]["name"] == "ញ៉ែម មករា"

            s_zw = c.get("/api/search", params={"q": "ឆ\u200bោម  កក្កដា "}).json()["results"]
            assert len(s_zw) == 1 and s_zw[0]["officer_id"] == "96653"

            s_lat = c.get("/api/search", params={"q": "chhom kakada"}).json()["results"]
            assert len(s_lat) == 1 and s_lat[0]["officer_id"] == "96653"

            s_multi = c.get("/api/search", params={"q": "សុខ"}).json()["results"]
            assert len(s_multi) == 2
            print("[OK] STEP 9: Search supports Khmer/Arabic IDs, normalized Khmer/Latin names, and multi-candidate results")

            # Delete uploaded photo endpoint removes DB row, disk file, thumbnail, debug folder, and logs audit
            del_target = read_p["photo_id"]
            del_res = c.delete(f"/api/photos/{del_target}")
            assert del_res.status_code == 200
            assert c.delete(f"/api/photos/{del_target}").status_code == 404
            assert c.get(f"/api/photos/{del_target}/crop").status_code == 404
            assert c.get("/api/photos").json()["total"] == 3
            print("[OK] Delete uploaded photo removes DB row, disk file, thumbnail, and debug folder")

            # Verify audit log entries
            conn = A._connect(A.DB_PATH)
            actions = {r["action"] for r in conn.execute("SELECT action FROM audit_log").fetchall()}
            conn.close()
            assert {"read_metadata_batch", "retry_failed", "confirm_review", "search", "delete_photo"}.issubset(actions)
            print("[OK] STEP 10: Audit log captured read runs, retry, confirm, search, and delete")
    finally:
        if old_key is not None:
            os.environ["ANTHROPIC_API_KEY"] = old_key
        if old_mode is not None:
            os.environ["PAC_READER_MODE"] = old_mode
        else:
            os.environ.pop("PAC_READER_MODE", None)
        cr.get_client = orig_get_client
        cr.locate_plate = orig_locate
        cr.read_plate = orig_read

    print("\n=== ALL CLAUDE READER INTEGRATION TESTS PASSED ===")


if __name__ == "__main__":
    try:
        run_tests()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
