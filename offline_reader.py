"""Free, 100% offline chest name-plate reader for PAC-PhotoFinder.

Flow per photo:
  1. Load the ORIGINAL full-resolution file (EXIF-rotated), never a thumbnail.
  2. Locate and deskew the blue uniform chest name plate using OpenCV HSV +
     minAreaRect geometry (falling back to the lower-chest region if not found).
  3. Crop from the ORIGINAL at full resolution, trim border, and split Line 1
     (rank + Khmer name) and Line 2 (ID digits) via projection valley.
  4. Read with anaksor-ocr (ONNX Khmer specialist detector + recognizer).
  5. Normalize Khmer numerals -> 0-9, Unicode NFC, strip zero-width chars,
     validate against ID_PATTERN, and return a claude_reader.ReadResult.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

import claude_reader as cr

logger = logging.getLogger("pac-photofinder.offline")

BASE_DIR = Path(__file__).resolve().parent
ANAKSOR_HOME = BASE_DIR / "models" / "anaksor"
os.environ.setdefault("ANAKSOR_HOME", str(ANAKSOR_HOME))

try:
    import anaksor
except ImportError:
    anaksor = None

_ocr_local = threading.local()
_ocr_init_lock = threading.Lock()

_RANK_PREFIX_RE = re.compile(r"^[\[\(\s]*((?:[អវឧពន]\s*\.\s*)+)(.+)$")
_ID_CANDIDATE_RE = re.compile(r"(?:PAC[\-_]?\d{3,8}|[\d\u17E0-\u17E9]{4,10})", re.IGNORECASE)
_KHMER_TEXT_RE = re.compile(r"[\u1780-\u17FF]")


def _get_ocr():
    """Return a thread-local anaksor OCR instance (serializing first weight download)."""
    if anaksor is None:
        raise RuntimeError("anaksor-ocr is not installed. Run: pip install anaksor-ocr onnxruntime")
    inst = getattr(_ocr_local, "ocr", None)
    if inst is None:
        with _ocr_init_lock:
            ANAKSOR_HOME.mkdir(parents=True, exist_ok=True)
            os.environ["ANAKSOR_HOME"] = str(ANAKSOR_HOME)
            inst = anaksor.OCR(backend="onnx")
            _ocr_local.ocr = inst
    return inst


def is_offline_reader_ready() -> dict[str, Any]:
    """Report whether the free offline ONNX Khmer reader is available."""
    weights_cached = ANAKSOR_HOME.is_dir() and any(ANAKSOR_HOME.rglob("*.onnx"))
    return {
        "anaksor_installed": anaksor is not None,
        "weights_cached": weights_cached,
        "ready": anaksor is not None,
        "engine": "anaksor_onnx",
    }


def locate_and_crop_blue_plate(bgr: np.ndarray) -> tuple[np.ndarray, list[int], str]:
    """Locate and deskew the dark-blue chest name plate on the original image.

    Returns (cropped_bgr, box_1000, plate_source).
    """
    h, w = bgr.shape[:2]
    y0, y1 = int(h * 0.50), int(h * 0.86)
    x0, x1 = int(w * 0.08), int(w * 0.50)
    roi = bgr[y0:y1, x0:x1]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array([92, 35, 15]), np.array([140, 255, 240]))
    k = cv2.getStructuringElement(cv2.MORPH_RECT, (13, 7))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k, iterations=2)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best = None
    best_score = -1.0
    for cnt in contours:
        rx, ry, rw, rh = cv2.boundingRect(cnt)
        if rw < w * 0.08 or rw > w * 0.36 or rh < h * 0.015 or rh > h * 0.11:
            continue
        aspect = rw / max(1, rh)
        if not (2.0 <= aspect <= 8.0):
            continue
        area = cv2.contourArea(cnt)
        solidity = area / max(1.0, rw * rh)
        if solidity < 0.40:
            continue
        cy = (y0 + ry + rh / 2) / h
        score = solidity * 2.0 + (1.0 - abs(aspect - 4.4) / 5.0) - abs(cy - 0.72)
        if score > best_score:
            best_score = score
            best = (cnt, (x0 + rx, y0 + ry, x0 + rx + rw, y0 + ry + rh))

    if best is None:
        fx0, fy0, fx1, fy1 = int(w * 0.08), int(h * 0.52), int(w * 0.50), int(h * 0.86)
        box = [520, 80, 860, 500]
        return bgr[fy0:fy1, fx0:fx1], box, "fallback_lower_chest"

    cnt, (bx0, by0, bx1, by1) = best
    rect = cv2.minAreaRect(cnt)
    (cx, cy), (rw, rh), angle = rect
    if rw < rh:
        rw, rh = rh, rw
        angle += 90.0
    if angle > 45:
        angle -= 90
    elif angle < -45:
        angle += 90

    center = (x0 + cx, y0 + cy)
    mat = cv2.getRotationMatrix2D(center, angle, 1.0)
    rotated = cv2.warpAffine(bgr, mat, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    rx0 = max(0, int(center[0] - rw * 0.50))
    ry0 = max(0, int(center[1] - rh * 0.52))
    rx1 = min(w, int(center[0] + rw * 0.50))
    ry1 = min(h, int(center[1] + rh * 0.52))
    crop = rotated[ry0:ry1, rx0:rx1]
    if crop.size == 0:
        crop = bgr[by0:by1, bx0:bx1]

    box = [
        int(max(0, by0 / h * 1000)),
        int(max(0, bx0 / w * 1000)),
        int(min(1000, by1 / h * 1000)),
        int(min(1000, bx1 / w * 1000)),
    ]
    return crop, box, "located"


def _split_top_bottom(inner_bgr: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Find the quietest horizontal valley between Line 1 (Name) and Line 2 (ID)."""
    ih = inner_bgr.shape[0]
    rg = cv2.addWeighted(inner_bgr[:, :, 2], 0.55, inner_bgr[:, :, 1], 0.45, 0)
    k_small = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    th_small = cv2.morphologyEx(rg, cv2.MORPH_TOPHAT, k_small)
    row_energy = th_small.mean(axis=1)
    s0, s1 = int(ih * 0.42), int(ih * 0.72)
    split_y = s0 + int(np.argmin(row_energy[s0:s1])) if s1 > s0 else int(ih * 0.58)
    rgb = cv2.cvtColor(inner_bgr, cv2.COLOR_BGR2RGB)
    return rgb[: split_y + 1, :], rgb[max(0, split_y - 1) :, :]


