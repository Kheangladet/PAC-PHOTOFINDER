"""Comprehensive tests for PAC-PhotoFinder Class workflow, bulk import, search, scoped read, people, exports, and 10k performance."""

from __future__ import annotations

import csv
import io
import os
import shutil
import sqlite3
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import app as A
import class_service
import database


def _make_img(path: Path, color=(40, 90, 150), fmt="JPEG") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (600, 800), color=color)
    im.save(path, format=fmt)
    return path


def _wait_import_done(client: TestClient, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        p = client.get("/api/import-class/progress").json()
        if not p["active"]:
            return p
        time.sleep(0.05)
    raise AssertionError("Bulk import did not finish in time")


def _auth_as_test_admin(c: TestClient) -> TestClient:
    st = c.get("/api/auth/status").json()
    if st.get("needs_setup"):
        r = c.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "TestPassword!23", "confirm_password": "TestPassword!23"},
        )
        assert r.status_code == 200, r.text
        c.headers.update({"X-CSRF-Token": r.json()["csrf_token"]})
    elif not st.get("authenticated"):
        raise AssertionError("DB already has users in test fixture")
    return c


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "DB_PATH", tmp_path / "test_pac.db")
    monkeypatch.setattr(A, "ORGANIZED_DIR", tmp_path / "photos" / "organized")
    monkeypatch.setattr(A, "RAW_DIR", tmp_path / "photos" / "raw_incoming")
    monkeypatch.setattr(A, "THUMB_DIR", tmp_path / "thumbnails")
    monkeypatch.setattr(A, "DEBUG_DIR", tmp_path / "debug_reads")
    monkeypatch.setattr(A, "STAGING_DIR", tmp_path / "photos" / ".import_staging")
    monkeypatch.delenv("PAC_PASSWORD", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with TestClient(A.app) as c:
        _auth_as_test_admin(c)
        yield c, tmp_path


def test_class_name_normalization_and_migration_on_real_db_copy(tmp_path):
    assert class_service.normalize_class_name("  ថ្នាក់\u200bទី១២  ") == class_service.normalize_class_name("ថ្នាក់ទី១២")
    assert class_service.normalize_class_name("Class   12") == "class 12"

    real_db = Path(__file__).resolve().parent / "pac_photos.db"
    assert real_db.exists()
    db_copy = tmp_path / "copy_pac_photos.db"
    shutil.copy2(real_db, db_copy)

    conn_before = sqlite3.connect(db_copy)
    before_count = conn_before.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
    conn_before.close()

    database.init_db(db_copy)
    conn_after = sqlite3.connect(db_copy)
    conn_after.row_factory = sqlite3.Row
    after_count = conn_after.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
    assigned_count = conn_after.execute("SELECT COUNT(*) FROM photos WHERE class_id IS NOT NULL").fetchone()[0]
    unassigned = conn_after.execute("SELECT id, name FROM classes WHERE name_normalized = 'unassigned'").fetchone()
    conn_after.close()

    assert after_count == before_count
    assert assigned_count == before_count
    assert unassigned is not None and unassigned["name"] == "Unassigned"


def test_bulk_folder_import_nested_duplicates_and_inplace(isolated_env):
    client, tmp_path = isolated_env
    batch = tmp_path / "batch_dir"
    _make_img(batch / "root_photo.jpg", color=(10, 20, 30))
    _make_img(batch / "ថ្នាក់ទី១២" / "officer1.jpg", color=(40, 50, 60))
    _make_img(batch / "ថ្នាក់ទី១២" / "nested_group" / "officer2.tif", color=(70, 80, 90), fmt="TIFF")
    _make_img(batch / "Class A" / "officer3.png", color=(100, 110, 120), fmt="PNG")

    prev = client.post(
        "/api/import-class/folder/preview",
        json={"folder_path": str(batch), "in_place": False},
    ).json()
    assert prev["status"] == "ok"
    assert prev["class_count"] == 3
    assert prev["ready_count"] == 4
    assert prev["duplicate_count"] == 0

    start = client.post("/api/import-class/start", json={"job_id": prev["job_id"]}).json()
    assert start["status"] == "ok"
    prog = _wait_import_done(client)
    assert prog["imported"] == 4
    assert prog["duplicates_skipped"] == 0
    assert prog["errors"] == []

    # Re-preview exact same folder -> all 4 detected as SHA-256 duplicates with existing class names
    prev2 = client.post(
        "/api/import-class/folder/preview",
        json={"folder_path": str(batch), "in_place": False},
    ).json()
    assert prev2["ready_count"] == 0
    assert prev2["duplicate_count"] == 4
    existing_classes = {d["existing_class"] for d in prev2["duplicates"]}
    assert {"Unassigned", "ថ្នាក់ទី១២", "Class A"} <= existing_classes

    # In-place import on a new folder keeps original path reference intact
    inplace_dir = tmp_path / "external_orig"
    ext_file = _make_img(inplace_dir / "Class InPlace" / "in1.webp", color=(150, 160, 170), fmt="WEBP")
    prev3 = client.post(
        "/api/import-class/folder/preview",
        json={"folder_path": str(inplace_dir), "in_place": True},
    ).json()
    assert prev3["ready_count"] == 1
    client.post("/api/import-class/start", json={"job_id": prev3["job_id"]})
    prog3 = _wait_import_done(client)
    assert prog3["imported"] == 1

    photos = client.get("/api/photos").json()["photos"]
    in_place_photo = [p for p in photos if p["filename"] == "in1.webp"][0]
    assert in_place_photo["in_place"] is True
    assert client.get(in_place_photo["full_url"]).status_code == 200
    assert ext_file.exists()


def test_zip_and_browser_upload_imports_and_crash_resume(isolated_env):
    client, tmp_path = isolated_env

    # 1. ZIP upload import
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        for rel, col in [("root_wrap/Class Z1/a.jpg", (11, 22, 33)), ("root_wrap/Class Z2/sub/b.jpg", (44, 55, 66))]:
            img_bytes = io.BytesIO()
            Image.new("RGB", (200, 250), col).save(img_bytes, format="JPEG")
            zf.writestr(rel, img_bytes.getvalue())
    prev = client.post(
        "/api/import-class/zip/preview",
        files={"file": ("batch.zip", zbuf.getvalue(), "application/zip")},
    ).json()
    assert prev["class_count"] == 2
    assert prev["ready_count"] == 2
    client.post("/api/import-class/start", json={"job_id": prev["job_id"]})
    prog = _wait_import_done(client)
    assert prog["imported"] == 2

    # 2. Browser folder upload (rel_paths simulates webkitRelativePath)
    img_b = io.BytesIO()
    Image.new("RGB", (200, 250), (99, 88, 77)).save(img_b, format="JPEG")
    prev_up = client.post(
        "/api/import-class/upload/preview",
        files=[("files", ("u1.jpg", img_b.getvalue(), "image/jpeg"))],
        data={"rel_paths": ["PickedRoot/Class Browser/u1.jpg"]},
    ).json()
    assert prev_up["ready_count"] == 1
    assert prev_up["classes"][0]["name"] == "Class Browser"
    client.post("/api/import-class/start", json={"job_id": prev_up["job_id"]})
    assert _wait_import_done(client)["imported"] == 1

    # 3. Crash resume simulation
    src = _make_img(tmp_path / "resume_dir" / "Class Resumed" / "r1.jpg", color=(12, 34, 56))
    prev_r = client.post(
        "/api/import-class/folder/preview",
        json={"folder_path": str(tmp_path / "resume_dir")},
    ).json()
    conn = sqlite3.connect(A.DB_PATH)
    conn.execute("UPDATE import_jobs SET status = 'interrupted' WHERE id = ?", (prev_r["job_id"],))
    conn.commit()
    conn.close()
    res_check = client.get("/api/import-class/progress").json()
    assert any(j["id"] == prev_r["job_id"] for j in res_check["resumable_jobs"])
    client.post(f"/api/import-class/resume/{prev_r['job_id']}")
    assert _wait_import_done(client)["imported"] == 1


def test_class_crud_safe_delete_merge_and_move_photos(isolated_env):
    client, tmp_path = isolated_env
    batch = tmp_path / "cls_ops"
    _make_img(batch / "Class One" / "p1.jpg", color=(1, 2, 3))
    _make_img(batch / "Class Two" / "p2.jpg", color=(4, 5, 6))
    prev = client.post("/api/import-class/folder/preview", json={"folder_path": str(batch)}).json()
    client.post("/api/import-class/start", json={"job_id": prev["job_id"]})
    _wait_import_done(client)

    classes = {c["name"]: c for c in client.get("/api/classes").json()["classes"]}
    assert "Class One" in classes and "Class Two" in classes

    # Rename Class One -> Class Renamed (normalized conflict rejected)
    assert client.put(f"/api/classes/{classes['Class One']['id']}", json={"name": "class two"}).status_code == 400
    ren = client.put(f"/api/classes/{classes['Class One']['id']}", json={"name": "Class Renamed"})
    assert ren.status_code == 200

    # Delete Class Renamed -> moves p1 to Unassigned, never deletes photo!
    del_res = client.delete(f"/api/classes/{classes['Class One']['id']}").json()
    assert del_res["moved_to_unassigned"] == 1
    assert client.get("/api/photos").json()["total"] == 2

    # Move photo from Unassigned to Class Two and verify audit_log
    c2_id = classes["Class Two"]["id"]
    un_id = classes["Unassigned"]["id"]
    mv = client.post("/api/photos/move-class", json={"target_class_id": c2_id, "from_class_id": un_id}).json()
    assert mv["moved_count"] == 1
    assert client.get(f"/api/photos?class_id={c2_id}").json()["total"] == 2

    conn = sqlite3.connect(A.DB_PATH)
    audit = conn.execute("SELECT action, result_count FROM audit_log WHERE action = 'move_photos_class'").fetchone()
    conn.close()
    assert audit is not None and audit[1] == 1

    # Merge Class Two into a new target Class Three
    c3 = client.post("/api/classes", json={"name": "Class Three"}).json()["class"]
    mg = client.post("/api/classes/merge", json={"source_class_ids": [c2_id], "target_class_id": c3["id"]}).json()
    assert mg["moved_photos"] == 2
    assert client.get(f"/api/photos?class_id={c3['id']}").json()["total"] == 2


def test_search_with_class_filter_khmer_digits_and_conflict_flag(isolated_env):
    client, tmp_path = isolated_env
    batch = tmp_path / "srch_dir"
    _make_img(batch / "Class Alpha" / "a1.jpg", color=(21, 22, 23))
    _make_img(batch / "Class Beta" / "b1.jpg", color=(24, 25, 26))
    prev = client.post("/api/import-class/folder/preview", json={"folder_path": str(batch)}).json()
    client.post("/api/import-class/start", json={"job_id": prev["job_id"]})
    _wait_import_done(client)

    classes = {c["name"]: c["id"] for c in client.get("/api/classes").json()["classes"]}
    conn = sqlite3.connect(A.DB_PATH)
    conn.execute(
        "UPDATE photos SET person_id='123456', person_name_khmer='សុខ ដារ៉ា', person_name_latin='Sok Dara', "
        "name_search_norm=?, read_status='read' WHERE class_id=?",
        (database.normalize_search_text("សុខ ដារ៉ា Sok Dara"), classes["Class Alpha"]),
    )
    conn.execute(
        "UPDATE photos SET person_id='123456', person_name_khmer='ចាន់ វិបុល', "
        "name_search_norm=?, read_status='read' WHERE class_id=?",
        (database.normalize_search_text("ចាន់ វិបុល"), classes["Class Beta"]),
    )
    conn.commit()
    conn.close()

    # Khmer digits match exact ID across both classes and raise cross-class conflict warning!
    res_all = client.get("/api/search", params={"q": "១២៣៤៥៦"}).json()
    assert len(res_all["results"]) == 2
    assert all("Possible duplicate person or wrong read" in g["duplicate_class_warning"] for g in res_all["results"])

    # Class filter restricts to only Class Alpha
    res_alpha = client.get("/api/search", params={"q": "សុខ ដារ៉ា", "class_id": classes["Class Alpha"]}).json()
    assert len(res_alpha["results"]) == 1
    assert res_alpha["results"][0]["class_name"] == "Class Alpha"

    # Search class by name
    res_cls = client.get("/api/search", params={"q": "Beta"}).json()
    assert any(c["name"] == "Class Beta" for c in res_cls["matching_classes"])


def test_scoped_read_missing_key_leaves_unread_and_class_scope_works(isolated_env, monkeypatch):
    client, tmp_path = isolated_env
    batch = tmp_path / "read_dir"
    _make_img(batch / "Class R1" / "r1.jpg", color=(31, 32, 33))
    _make_img(batch / "Class R2" / "r2.jpg", color=(34, 35, 36))
    prev = client.post("/api/import-class/folder/preview", json={"folder_path": str(batch)}).json()
    client.post("/api/import-class/start", json={"job_id": prev["job_id"]})
    _wait_import_done(client)

    classes = {c["name"]: c["id"] for c in client.get("/api/classes").json()["classes"]}

    # 1. Missing Claude key -> immediate error, photos remain 'unread' (NEVER 'needs_review')
    est = client.get(f"/api/read-estimate?scope=class&class_id={classes['Class R1']}&mode=claude").json()
    assert est["key_missing"] is True
    resp = client.post(
        "/api/read-metadata",
        json={"scope": "class", "class_id": classes["Class R1"], "mode": "claude"},
    )
    assert resp.status_code == 400
    assert "Claude API key missing" in resp.json()["detail"]
    for p in client.get("/api/photos").json()["photos"]:
        assert p["read_status"] == "unread"

    # 2. Scoped read on Class R1 only using mocked reader
    def fake_reader(path, client=None, debug_dir=None):
        return SimpleNamespace(
            status="Read",
            fail_reason="",
            id_raw="00123456",
            id_arabic="00123456",
            name_khmer="លី សុជាតិ",
            name_latin="Ly Socheat",
            rank="",
            plate_source="mock",
            tokens_in=10,
            tokens_out=5,
        )

    monkeypatch.setattr(A, "_resolve_reader_engine", lambda mode_override=None: ("offline_ocr", fake_reader, None))
    start = client.post(
        "/api/read-metadata",
        json={"scope": "class", "class_id": classes["Class R1"]},
    ).json()
    assert start["status"] == "started"
    assert start["total"] == 1

    deadline = time.time() + 5
    while time.time() < deadline:
        prog = client.get("/api/read-progress").json()
        if not prog["running"]:
            break
        time.sleep(0.05)

    r1_photos = client.get(f"/api/photos?class_id={classes['Class R1']}").json()["photos"]
    r2_photos = client.get(f"/api/photos?class_id={classes['Class R2']}").json()["photos"]
    assert r1_photos[0]["read_status"] == "read"
    assert r2_photos[0]["read_status"] == "unread"


def test_people_summary_zip_csv_export_and_backup_restore(isolated_env, tmp_path):
    client, _ = isolated_env
    batch = tmp_path / "exp_dir"
    _make_img(batch / "ថ្នាក់ទី៥" / "p1.jpg", color=(61, 62, 63))
    _make_img(batch / "ថ្នាក់ទី៥" / "p2.jpg", color=(64, 65, 66))
    _make_img(batch / "ថ្នាក់ទី៥" / "p3.jpg", color=(67, 68, 69))
    _make_img(batch / "ថ្នាក់ទី៥" / "p4.jpg", color=(70, 71, 72))
    prev = client.post("/api/import-class/folder/preview", json={"folder_path": str(batch)}).json()
    client.post("/api/import-class/start", json={"job_id": prev["job_id"]})
    _wait_import_done(client)

    cid = [c["id"] for c in client.get("/api/classes").json()["classes"] if c["name"] == "ថ្នាក់ទី៥"][0]
    photos = client.get(f"/api/photos?class_id={cid}").json()["photos"]
    conn = sqlite3.connect(A.DB_PATH)
    # p1 & p2 share ID '00112233' but different names; p3 has invalid ID format; p4 missing ID
    conn.execute("UPDATE photos SET person_id='00112233', person_name_khmer='នាក់ ទី១', read_status='read' WHERE id=?", (photos[0]["photo_id"],))
    conn.execute("UPDATE photos SET person_id='00112233', person_name_khmer='នាក់ ទី២', read_status='read' WHERE id=?", (photos[1]["photo_id"],))
    conn.execute("UPDATE photos SET person_id='BAD', person_name_khmer='តេស្ត', read_status='needs_review' WHERE id=?", (photos[2]["photo_id"],))
    conn.commit()
    conn.close()

    ppl = client.get(f"/api/classes/{cid}/people").json()
    assert len(ppl["missing_id_photos"]) == 1
    by_id = {x["person_id"]: x for x in ppl["people"]}
    assert any("multiple different names" in msg for msg in by_id["00112233"]["problems"])
    assert any("pattern" in msg for msg in by_id["BAD"]["problems"])

    # ZIP export (by id_name layout)
    zresp = client.get(f"/api/classes/{cid}/export-zip?layout=id_name")
    assert zresp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zresp.content), "r") as zf:
        names = zf.namelist()
        assert len(names) == 4
        assert any("00112233_" in n for n in names)

    # CSV export (UTF-8 BOM)
    cresp = client.get(f"/api/export-csv?class_id={cid}")
    assert cresp.status_code == 200
    text = cresp.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == ["filename", "class", "ID", "name", "status"]
    assert len(rows) == 5

    # Backup & Restore preserves classes
    bak = client.get("/api/backup").content
    conn = sqlite3.connect(A.DB_PATH)
    conn.execute("DELETE FROM photos")
    conn.execute("DELETE FROM classes WHERE name != 'Unassigned'")
    conn.commit()
    conn.close()

    rst = client.post("/api/restore", files={"file": ("backup.zip", bak, "application/zip")})
    assert rst.status_code == 200
    cls_after = {c["name"]: c["total_count"] for c in client.get("/api/classes").json()["classes"]}
    assert cls_after.get("ថ្នាក់ទី៥") == 4


