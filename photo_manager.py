"""
photo_manager.py – High-throughput thumbnail generation (Pillow), folder
synchronisation, and the Inbox (assign unsorted photos to officers) for
PAC-PhotoFinder.

Layout::

    photos/raw_incoming/            <- Inbox: unsorted photos land here
    photos/organized/<OFFICER_ID>/  <- one folder per officer
    thumbnails/                     <- 400x400 JPEG cache (thumbnails/_inbox/ for the inbox)
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path

from PIL import Image, ImageOps

import database

logger = logging.getLogger(__name__)

# File extensions we treat as photos (case-insensitive check)
SUPPORTED_EXTENSIONS: set[str] = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}

# Characters that are path separators, control characters, or illegal in Windows file names.
_BAD_ID_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')


# ---------------------------------------------------------------------------
# Safety helpers
# ---------------------------------------------------------------------------

def valid_officer_id(officer_id: str) -> bool:
    """Officer IDs become folder names, so reject anything path-like.

    Any language is fine (Khmer, English ...); only separators, control
    characters, Windows-reserved characters and dot-only names are refused.
    """
    return (
        bool(officer_id)
        and len(officer_id) <= 64
        and not _BAD_ID_CHARS.search(officer_id)
        and officer_id == officer_id.strip()
        and not officer_id.endswith(".")
        and set(officer_id) != {"."}
    )


def safe_filename(name: str) -> str:
    """Strip any directory part and Windows-illegal chars while preserving Khmer/Unicode combining marks."""
    name = re.split(r"[\\/]", name or "")[-1]
    name = re.sub(r"[^\w\u1780-\u17FF\u19E0-\u19FF .\-()]", "_", name).strip().lstrip(".")
    return name or "photo.jpg"


def unique_path(directory: Path, name: str) -> Path:
    """Return directory/name, or directory/name_2.ext etc. if it already exists."""
    p = directory / name
    if not p.exists():
        return p
    stem, suffix = Path(name).stem, Path(name).suffix
    n = 2
    while (directory / f"{stem}_{n}{suffix}").exists():
        n += 1
    return directory / f"{stem}_{n}{suffix}"


def inside(base: Path, *parts: str) -> Path | None:
    """Join and resolve; return the path only if it stays inside *base*."""
    try:
        p = Path(base).joinpath(*parts).resolve()
        p.relative_to(Path(base).resolve())
        return p
    except (ValueError, OSError):
        return None


# ---------------------------------------------------------------------------
# Thumbnail creation
# ---------------------------------------------------------------------------

def create_thumbnail(
    source_path: str | Path,
    target_path: str | Path,
    max_size: tuple[int, int] = (400, 400),
) -> bool:
    """Generate a JPEG thumbnail at *target_path* from *source_path*.

    * Respects EXIF orientation.
    * Converts RGBA / palette images to RGB before saving.
    * Returns ``True`` on success, ``False`` on any image-processing error.
    """
    try:
        with Image.open(source_path) as img:
            try:
                img = ImageOps.exif_transpose(img)
            except Exception:
                pass
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.thumbnail(max_size, Image.LANCZOS)
            Path(target_path).parent.mkdir(parents=True, exist_ok=True)
            img.save(str(target_path), "JPEG", quality=82, optimize=True)
            return True
    except Exception as exc:
        logger.warning("Thumbnail failed for %s: %s", source_path, exc)
        return False


# ---------------------------------------------------------------------------
# Directory synchronisation
# ---------------------------------------------------------------------------

def sync_organized_directory(
    db_path: str | Path,
    organized_dir: str | Path,
    thumb_dir: str | Path,
) -> int:
    """Walk *organized_dir*, generate thumbnails, and index every photo.

    Each immediate subdirectory of *organized_dir* is an ``officer_id``::

        photos/organized/PAC-084/DSC_001.JPG
                          ^^^^^^^  officer_id

    Returns the count of **newly** indexed files.
    """
    organized = Path(organized_dir)
    thumbs = Path(thumb_dir)
    thumbs.mkdir(parents=True, exist_ok=True)

    new_count = 0
    if not organized.is_dir():
        logger.info("Organized directory does not exist: %s", organized)
        return 0

    for officer_folder in sorted(organized.iterdir()):
        if not officer_folder.is_dir() or not valid_officer_id(officer_folder.name):
            continue
        officer_id = officer_folder.name

        for photo_file in sorted(officer_folder.iterdir()):
            if not photo_file.is_file() or photo_file.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue

            rel = f"{officer_id}/{photo_file.name}"
            # Reuse the stored thumbnail name for already-indexed photos; the
            # full filename (with extension) keeps DSC_1.jpg and DSC_1.png apart.
            thumb_name = database.get_photo_thumb(db_path, rel) or f"thumb_{officer_id}_{photo_file.name}.jpg"
            thumb_path = thumbs / thumb_name

            if not thumb_path.exists():
                if not create_thumbnail(photo_file, thumb_path):
                    continue  # skip un-processable images

            if database.record_photo(db_path, officer_id, photo_file.name, rel, thumb_name):
                new_count += 1

    return new_count


def prune_missing(db_path: str | Path, organized_dir: str | Path) -> int:
    """Remove index rows for files that were deleted from disk."""
    return database.remove_missing_photos(db_path, organized_dir)


# ---------------------------------------------------------------------------
# Inbox (photos/raw_incoming)
# ---------------------------------------------------------------------------

def list_inbox(raw_dir: str | Path) -> list[dict]:
    """Photos waiting in the inbox, oldest first (= shooting order)."""
    d = Path(raw_dir)
    if not d.is_dir():
        return []
    items = []
    for p in d.iterdir():
        if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS:
            items.append((p.stat().st_mtime, p.name))
    items.sort()
    return [{"name": n, "mtime": m} for m, n in items]


def inbox_thumb(raw_dir: str | Path, thumb_dir: str | Path, name: str) -> Path | None:
    """Return a cached thumbnail path for an inbox photo, creating it on demand."""
    src = inside(Path(raw_dir), name)
    if src is None or not src.is_file() or src.suffix.lower() not in SUPPORTED_EXTENSIONS:
        return None
    t = Path(thumb_dir) / "_inbox" / f"{src.name}.jpg"
    if not t.exists() and not create_thumbnail(src, t):
        return None
    return t


def assign_inbox_files(
    db_path: str | Path,
    raw_dir: str | Path,
    organized_dir: str | Path,
    thumb_dir: str | Path,
    officer_id: str,
    names: list[str],
) -> tuple[int, list[str]]:
    """Move inbox photos into photos/organized/<officer_id>/ and index them.

    Returns (moved_count, list_of_problem_messages).
    """
    if not valid_officer_id(officer_id):
        raise ValueError("Invalid officer ID")
    raw, org, thumbs = Path(raw_dir), Path(organized_dir), Path(thumb_dir)
    dest_dir = org / officer_id
    moved, problems = 0, []

    for name in names:
        src = inside(raw, name)
        if src is None or not src.is_file() or src.suffix.lower() not in SUPPORTED_EXTENSIONS:
            problems.append(f"{name}: not found in inbox")
            continue
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = unique_path(dest_dir, src.name)
        thumb_name = f"thumb_{officer_id}_{dest.name}.jpg"
        # Make the thumbnail first so an unreadable image never leaves the inbox.
        if not create_thumbnail(src, thumbs / thumb_name):
            problems.append(f"{name}: unreadable image, left in inbox")
            continue
        shutil.move(str(src), str(dest))
        database.record_photo(db_path, officer_id, dest.name, f"{officer_id}/{dest.name}", thumb_name)
        (thumbs / "_inbox" / f"{src.name}.jpg").unlink(missing_ok=True)
        moved += 1
    return moved, problems
