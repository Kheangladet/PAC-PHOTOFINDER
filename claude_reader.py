"""PAC plate reader using Claude vision.

Flow per photo:
  1. Load the ORIGINAL file (EXIF-rotated), never a thumbnail.
  2. Ask Claude where the chest name plate is (bounding box, 0-1000 scale).
  3. Crop that box from the ORIGINAL at full resolution, upscale, light sharpen.
  4. Ask Claude to read the plate crop (structured result via tool use).
  5. In code: Khmer numerals -> 0-9, Unicode NFC, strip zero-width chars,
     validate the ID against ID_PATTERN, decide a status.

Statuses: "Read", "Needs review", "Failed". Nothing is ever auto-confirmed.
Set ANTHROPIC_API_KEY in the environment or in a .env file next to this file.
"""
import base64
import io
import json
import os
import re
import time
import unicodedata
from dataclasses import dataclass, asdict

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

try:  # optional: load .env if python-dotenv is installed
    from dotenv import load_dotenv

    load_dotenv()
except Exception:
    pass

MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
# Real PAC plate IDs (observed on chest plates: 5-10 digits such as 96653 / 101144, or PAC + digits).
ID_PATTERN = os.environ.get("PAC_ID_PATTERN", r"^(?:\d{5,10}|PAC\d{3,8})$")

MAX_SEND_SIDE = 1568          # larger images are downscaled by the API anyway
PLATE_PADDING = 0.25          # padding around the located plate
PLATE_UPSCALE = 3             # upscale factor for the plate crop
FALLBACK_BOX = [400, 0, 1000, 1000]   # lower 60% of the photo [ymin,xmin,ymax,xmax]

KHMER_DIGITS = str.maketrans("០១២៣៤៥៦៧៨៩", "0123456789")
ZERO_WIDTH = {ord(c): None for c in "\u200b\u200c\u200d\u2060\ufeff"}

LOCATE_TOOL = {
    "name": "report_plate_location",
    "description": "Report where the chest name plate is in the photo.",
    "input_schema": {
        "type": "object",
        "properties": {
            "found": {"type": "boolean"},
            "box_2d": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "[ymin, xmin, ymax, xmax] on a 0-1000 scale",
            },
        },
        "required": ["found"],
    },
}

READ_TOOL = {
    "name": "report_plate",
    "description": "Report the text printed on the name plate exactly as it appears.",
    "input_schema": {
        "type": "object",
        "properties": {
            "id_raw": {"type": "string", "description": "ID exactly as printed (may use Khmer numerals)"},
            "name_khmer": {"type": "string"},
            "name_latin": {"type": "string"},
            "rank": {"type": "string"},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            "unreadable_parts": {"type": "string"},
        },
        "required": ["id_raw", "name_khmer", "name_latin", "confidence"],
    },
}

LOCATE_PROMPT = (
    "This is a portrait of a police officer in uniform. Find the small rectangular "
    "name plate or name tag on the uniform chest. Report whether it is found and its "
    "bounding box as [ymin, xmin, ymax, xmax] on a 0-1000 scale."
)

READ_PROMPT = (
    "This is a Khmer police name plate with an ID and a name. The text may be Khmer "
    "Unicode (subscript consonants, vowel signs, diacritics, Khmer numerals ០-៩), "
    "Latin letters, or both. Read every character exactly as printed. Do not "
    "translate, transliterate or correct anything. Use '?' for any character you "
    "cannot read. If the plate is not readable, return empty strings, confidence "
    "'low', and explain in unreadable_parts."
)


# ---------- text helpers ----------
def normalize_text(s):
    s = unicodedata.normalize("NFC", s or "").translate(ZERO_WIDTH)
    return re.sub(r"\s+", " ", s).strip()


def id_to_arabic(raw):
    s = normalize_text(raw).translate(KHMER_DIGITS)
    return re.sub(r"[\s\-_.]", "", s).upper()


def valid_id(id_arabic, pattern=None):
    return bool(id_arabic) and re.match(pattern or ID_PATTERN, id_arabic) is not None


# ---------- image helpers ----------
def load_original(path):
    img = Image.open(path)
    img = ImageOps.exif_transpose(img)
    return img.convert("RGB")


def to_jpeg_b64(img, max_side=MAX_SEND_SIDE, quality=92):
    w, h = img.size
    scale = min(1.0, max_side / max(w, h))
    if scale < 1.0:
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode()


def valid_box(box):
    return (
        isinstance(box, (list, tuple))
        and len(box) == 4
        and all(isinstance(v, (int, float)) for v in box)
        and box[2] > box[0]
        and box[3] > box[1]
    )


def crop_box(img, box, padding=PLATE_PADDING):
    """Crop a 0-1000 [ymin,xmin,ymax,xmax] box from the ORIGINAL image."""
    w, h = img.size
    ymin, xmin, ymax, xmax = [max(0, min(1000, float(v))) for v in box]
    x0, x1 = xmin / 1000 * w, xmax / 1000 * w
    y0, y1 = ymin / 1000 * h, ymax / 1000 * h
    pw, ph = (x1 - x0) * padding, (y1 - y0) * padding
    x0, x1 = max(0, x0 - pw), min(w, x1 + pw)
    y0, y1 = max(0, y0 - ph), min(h, y1 + ph)
    return img.crop((int(x0), int(y0), int(x1), int(y1)))


