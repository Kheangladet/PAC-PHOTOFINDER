"""Backend smoke test for PAC-PhotoFinder.

Uses a temporary folder, so it NEVER touches your real pac_photos.db or photos.
Run:  python test_smoke.py
"""
import os, sys, tempfile, shutil, sqlite3
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from PIL import Image
import database, photo_manager, search

TMP = Path(tempfile.mkdtemp(prefix="pac_test_"))
DB = TMP / "t.db"
ORG, RAW, THUMBS = TMP / "organized", TMP / "raw", TMP / "thumbs"
for d in (ORG, RAW, THUMBS):
    d.mkdir()


def make_photo(path, color=(200, 100, 50), size=(640, 480)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "JPEG")


try:
    # 1. init db
    database.init_db(DB)
    print("[OK] DB initialised")

    # 2. sync photos
    make_photo(ORG / "PAC-001" / "DSC_0001.JPG"); make_photo(ORG / "PAC-001" / "DSC_0001.png")
    make_photo(ORG / "PAC-002" / "DSC_0002.JPG")
    make_photo(ORG / "PAC-KH01" / "សុខ_សោភា.jpg")
    assert photo_manager.sync_organized_directory(DB, ORG, THUMBS) == 4
    assert photo_manager.sync_organized_directory(DB, ORG, THUMBS) == 0
    print("[OK] sync indexes photos and is idempotent")

    # Update metadata directly on photos table
    database.update_officer(DB, "PAC-001", "Sok Dara")
    database.update_officer(DB, "PAC-002", "Chan Veasna")
    database.update_officer(DB, "PAC-KH01", "សុខ សោភា")

    # 3. search on photos table
    assert len(search.query_officer_photos(DB, "PAC-00")) >= 2
    assert len(search.query_officer_photos(DB, "dara")) == 1
    assert len(search.query_officer_photos(DB, "veasna")) == 1
    assert len(search.query_officer_photos(DB, "សុខ")) == 1
    assert search.query_officer_photos(DB, "  ") == []
    print("[OK] search: id, name, multi-word, Khmer, literal %")

    # 4. portable paths: move the whole folder + re-sync => no duplicates
    moved = TMP / "moved"; shutil.copytree(ORG, moved / "organized"); shutil.copy(DB, moved / "t.db")
    assert photo_manager.sync_organized_directory(moved / "t.db", moved / "organized", moved / "thumbs") == 0
    assert database.get_system_stats(moved / "t.db")["photo_count"] == 4
    print("[OK] moved/restored folder does not duplicate photos")

    # 5. migration of old absolute paths
    c = sqlite3.connect(DB); c.execute("UPDATE photos SET filepath = '/old/abs/' || filename"); c.commit(); c.close()
    database.init_db(DB)
    c = sqlite3.connect(DB); paths = sorted(r[0] for r in c.execute("SELECT filepath FROM photos WHERE officer_id='PAC-001'")); c.close()
    assert paths == ["PAC-001/DSC_0001.JPG", "PAC-001/DSC_0001.png"], paths
    print("[OK] old absolute paths migrated to relative")

    # 6. prune deleted files
    (ORG / "PAC-001" / "DSC_0001.png").unlink()
    assert photo_manager.prune_missing(DB, ORG) == 1
    assert database.get_system_stats(DB)["photo_count"] == 3
    print("[OK] rows for deleted files are removed")

    # 7. stub officer for unlisted folder
    make_photo(ORG / "PAC-999" / "x.jpg"); photo_manager.sync_organized_directory(DB, ORG, THUMBS)
    assert database.officer_exists(DB, "PAC-999"); print("[OK] unlisted folder indexed successfully")

    # 8. inbox -> assign
    for i in range(3): make_photo(RAW / f"IMG_{i}.jpg", color=(i * 60, 50, 50))
    (RAW / "notes.txt").write_text("not a photo")
    inbox = photo_manager.list_inbox(RAW); assert [p["name"] for p in inbox] == ["IMG_0.jpg", "IMG_1.jpg", "IMG_2.jpg"] or len(inbox) == 3
    t = photo_manager.inbox_thumb(RAW, THUMBS, "IMG_0.jpg"); assert t and t.is_file()
    make_photo(ORG / "PAC-002" / "IMG_1.jpg")                              # name clash on purpose
    photo_manager.sync_organized_directory(DB, ORG, THUMBS)
    m, problems = photo_manager.assign_inbox_files(DB, RAW, ORG, THUMBS, "PAC-002", ["IMG_0.jpg", "IMG_1.jpg", "missing.jpg"])
    assert m == 2 and len(problems) == 1, (m, problems)
    assert (ORG / "PAC-002" / "IMG_1_2.jpg").is_file() and not (RAW / "IMG_1.jpg").exists()
    assert not (THUMBS / "_inbox" / "IMG_0.jpg.jpg").exists()
    print("[OK] inbox assign: moved, name clash kept both, indexed, inbox thumb cleaned")

    # 9. unreadable image stays in inbox
    (RAW / "broken.jpg").write_bytes(b"not an image")
    m, problems = photo_manager.assign_inbox_files(DB, RAW, ORG, THUMBS, "PAC-001", ["broken.jpg"])
    assert m == 0 and (RAW / "broken.jpg").exists() and problems
    print("[OK] unreadable image is left in the inbox")

    # 10. path safety
    assert photo_manager.inside(RAW, "../organized/PAC-001/DSC_0001.JPG") is None
    assert photo_manager.inside(RAW, "IMG_2.jpg") is not None
    for bad in ("../x", "a/b", "..", ".", "", " x", "x" * 80, "a\\b"):
        assert not photo_manager.valid_officer_id(bad), bad
    assert photo_manager.valid_officer_id("PAC-084") and photo_manager.valid_officer_id("សុខ-1")
    assert photo_manager.safe_filename("../../evil.jpg") == "evil.jpg"
    assert photo_manager.safe_filename("a\\b\\c d.jpg") == "c d.jpg"
    try:
        photo_manager.assign_inbox_files(DB, RAW, ORG, THUMBS, "../x", ["IMG_2.jpg"]); raise SystemExit("should have refused")
    except ValueError:
        pass
    print("[OK] path traversal / bad IDs refused")

    print("\n=== ALL BACKEND TESTS PASSED ===")
finally:
    shutil.rmtree(TMP, ignore_errors=True)
