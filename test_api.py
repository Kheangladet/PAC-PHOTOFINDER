"""API test for PAC-PhotoFinder (needs: pip install httpx). Uses a temporary folder.
Run:  python test_api.py
"""
import io, os, sys, tempfile, shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    from fastapi.testclient import TestClient
except Exception:
    raise SystemExit("Install the test client first:  pip install httpx")
from PIL import Image
import app as A

TMP = Path(tempfile.mkdtemp(prefix="pac_api_"))
A.DB_PATH = TMP / "t.db"
A.ORGANIZED_DIR, A.RAW_DIR, A.THUMB_DIR = TMP / "organized", TMP / "raw", TMP / "thumbs"
os.environ.pop("PAC_PASSWORD", None)


def jpg(color=(120, 80, 40)):
    b = io.BytesIO(); Image.new("RGB", (300, 400), color).save(b, "JPEG"); return b.getvalue()


try:
    with TestClient(A.app) as c:
        # Anonymous API blocked before login
        assert c.get("/api/stats").status_code == 401
        r_setup = c.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "TestPassword!23", "confirm_password": "TestPassword!23"},
        )
        assert r_setup.status_code == 200, r_setup.text
        c.headers.update({"X-CSRF-Token": r_setup.json()["csrf_token"]})

        # Verify CSV endpoints are removed (404/405)
        assert c.post("/api/import-roster").status_code == 404
        assert c.post("/api/import-package").status_code == 404
        print("[OK] CSV import endpoints cleanly removed")

        # inbox upload -> list -> thumb -> assign
        files = [("files", (f"IMG_{i}.jpg", jpg((i * 70, 60, 60)), "image/jpeg")) for i in range(3)]
        files.append(("files", ("../../evil.jpg", jpg(), "image/jpeg"))); files.append(("files", ("doc.pdf", b"%PDF", "application/pdf")))
        up = c.post("/api/inbox/upload", files=files).json(); assert up["saved"] == 4 and len(up["rejected"]) == 1, up
        assert (A.RAW_DIR / "evil.jpg").is_file() and not (TMP / "evil.jpg").exists()
        inbox = c.get("/api/inbox").json(); assert inbox["total"] == 4
        assert c.get(inbox["files"][0]["thumb_url"]).status_code == 200
        assert c.get(inbox["files"][0]["full_url"]).headers["content-type"] == "image/jpeg"
        assert c.get("/api/stats").json()["inbox_count"] == 4
        print("[OK] upload to inbox (hostile filename neutralised, non-photo rejected), thumbs served")

        names = [f["name"] for f in inbox["files"]][:3]
        assert c.post("/api/inbox/assign", json={"files": names, "officer_id": "../x"}).status_code == 400
        a = c.post("/api/inbox/assign", json={"files": names, "officer_id": "PAC-001"}).json(); assert a["moved"] == 3, a
        s = c.get("/api/stats").json(); assert s["photo_count"] == 3 and s["inbox_count"] == 1, s
        res = c.get("/api/search", params={"q": "PAC-001"}).json()["results"]; assert len(res) == 1 and len(res[0]["photos"]) == 3
        p = res[0]["photos"][0]; assert c.get(p["thumbnail_url"]).status_code == 200 and c.get(p["full_url"]).status_code == 200
        print("[OK] assign moves photos, indexes them, search finds them, thumbs + full images load")

        # security: path traversal
        probes = ["/api/thumbnail/%2e%2e/app.py", "/api/thumbnail/%2e%2e/t.db", "/api/full-photo/PAC-001/%2e%2e/%2e%2e/app.py",
                  "/api/full-photo/%2e%2e/%2e%2e/app.py", "/api/inbox-file/%2e%2e/%2e%2e/app.py", "/api/inbox-thumb/%2e%2e/app.py",
                  "/api/full-photo/PAC-001/%2e%2e%2f%2e%2e%2fapp.py", "/api/full-photo/%2e%2e/x/app.py"]
        for u in probes:
            r = c.get(u); assert r.status_code == 404 and b"FastAPI" not in r.content and b"import" not in r.content, (u, r.status_code)
        # a non-photo file inside the photo folder must not be served either
        (A.ORGANIZED_DIR / "PAC-001" / "secret.txt").write_text("secret")
        assert c.get("/api/full-photo/PAC-001/secret.txt").status_code == 404
        print("[OK] path traversal blocked on all 4 file endpoints; non-photo files not served")

        # sync picks up hand-copied files and prunes deleted ones
        shutil.copy(A.ORGANIZED_DIR / "PAC-001" / sorted(os.listdir(A.ORGANIZED_DIR / "PAC-001"))[0], A.ORGANIZED_DIR / "PAC-001" / "manual.jpg")
        r = c.post("/api/index-organized").json(); assert r["new_photos_indexed"] == 1 and r["removed"] == 0, r
        (A.ORGANIZED_DIR / "PAC-001" / "manual.jpg").unlink()
        r = c.post("/api/index-organized").json(); assert r["removed"] == 1, r
        print("[OK] Sync Photos adds hand-copied files and drops deleted ones")

        # cross-site POST refused
        assert c.post("/api/index-organized", headers={"origin": "http://evil.example"}).status_code == 403
        print("[OK] cross-site POST refused")

        # Basic PAC_PASSWORD fallback when no session cookie is used
        with TestClient(A.app) as anon:
            os.environ["PAC_PASSWORD"] = "s3cret"
            assert anon.get("/api/stats").status_code == 401
            assert anon.get("/api/stats", auth=("x", "wrong")).status_code == 401
            assert anon.get("/api/stats", auth=("", "s3cret")).status_code == 200
            assert anon.get("/", auth=("anyone", "s3cret")).status_code == 200
            os.environ.pop("PAC_PASSWORD")
            print("[OK] PAC_PASSWORD protects everything when set")
    print("\n=== ALL API TESTS PASSED ===")
finally:
    shutil.rmtree(TMP, ignore_errors=True)
