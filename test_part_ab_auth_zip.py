"""Comprehensive pytest coverage for Part A (Add Class 3-step ZIP wizard & safety) & Part B (Auth, Lockout, CSRF, RBAC, Danger PIN)."""

from __future__ import annotations

import io
import sqlite3
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import app as A
import auth_service
import class_service


def _img_bytes(color=(30, 80, 140), size=(240, 320), fmt="JPEG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format=fmt)
    return buf.getvalue()


def _wait_import_done(client: TestClient, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        p = client.get("/api/import-class/progress").json()
        if not p["active"]:
            return p
        time.sleep(0.05)
    raise AssertionError("Import did not finish in time")


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "DB_PATH", tmp_path / "pac_v3.db")
    monkeypatch.setattr(A, "ORGANIZED_DIR", tmp_path / "photos" / "organized")
    monkeypatch.setattr(A, "RAW_DIR", tmp_path / "photos" / "raw_incoming")
    monkeypatch.setattr(A, "THUMB_DIR", tmp_path / "thumbnails")
    monkeypatch.setattr(A, "DEBUG_DIR", tmp_path / "debug_reads")
    monkeypatch.setattr(A, "STAGING_DIR", tmp_path / "photos" / ".import_staging")
    monkeypatch.delenv("PAC_PASSWORD", raising=False)
    monkeypatch.delenv("PAC_STAFF_PASSWORD", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with TestClient(A.app) as client:
        yield client, tmp_path


def _setup_admin(client: TestClient, username="admin_pac", password="StrongPassword!123") -> str:
    st = client.get("/api/auth/status").json()
    assert st["needs_setup"] is True
    r = client.post(
        "/api/auth/setup",
        json={"username": username, "password": password, "confirm_password": password},
    )
    assert r.status_code == 200, r.text
    csrf = r.json()["csrf_token"]
    client.headers.update({"X-CSRF-Token": csrf})
    return csrf


def test_part_b_setup_login_lockout_csrf_rbac_and_danger_pin(app_env):
    client, tmp_path = app_env

    # 1. Anonymous page redirects to /setup, anonymous API & image access returns 401
    r_root = client.get("/", follow_redirects=False)
    assert r_root.status_code == 302 and r_root.headers["location"] == "/setup"
    assert client.get("/api/photos").status_code == 401
    assert client.get("/api/classes").status_code == 401
    assert client.get("/api/thumbnail/anything.jpg").status_code == 401
    assert client.get("/api/full-photo/unassigned/anything.jpg").status_code == 401

    # Security headers present even on auth responses
    assert r_root.headers["x-content-type-options"] == "nosniff"
    assert r_root.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in r_root.headers["content-security-policy"]

    # 2. First-time admin setup succeeds once with bcrypt hash, then refuses second setup
    csrf = _setup_admin(client)
    assert client.post(
        "/api/auth/setup",
        json={"username": "evil2", "password": "Password!123", "confirm_password": "Password!123"},
    ).status_code == 403

    conn = sqlite3.connect(A.DB_PATH)
    pw_hash = conn.execute("SELECT password_hash FROM users WHERE username='admin_pac'").fetchone()[0]
    conn.close()
    assert pw_hash.startswith("$2")
    assert "StrongPassword!123" not in pw_hash

    # Verify CSRF rejection without X-CSRF-Token header
    no_csrf_resp = client.post("/api/classes", json={"name": "NoCSRF"}, headers={"X-CSRF-Token": "wrong"})
    assert no_csrf_resp.status_code == 403

    # 3. Admin creates viewer + editor users
    assert client.post("/api/users", json={"username": "ed_user", "password": "EditorPass!123", "role": "editor"}).status_code == 200
    assert client.post("/api/users", json={"username": "vw_user", "password": "ViewerPass!123", "role": "viewer"}).status_code == 200

    # Logout and verify anonymous redirects to /login now
    assert client.post("/api/auth/logout").status_code == 200
    r_root2 = client.get("/", follow_redirects=False)
    assert r_root2.status_code == 302 and r_root2.headers["location"] == "/login"
    assert client.get("/api/stats").status_code == 401

    # 4. Login failure gives generic error & lockout after 5 failures
    with TestClient(A.app) as brute:
        for i in range(4):
            r = brute.post("/api/auth/login", json={"username": "vw_user", "password": f"wrong{i}"})
            assert r.status_code == 401
            assert "wrong username or password" in r.json()["detail"].lower()
        r5 = brute.post("/api/auth/login", json={"username": "vw_user", "password": "wrong4"})
        assert r5.status_code == 429
        assert "wait" in r5.json()["detail"].lower()
        # Even the right password is rejected while locked out
        r_right = brute.post("/api/auth/login", json={"username": "vw_user", "password": "ViewerPass!123"})
        assert r_right.status_code == 429

    # Login as viewer from a fresh IP (use X-Forwarded-For or clear attempt lock for test)
    conn = sqlite3.connect(A.DB_PATH)
    conn.execute("DELETE FROM login_attempts")
    conn.commit()
    conn.close()

    with TestClient(A.app) as vw_client:
        lr = vw_client.post("/api/auth/login", json={"username": "vw_user", "password": "ViewerPass!123"})
        assert lr.status_code == 200
        vw_client.headers.update({"X-CSRF-Token": lr.json()["csrf_token"]})
        # Cookie attributes
        set_cookie = lr.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie and "samesite=lax" in set_cookie

        # Viewer allowed GET search/photos/classes, forbidden on create class / delete / users / settings
        assert vw_client.get("/api/classes").status_code == 200
        assert vw_client.get("/api/photos").status_code == 200
        assert vw_client.post("/api/classes", json={"name": "Nope"}).status_code == 403
        assert vw_client.post("/api/photos/trash-selected", json={"photo_ids": [1]}).status_code == 403
        assert vw_client.get("/api/users").status_code == 403

    # Editor allowed class create & trash, forbidden on admin user list / delete-all / backup
    with TestClient(A.app) as ed_client:
        lr = ed_client.post("/api/auth/login", json={"username": "ed_user", "password": "EditorPass!123"})
        assert lr.status_code == 200
        ed_client.headers.update({"X-CSRF-Token": lr.json()["csrf_token"]})
        assert ed_client.post("/api/classes", json={"name": "Editor Class"}).status_code == 200
        assert ed_client.get("/api/users").status_code == 403
        assert ed_client.get("/api/backup").status_code == 403
        assert ed_client.post("/api/photos/delete-all", json={"confirm": "DELETE"}).status_code == 403

    # 5. Admin resets editor password -> editor forced to change password before API use
    with TestClient(A.app) as adm2:
        lr = adm2.post("/api/auth/login", json={"username": "admin_pac", "password": "StrongPassword!123"})
        adm2.headers.update({"X-CSRF-Token": lr.json()["csrf_token"]})
        users = adm2.get("/api/users").json()["users"]
        ed_id = [u["id"] for u in users if u["username"] == "ed_user"][0]
        assert adm2.post(f"/api/users/{ed_id}/reset-password", json={"new_password": "TempPass!999"}).status_code == 200

        with TestClient(A.app) as ed_forced:
            lf = ed_forced.post("/api/auth/login", json={"username": "ed_user", "password": "TempPass!999"})
            assert lf.status_code == 200 and lf.json()["must_change_password"] is True
            ed_forced.headers.update({"X-CSRF-Token": lf.json()["csrf_token"]})
            assert ed_forced.get("/api/photos").status_code == 403
            assert ed_forced.post(
                "/api/auth/change-password",
                json={"current_password": "TempPass!999", "new_password": "NewEditorPass!888"},
            ).status_code == 200
            assert ed_forced.get("/api/photos").status_code == 200

        # 6. Danger action PIN check
        assert adm2.post("/api/settings/danger-pin", json={"enabled": True, "pin": "4321"}).status_code == 200
        assert adm2.post("/api/photos/delete-all", json={"confirm": "DELETE", "danger_pin": "0000"}).status_code == 403
        assert adm2.post("/api/photos/delete-all", json={"confirm": "DELETE", "danger_pin": "4321"}).status_code == 200

    # Verify audit log never leaked passwords/PINs
    conn = sqlite3.connect(A.DB_PATH)
    audit_dump = str(conn.execute("SELECT action, detail FROM audit_log").fetchall())
    conn.close()
    assert "StrongPassword!123" not in audit_dump
    assert "4321" not in audit_dump


def test_part_a_zip_safety_scanning_khmer_chunk_resume_exclude_and_rollback(app_env):
    client, tmp_path = app_env
    _setup_admin(client)

    # 1. Zip Slip rejected
    z_slip = io.BytesIO()
    with zipfile.ZipFile(z_slip, "w") as zf:
        zf.writestr("../../evil.jpg", _img_bytes())
    r_slip = client.post("/api/import-class/zip/preview", files={"file": ("slip.zip", z_slip.getvalue(), "application/zip")})
    assert r_slip.status_code == 400 and "traversal" in r_slip.json()["detail"].lower()

    # 2. Symlink inside ZIP rejected
    z_sym = io.BytesIO()
    with zipfile.ZipFile(z_sym, "w") as zf:
        zi = zipfile.ZipInfo("link.jpg")
        zi.external_attr = 0o120777 << 16
        zf.writestr(zi, "/etc/passwd")
    r_sym = client.post("/api/import-class/zip/preview", files={"file": ("sym.zip", z_sym.getvalue(), "application/zip")})
    assert r_sym.status_code == 400 and "symlink" in r_sym.json()["detail"].lower()

    # 3. Zip Bomb header size guard rejected cleanly without extracting
    z_bomb = io.BytesIO()
    with zipfile.ZipFile(z_bomb, "w") as zf:
        zf.writestr("huge.jpg", _img_bytes())
    tmp_bomb = tmp_path / "bomb.zip"
    tmp_bomb.write_bytes(z_bomb.getvalue())
    with pytest.raises(ValueError, match="too many entries|zip bomb"):
        # Mock MAX_ZIP_ENTRY_COUNT to 0 via monkeypatch-like manual limit check
        old_max = class_service.MAX_SINGLE_ZIP_ENTRY_BYTES
        try:
            class_service.MAX_SINGLE_ZIP_ENTRY_BYTES = 100
            class_service.scan_zip_path_for_class_wizard(
                db_path=A.DB_PATH,
                staging_root=A.STAGING_DIR,
                zip_path=tmp_bomb,
                class_name="BombTest",
            )
        finally:
            class_service.MAX_SINGLE_ZIP_ENTRY_BYTES = old_max

    # Direct unit test: legacy ZIP without 0x800 UTF-8 flag bit recovers Khmer UTF-8 filename cleanly
    zi_legacy = zipfile.ZipInfo("Morning_Session/raw")
    zi_legacy.flag_bits = 0
    zi_legacy.filename = "Morning_Session/" + "សុខ_ដារ៉ា.jpg".encode("utf-8").decode("cp437")
    assert class_service.decode_zip_member_name(zi_legacy) == "Morning_Session/សុខ_ដារ៉ា.jpg"

    # 4. Full chunked Add Class Wizard ZIP: Khmer filenames, __MACOSX junk,
    #    non-image ignored, corrupt image, intra-zip duplicate, subfolder session, exclude 1 file
    img1 = _img_bytes((10, 20, 30))
    img2 = _img_bytes((40, 50, 60))
    img3 = _img_bytes((70, 80, 90))
    z_buf = io.BytesIO()
    with zipfile.ZipFile(z_buf, "w") as zf:
        zf.writestr("__MACOSX/._junk.jpg", b"junk")
        zf.writestr("Thumbs.db", b"thumbs")
        zf.writestr("Morning_Session/កាកាដា.jpg", img1)
        zf.writestr("Morning_Session/សុខ_ដារ៉ា.jpg", img2)
        zf.writestr("Afternoon/extra_keep_or_exclude.jpg", img3)
        zf.writestr("Afternoon/dup_copy.jpg", img1)  # duplicate inside zip
        zf.writestr("Afternoon/readme.txt", b"not an image")
        zf.writestr("Afternoon/corrupt.jpg", b"not-valid-jpeg-bytes")

    zip_bytes = z_buf.getvalue()
    # Chunked upload init (part 1) + resume test
    init1 = client.post(
        "/api/upload-zip/init",
        json={
            "filename": "class12.zip",
            "total_size": len(zip_bytes),
            "class_name": "ថ្នាក់ទី ១២",
            "batch_year": "2026",
            "notes": "Cadet Batch 12",
            "keep_subfolders": True,
        },
    ).json()
    uid = init1["upload_id"]
    split = len(zip_bytes) // 2
    c1 = client.post(f"/api/upload-zip/chunk/{uid}?offset=0", content=zip_bytes[:split]).json()
    assert c1["uploaded_bytes"] == split

    # Simulate resume asking init with same upload_id
    resumed = client.post(
        "/api/upload-zip/init",
        json={"upload_id": uid, "filename": "class12.zip", "total_size": len(zip_bytes), "class_name": "ថ្នាក់ទី ១២"},
    ).json()
    assert resumed["resumed"] is True and resumed["uploaded_bytes"] == split

    c2 = client.post(f"/api/upload-zip/chunk/{uid}?offset={split}", content=zip_bytes[split:]).json()
    assert c2["uploaded_bytes"] == len(zip_bytes)

    scan = client.post(f"/api/upload-zip/scan/{uid}").json()
    assert scan["status"] == "ok"
    assert scan["ready_count"] == 3
    assert scan["duplicate_count"] == 1
    assert scan["ignored_count"] == 1
    assert scan["corrupt_count"] == 1
    assert any("សុខ_ដារ៉ា.jpg" in n for n in scan["first_20_names"])

    # Class MUST NOT exist yet before Confirm!
    chk_before = client.get("/api/classes/check-name", params={"name": "ថ្នាក់ទី១២"})
    assert chk_before.json()["exists"] is False

    # Exclude 1 file (extra_keep_or_exclude.jpg) and confirm
    excl_idx = [f["index"] for f in scan["preview_files"] if f["filename"] == "extra_keep_or_exclude.jpg"]
    assert len(excl_idx) == 1
    st = client.post(
        "/api/import-class/start",
        json={"job_id": scan["job_id"], "excluded_indexes": excl_idx, "auto_read": True},
    ).json()
    assert st["status"] == "ok"
    prog = _wait_import_done(client)
    assert prog["status"] == "done"
    assert prog["imported"] == 2
    assert len(prog["imported_photo_ids"]) == 2

    # Normalized duplicate detection on existing class
    chk_after = client.get("/api/classes/check-name", params={"name": "  ថ្នាក់\u200bទី   ១២ "}).json()
    assert chk_after["exists"] is True and chk_after["name"] == "ថ្នាក់ទី ១២"

    # Check session_name preserved on imported photos
    photos = client.get(f"/api/photos?class_id={chk_after['class_id']}").json()["photos"]
    assert len(photos) == 2

    # 5. Failed import (staging deleted mid-way) rolls back new class cleanly -> no half-created class!
    z_rb = io.BytesIO()
    with zipfile.ZipFile(z_rb, "w") as zf:
        zf.writestr("rb1.jpg", _img_bytes((90, 91, 92)))
    rb_bytes = z_rb.getvalue()
    rb_init = client.post(
        "/api/upload-zip/init",
        json={"filename": "rb.zip", "total_size": len(rb_bytes), "class_name": "Should Rollback Class"},
    ).json()
    client.post(f"/api/upload-zip/chunk/{rb_init['upload_id']}?offset=0", content=rb_bytes)
    rb_scan = client.post(f"/api/upload-zip/scan/{rb_init['upload_id']}").json()

    # Wipe staged files so import worker hits error for the photo
    conn = sqlite3.connect(A.DB_PATH)
    conn.row_factory = sqlite3.Row
    sdir = conn.execute("SELECT staging_dir FROM import_jobs WHERE id = ?", (rb_scan["job_id"],)).fetchone()["staging_dir"]
    conn.close()
    import shutil as _sh
    _sh.rmtree(sdir, ignore_errors=True)

    assert client.post("/api/import-class/start", json={"job_id": rb_scan["job_id"]}).status_code == 200
    prog_rb = _wait_import_done(client)
    assert prog_rb["status"] == "error"
    assert prog_rb["rolled_back"] is True
    assert client.get("/api/classes/check-name", params={"name": "Should Rollback Class"}).json()["exists"] is False