def test_10k_rows_listing_and_search_latency(isolated_env):
    client, _ = isolated_env
    c1 = client.post("/api/classes", json={"name": "Perf Class 1"}).json()["class"]["id"]
    c2 = client.post("/api/classes", json={"name": "Perf Class 2"}).json()["class"]["id"]

    conn = sqlite3.connect(A.DB_PATH)
    rows = []
    for i in range(10000):
        cid = c1 if i % 2 == 0 else c2
        pid = f"{100000 + i}"
        nm = f"Officer {i}"
        rows.append((
            "unassigned", f"f_{i}.jpg", f"unassigned/f_{i}.jpg", f"t_{i}.jpg",
            pid, nm, "", nm, "read", cid, database.normalize_search_text(nm)
        ))
    conn.executemany(
        """
        INSERT INTO photos (
            officer_id, filename, filepath, thumbnail_path,
            person_id, person_name, person_name_khmer, person_name_latin,
            read_status, class_id, name_search_norm
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    conn.close()

    t0 = time.perf_counter()
    page = client.get(f"/api/photos?class_id={c1}&limit=60&offset=2500").json()
    list_dt = time.perf_counter() - t0
    assert page["total"] == 5000
    assert len(page["photos"]) == 60
    assert list_dt < 1.0

    t1 = time.perf_counter()
    srch = client.get(f"/api/search?q=105432&class_id={c1}").json()
    srch_dt = time.perf_counter() - t1
    assert len(srch["results"]) == 1
    assert srch_dt < 1.0