def _clean_rank_and_name(raw_name: str) -> tuple[str, str]:
    txt = cr.normalize_text(raw_name)
    txt = re.sub(r"^[\[\(\.\-\s\|]+|[\]\)\.\-\s\|]+$", "", txt).strip()
    m = _RANK_PREFIX_RE.match(txt)
    if m:
        rank = re.sub(r"\s+", "", m.group(1)).strip()
        name = re.sub(r"^[\.\-\s]+", "", cr.normalize_text(m.group(2))).strip()
        return rank, name
    m2 = re.match(r"^([អវឧពន])\s+([\u1780-\u17FF].{2,})$", txt)
    if m2:
        return f"{m2.group(1)}.", cr.normalize_text(m2.group(2))
    return "", txt


def _clean_id_token(raw_id: str) -> str:
    s = cr.normalize_text(raw_id)
    # Strip common trailing Khmer/punctuation artifacts like '។' or '!'
    s = re.sub(r"[។៕!?,.:;'\"]+", "", s).strip()
    m = _ID_CANDIDATE_RE.search(s)
    return m.group(0) if m else s


def process_photo(path: str, client: Any = None, debug_dir: str | None = None) -> cr.ReadResult:
    """Read one original photo offline using OpenCV plate crop + anaksor ONNX."""
    t0 = time.time()
    res = cr.ReadResult(filename=os.path.basename(path))
    raw_locate: dict[str, Any] | None = None
    raw_read: dict[str, Any] | None = None
    crop_pil: Image.Image | None = None

    try:
        img = cr.load_original(path)
        bgr = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
        crop_bgr, box, source = locate_and_crop_blue_plate(bgr)
        res.plate_source = source
        res.plate_box = json.dumps(box)
        raw_locate = {"found": source == "located", "box_2d": box, "engine": "opencv_blue_plate"}

        crop_rgb = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2RGB)
        crop_pil = cr.prepare_crop(Image.fromarray(crop_rgb))

        ch, cw = crop_bgr.shape[:2]
        if source == "located" and ch > 20 and cw > 40:
            inner = crop_bgr[int(ch * 0.09) : int(ch * 0.96), int(cw * 0.04) : int(cw * 0.96)]
        else:
            inner = crop_bgr

        ocr = _get_ocr()
        top_rgb, bot_rgb = _split_top_bottom(inner)
        top_up = cv2.resize(top_rgb, (0, 0), fx=3.0, fy=3.0, interpolation=cv2.INTER_CUBIC)
        bot_up = cv2.resize(bot_rgb, (0, 0), fx=4.0, fy=4.0, interpolation=cv2.INTER_CUBIC)
        bot_gray = cv2.cvtColor(bot_up, cv2.COLOR_RGB2GRAY)
        bot_clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(bot_gray)
        bot_clahe_rgb = cv2.cvtColor(bot_clahe, cv2.COLOR_GRAY2RGB)
        bot_inv_rgb = cv2.cvtColor(255 - bot_clahe, cv2.COLOR_GRAY2RGB)
        inner_up = cv2.resize(
            cv2.cvtColor(inner, cv2.COLOR_BGR2RGB), (0, 0), fx=4.0, fy=4.0, interpolation=cv2.INTER_CUBIC
        )

        det_res = ocr(inner_up, box_thresh=0.18, thresh=0.15, unclip_ratio=2.0)
        det_lines = [(ln["text"], float(ln["rec_score"])) for ln in det_res.get("lines", [])]
        r_top, r_bot_raw, r_bot_clahe, r_bot_inv = ocr.recognizer.recognize(
            [top_up, bot_up, bot_clahe_rgb, bot_inv_rgb]
        )

        # Pick best name line (prefer direct top strip if Khmer & longer/valid, else detector line)
        top_txt, top_score = r_top["text"], float(r_top["score"])
        det_name_candidates = [
            (t, s) for t, s in det_lines
            if _KHMER_TEXT_RE.search(t) and not re.fullmatch(r"[\d\u17E0-\u17E9\s]+", t)
        ]
        chosen_name_raw, name_score = top_txt, top_score
        if det_name_candidates:
            best_det = max(det_name_candidates, key=lambda x: x[1])
            if (not _KHMER_TEXT_RE.search(chosen_name_raw)) or (
                len(best_det[0]) >= len(chosen_name_raw) and best_det[1] > top_score
            ):
                chosen_name_raw, name_score = best_det

        # Pick best ID line across raw/CLAHE/inverted crops and detector numeric lines
        bot_candidates = [
            (_clean_id_token(r["text"]), float(r["score"]))
            for r in (r_bot_raw, r_bot_clahe, r_bot_inv)
            if (r["text"] or "").strip()
        ]
        for t, s in det_lines:
            if re.search(r"[\d\u17E0-\u17E9]{4,}", t):
                bot_candidates.append((_clean_id_token(t), s))

        valid_bot = [
            (tok, sc) for tok, sc in bot_candidates
            if cr.valid_id(cr.id_to_arabic(tok))
        ]
        if valid_bot:
            chosen_id_raw, id_score = max(valid_bot, key=lambda x: x[1])
        elif bot_candidates:
            chosen_id_raw, id_score = max(bot_candidates, key=lambda x: x[1])
        else:
            chosen_id_raw, id_score = "", 0.0
        bot_txt, bot_score = r_bot_raw["text"], float(r_bot_raw["score"])

        rank, clean_name = _clean_rank_and_name(chosen_name_raw)
        is_kh = bool(_KHMER_TEXT_RE.search(clean_name))

        res.rank = rank
        res.name_khmer = clean_name if is_kh else ""
        res.name_latin = "" if is_kh else clean_name
        res.id_raw = chosen_id_raw
        res.id_arabic = cr.id_to_arabic(chosen_id_raw)

        min_score = min(name_score if clean_name else 0.0, id_score if res.id_arabic else 0.0)
        if min_score >= 0.85:
            res.confidence = "high"
        elif min_score >= 0.70:
            res.confidence = "medium"
        else:
            res.confidence = "low"

        if id_score < 0.70 and res.id_arabic:
            res.unreadable_parts = f"low ID confidence ({id_score:.2f})"
        elif name_score < 0.70 and clean_name:
            res.unreadable_parts = f"low name confidence ({name_score:.2f})"

        cr.decide_status(res)
        if res.unreadable_parts and res.status == "Read" and min_score < 0.70:
            res.status = "Needs review"
            res.fail_reason = res.unreadable_parts

        raw_read = {
            "engine": "anaksor_onnx",
            "det_lines": det_lines,
            "rec_top": {"text": top_txt, "score": round(top_score, 3)},
            "rec_bot": {"text": bot_txt, "score": round(bot_score, 3)},
        }
    except Exception as exc:
        res.status = "Failed"
        res.fail_reason = f"{type(exc).__name__}: {exc}"
        logger.error("Offline reader failed on %s: %s", res.filename, res.fail_reason)

    res.seconds = round(time.time() - t0, 2)

    if debug_dir:
        os.makedirs(debug_dir, exist_ok=True)
        stem = os.path.splitext(res.filename)[0]
        if crop_pil is not None:
            crop_pil.save(os.path.join(debug_dir, f"{stem}.crop.jpg"), quality=92)
        with open(os.path.join(debug_dir, f"{stem}.json"), "w", encoding="utf-8") as f:
            json.dump(
                {"result": asdict(res), "raw_locate": raw_locate, "raw_read": raw_read},
                f,
                ensure_ascii=False,
                indent=2,
            )
    return res
