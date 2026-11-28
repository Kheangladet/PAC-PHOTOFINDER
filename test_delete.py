"""Tests for safe soft-delete, Trash, Restore, class trash, admin-only Delete All, backup guard, path traversal, auto-purge, and DB copy migration."""

from __future__ import annotations

import datetime
import shutil
import sqlite3
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import app as A
import database
import delete_service


def _img(path: Path, color=(50, 90, 140)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (300, 400), color=color).save(path, format="JPEG")
    return path


def _wait_delete_done(client: TestClient, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        p = client.get("/api/delete/progress").json()
        if not p["active"]:
            return p
        time.sleep(0.05)
    raise AssertionError("Delete job did not finish in time")


def _wait_import_done(client: TestClient, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        p = client.get("/api/import-class/progress").json()
        if not p["active"]:
            return p
        time.sleep(0.05)
    raise AssertionError("Import job did not finish in time")


def _auth_admin(c: TestClient) -> TestClient:
    st = c.get("/api/auth/status").json()
    if st.get("needs_setup"):
        r = c.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "TestPassword!23", "confirm_password": "TestPassword!23"},
        )
        assert r.status_code == 200, r.text
        c.headers.update({"X-CSRF-Token": r.json()["csrf_token"]})
    return c


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(A, "ORGANIZED_DIR", tmp_path / "photos" / "organized")
    monkeypatch.setattr(A, "RAW_DIR", tmp_path / "photos" / "raw_incoming")
    monkeypatch.setattr(A, "THUMB_DIR", tmp_path / "thumbnails")
    monkeypatch.setattr(A, "DEBUG_DIR", tmp_path / "debug_reads")
    monkeypatch.setattr(A, "STAGING_DIR", tmp_path / "photos" / ".import_staging")
    monkeypatch.delenv("PAC_PASSWORD", raising=False)
    monkeypatch.delenv("PAC_STAFF_PASSWORD", raising=False)
    with TestClient(A.app) as c:
        _auth_admin(c)
        yield c, tmp_path


def _seed_sample_data(client: TestClient, tmp_path: Path) -> dict[str, int]:
    batch = tmp_path / "seed_batch"
    _img(batch / "Class A" / "p1.jpg", (10, 20, 30))
    _img(batch / "Class A" / "p2.jpg", (40, 50, 60))
    _img(batch / "ថ្នាក់ទី១" / "p3.jpg", (70, 80, 90))
    prev = client.post("/api/import-class/folder/preview", json={"folder_path": str(batch)}).json()
    client.post("/api/import-class/start", json={"job_id": prev["job_id"]})
    _wait_import_done(client)

    classes = {c["name"]: c["id"] for c in client.get("/api/classes").json()["classes"]}
    photos = client.get("/api/photos").json()["photos"]
    # Confirm p1 so confirmed_corrections + read name exist
    r = client.post(
        f"/api/review-photos/{photos[0]['photo_id']}/confirm",
        json={"person_id": "112233", "person_name_khmer": "សុខ ដារ៉ា", "person_name_latin": "Sok Dara"},
    )
    assert r.status_code == 200
    # Create a crop debug file on p1
    dbg = A.DEBUG_DIR / str(photos[0]["photo_id"])
    dbg.mkdir(parents=True, exist_ok=True)
    (dbg / f"{photos[0]['filename']}.crop.jpg").write_bytes(b"fake-crop")
    return classes


def test_soft_delete_restore_and_counts_on_real_db_copy(tmp_path, monkeypatch):
    real_db = Path(__file__).resolve().parent / "pac_photos.db"
    db_copy = tmp_path / "pac_copy.db"
    shutil.copy2(real_db, db_copy)

    monkeypatch.setattr(A, "DB_PATH", db_copy)
    monkeypatch.setattr(A, "ORGANIZED_DIR", tmp_path / "photos" / "organized")
    monkeypatch.setattr(A, "RAW_DIR", tmp_path / "photos" / "raw_incoming")
    monkeypatch.setattr(A, "THUMB_DIR", tmp_path / "thumbnails")
    monkeypatch.setattr(A, "DEBUG_DIR", tmp_path / "debug_reads")
    monkeypatch.setattr(A, "STAGING_DIR", tmp_path / "photos" / ".import_staging")
    monkeypatch.delenv("PAC_PASSWORD", raising=False)

    with TestClient(A.app) as client:
        _auth_admin(client)
        before_stats = client.get("/api/stats").json()
        total_before = before_stats["photo_count"]
        if total_before == 0:
            _img(tmp_path / "seed_copy" / "Class Copy" / "c1.jpg")
            prev = client.post("/api/import-class/folder/preview", json={"folder_path": str(tmp_path / "seed_copy")}).json()
            client.post("/api/import-class/start", json={"job_id": prev["job_id"]})
            _wait_import_done(client)
            total_before = client.get("/api/stats").json()["photo_count"]
        assert total_before > 0

        first_photo = client.get("/api/photos?limit=5").json()["photos"][0]
        pid = first_photo["photo_id"]

        # Soft delete -> moves to Trash, disappears from gallery/counts/stats, files kept on DB
        d = client.delete(f"/api/photos/{pid}")
        assert d.status_code == 200
        after_del = client.get("/api/stats").json()
        assert after_del["photo_count"] == total_before - 1
        assert after_del["trash_count"] == 1

        trash = client.get("/api/trash").json()
        assert trash["total"] == 1
        assert trash["photos"][0]["photo_id"] == pid
        assert trash["photos"][0]["deleted_by"] == "admin"

        # Restore -> count returns to original
        rst = client.post("/api/trash/restore", json={"photo_ids": [pid]}).json()
        assert rst["restored"] == 1
        after_rst = client.get("/api/stats").json()
        assert after_rst["photo_count"] == total_before
        assert after_rst["trash_count"] == 0