def prepare_crop(crop):
    """Upscale (capped so the API does not downscale it again) and sharpen lightly."""
    w, h = crop.size
    scale = max(1.0, min(float(PLATE_UPSCALE), MAX_SEND_SIDE / max(w, h)))
    if scale > 1.0:
        crop = crop.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    crop = crop.filter(ImageFilter.UnsharpMask(radius=1.2, percent=120, threshold=2))
    return ImageEnhance.Contrast(crop).enhance(1.15)


# ---------- Claude calls ----------
def get_client():
    import anthropic  # imported here so tests do not need the package

    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("ANTHROPIC_API_KEY is not set (environment variable or .env file)")
    return anthropic.Anthropic(max_retries=4)


def _call_tool(client, img, prompt, tool):
    resp = client.messages.create(
        model=MODEL,
        max_tokens=1024,
        tools=[tool],
        tool_choice={"type": "tool", "name": tool["name"]},
        messages=[{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": to_jpeg_b64(img)}},
                {"type": "text", "text": prompt},
            ],
        }],
    )
    for block in resp.content:
        if getattr(block, "type", None) == "tool_use":
            return dict(block.input), resp.usage.input_tokens, resp.usage.output_tokens
    raise RuntimeError("Model did not return the expected structured result")


def locate_plate(client, img):
    return _call_tool(client, img, LOCATE_PROMPT, LOCATE_TOOL)


def read_plate(client, crop):
    return _call_tool(client, crop, READ_PROMPT, READ_TOOL)


# ---------- main entry ----------
@dataclass
class ReadResult:
    filename: str = ""
    status: str = "Not read yet"     # Read | Needs review | Failed
    fail_reason: str = ""
    id_raw: str = ""
    id_arabic: str = ""
    name_khmer: str = ""
    name_latin: str = ""
    rank: str = ""
    confidence: str = ""
    unreadable_parts: str = ""
    plate_source: str = ""           # located | fallback_lower_60pct
    plate_box: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0


def decide_status(res):
    """Fill res.status / res.fail_reason from the parsed fields. Never 'Confirmed'."""
    reasons = []
    if not res.id_arabic:
        reasons.append("no ID read")
    elif "?" in res.id_arabic:
        reasons.append("ID has unreadable characters")
    elif not valid_id(res.id_arabic):
        reasons.append(f"ID '{res.id_arabic}' does not match pattern {ID_PATTERN}")
    if not (res.name_khmer or res.name_latin):
        reasons.append("no name read")
    if "?" in (res.name_khmer + res.name_latin):
        reasons.append("name has unreadable characters")
    if res.confidence == "low":
        reasons.append("model confidence is low")
    if reasons:
        res.status, res.fail_reason = "Needs review", "; ".join(reasons)
    else:
        res.status, res.fail_reason = "Read", ""


def process_photo(path, client=None, debug_dir=None):
    """Read one photo. Never raises: errors become status 'Failed' with the reason."""
    t0 = time.time()
    res = ReadResult(filename=os.path.basename(path))
    raw_locate = raw_read = None
    crop_img = None
    try:
        img = load_original(path)
        client = client or get_client()

        raw_locate, i1, o1 = locate_plate(client, img)
        box = raw_locate.get("box_2d")
        if raw_locate.get("found") and valid_box(box):
            res.plate_source = "located"
        else:
            box, res.plate_source = FALLBACK_BOX, "fallback_lower_60pct"
        res.plate_box = json.dumps(box)

        crop_img = prepare_crop(crop_box(img, box))
        raw_read, i2, o2 = read_plate(client, crop_img)
        res.input_tokens, res.output_tokens = i1 + i2, o1 + o2

        res.id_raw = normalize_text(raw_read.get("id_raw"))
        res.id_arabic = id_to_arabic(raw_read.get("id_raw"))
        res.name_khmer = normalize_text(raw_read.get("name_khmer"))
        res.name_latin = normalize_text(raw_read.get("name_latin"))
        res.rank = normalize_text(raw_read.get("rank"))
        res.confidence = raw_read.get("confidence", "")
        res.unreadable_parts = normalize_text(raw_read.get("unreadable_parts"))
        decide_status(res)
    except Exception as e:  # shown on the photo, never silent
        res.status, res.fail_reason = "Failed", f"{type(e).__name__}: {e}"
        print(f"[ERROR] {res.filename}: {res.fail_reason}")
    res.seconds = round(time.time() - t0, 2)

    if debug_dir:
        os.makedirs(debug_dir, exist_ok=True)
        stem = os.path.splitext(res.filename)[0]
        if crop_img is not None:
            crop_img.save(os.path.join(debug_dir, f"{stem}.crop.jpg"), quality=92)
        with open(os.path.join(debug_dir, f"{stem}.json"), "w", encoding="utf-8") as f:
            json.dump({"result": asdict(res), "raw_locate": raw_locate, "raw_read": raw_read},
                      f, ensure_ascii=False, indent=2)
    return res