def test_delete_class_to_trash_and_restore_preserves_class_and_tags(env):
    client, tmp_path = env
    classes = _seed_sample_data(client, tmp_path)
    cls_a = classes["Class A"]

    res = client.post(f"/api/classes/{cls_a}/trash", json={"remove_class": True}).json()
    assert res["moved_to_trash"] == 2
    assert res["removed_class_name"] == "Class A"

    stats = client.get("/api/stats").json()
    assert stats["photo_count"] == 1
    assert stats["trash_count"] == 2

    trash = client.get("/api/trash").json()
    assert trash["total"] == 2
    assert all(p["original_class"] == "Class A" for p in trash["photos"])

    # Restore all from Trash -> re-creates "Class A" and preserves confirmed tags!
    rst = client.post("/api/trash/restore", json={"restore_all": True}).json()
    assert rst["restored"] == 2
    stats2 = client.get("/api/stats").json()
    assert stats2["photo_count"] == 3
    assert stats2["confirmed_count"] == 1
    classes_after = {c["name"]: c["total_count"] for c in client.get("/api/classes").json()["classes"]}
    assert classes_after.get("Class A") == 2


def test_admin_only_delete_all_backup_typed_confirm_and_empty_trash(env, monkeypatch):
    client, tmp_path = env
    _seed_sample_data(client, tmp_path)

    # Also add one in_place external photo that MUST remain untouched on Empty Trash
    ext_dir = tmp_path / "external_drive_photos"
    ext_file = _img(ext_dir / "ExtClass" / "keep_me.jpg", (120, 130, 140))
    prev = client.post("/api/import-class/folder/preview", json={"folder_path": str(ext_dir), "in_place": True}).json()
    client.post("/api/import-class/start", json={"job_id": prev["job_id"]})
    _wait_import_done(client)

    summary = client.get("/api/delete/summary?scope=all").json()
    assert summary["photo_count"] == 4
    assert summary["confirmed_tags_count"] >= 1
    assert "4 photos" in summary["summary_text"]

    # Non-admin users (editor / viewer) MUST be rejected (403) on Delete All and Empty Trash
    assert client.post("/api/users", json={"username": "ed1", "password": "EditorPass!23", "role": "editor"}).status_code == 200
    assert client.post("/api/users", json={"username": "vw1", "password": "ViewerPass!23", "role": "viewer"}).status_code == 200

    with TestClient(A.app) as c_ed:
        lr = c_ed.post("/api/auth/login", json={"username": "ed1", "password": "EditorPass!23"})
        c_ed.headers.update({"X-CSRF-Token": lr.json()["csrf_token"]})
        assert c_ed.post("/api/photos/delete-all", json={"confirm": "DELETE"}).status_code == 403
        assert c_ed.post("/api/trash/empty", json={"confirm": "DELETE"}).status_code == 403

    with TestClient(A.app) as c_vw:
        lr = c_vw.post("/api/auth/login", json={"username": "vw1", "password": "ViewerPass!23"})
        c_vw.headers.update({"X-CSRF-Token": lr.json()["csrf_token"]})
        assert c_vw.post("/api/photos/delete-all", json={"confirm": "DELETE"}).status_code == 403
        assert c_vw.post("/api/trash/empty", json={"confirm": "DELETE"}).status_code == 403

    # Wrong typed confirmation MUST be rejected (400)
    assert client.post("/api/photos/delete-all", json={"confirm": ""}).status_code == 400
    assert client.post("/api/photos/delete-all", json={"confirm": "delete"}).status_code == 400
    assert client.post("/api/photos/delete-all", json={"confirm": "999"}).status_code == 400

    # If pre-delete backup fails, delete is BLOCKED cleanly
    orig_backup = delete_service.create_pre_delete_backup
    monkeypatch.setattr(delete_service, "create_pre_delete_backup", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    r_blk = client.post("/api/photos/delete-all", json={"confirm": "DELETE"})
    assert r_blk.status_code == 500
    assert client.get("/api/stats").json()["photo_count"] == 4
    monkeypatch.setattr(delete_service, "create_pre_delete_backup", orig_backup)

    # Valid Admin Delete All -> creates backup FIRST, sends all 4 photos to Trash (restorable)
    r_ok = client.post("/api/photos/delete-all", json={"confirm": "4"}).json()
    assert r_ok["status"] == "ok"
    bak_file = Path(r_ok["backup_path"])
    assert bak_file.is_file()
    with zipfile.ZipFile(bak_file, "r") as zf:
        assert "database/pac_photos.db" in zf.namelist()
        assert "manifest/file_paths.json" in zf.namelist()

    prog = _wait_delete_done(client)
    assert prog["removed"] == 4
    assert client.get("/api/stats").json()["photo_count"] == 0
    assert client.get("/api/stats").json()["trash_count"] == 4

    # Settings and audit_log survived Delete All!
    assert client.get("/api/settings").json()["trash_retention_days"] == 30
    logs = client.get("/api/audit-log").json()["logs"]
    assert any(l["action"] == "delete_all_to_trash" for l in logs)

    # Permanent Empty Trash -> removes copied originals/thumbs/debug/DB rows, leaves external in_place file intact!
    emp = client.post("/api/trash/empty", json={"confirm": "DELETE"}).json()
    assert emp["status"] == "ok"
    prog_emp = _wait_delete_done(client)
    assert prog_emp["untouched_external"] == 1
    assert ext_file.is_file()
    assert client.get("/api/trash").json()["total"] == 0
    assert client.get("/api/settings").json()["trash_retention_days"] == 30


def test_path_traversal_refused_missing_file_no_crash_and_auto_purge(env):
    client, tmp_path = env
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("do not delete", encoding="utf-8")

    # 1. Path traversal helper refuses '..' and absolute paths
    assert delete_service.safe_storage_path(A.ORGANIZED_DIR, "../../outside_secret.txt") is None
    assert delete_service.safe_storage_path(A.THUMB_DIR, "../outside_secret.txt") is None
    assert delete_service.safe_storage_path(A.ORGANIZED_DIR, str(outside_secret)) is None

    # 2. Seed two trashed rows: one with traversal path + missing thumb, one expired 40 days ago, one recent 2 days ago
    old_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=40)).isoformat(timespec="seconds")
    new_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)).isoformat(timespec="seconds")
    old_file = _img(A.ORGANIZED_DIR / "unassigned" / "old_expired.jpg")
    recent_file = _img(A.ORGANIZED_DIR / "unassigned" / "recent_keep.jpg")

    conn = sqlite3.connect(A.DB_PATH)
    cid = conn.execute("SELECT id FROM classes WHERE name_normalized='unassigned'").fetchone()[0]
    conn.execute(
        "INSERT INTO photos (officer_id, filename, filepath, thumbnail_path, class_id, deleted_at, deleted_by) "
        "VALUES ('unassigned', 'evil.jpg', '../../outside_secret.txt', '../outside_secret.txt', ?, ?, 'admin')",
        (cid, old_ts),
    )
    conn.execute(
        "INSERT INTO photos (officer_id, filename, filepath, thumbnail_path, class_id, deleted_at, deleted_by) "
        "VALUES ('unassigned', 'missing.jpg', 'unassigned/does_not_exist.jpg', 'no_thumb.jpg', ?, ?, 'admin')",
        (cid, old_ts),
    )
    conn.execute(
        "INSERT INTO photos (officer_id, filename, filepath, thumbnail_path, class_id, deleted_at, deleted_by) "
        "VALUES ('unassigned', 'old_expired.jpg', 'unassigned/old_expired.jpg', '', ?, ?, 'admin')",
        (cid, old_ts),
    )
    conn.execute(
        "INSERT INTO photos (officer_id, filename, filepath, thumbnail_path, class_id, deleted_at, deleted_by) "
        "VALUES ('unassigned', 'recent_keep.jpg', 'unassigned/recent_keep.jpg', '', ?, ?, 'admin')",
        (cid, new_ts),
    )
    conn.commit()
    conn.close()

    # Retention=0 -> never auto-purge
    p0 = client.post("/api/trash/purge-expired?retention_days=0").json()
    assert p0["purged_rows"] == 0
    assert old_file.exists()

    # Retention=30 -> purges 3 expired rows, refuses traversal without touching outside_secret, skips missing without crash, keeps recent_keep!
    p30 = client.post("/api/trash/purge-expired?retention_days=30").json()
    assert p30["purged_rows"] == 3
    assert p30["missing"] >= 1
    assert any("traversal refused" in e["reason"].lower() for e in p30["errors"])
    assert outside_secret.is_file()
    assert not old_file.exists()
    assert recent_file.exists()
    assert client.get("/api/trash").json()["total"] == 1
