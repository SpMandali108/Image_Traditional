"""
website/general/catalogue_manager.py
Backend service for admin-managed Fancy Dress catalogue categories and photos.

Responsibilities:
1. Category creation from JPEG/PNG -> compressed 512x512 RGBA PNG icon matching current system icons.
2. Photo upload (single or batch) -> WebP format strictly <= 40 KB (40,960 bytes) at highest visual quality.
3. Dual persistence:
   - Writes real files to website/static/Icons/ and website/static/Products/Fancy/<folder>/
     so existing pipelines and local git workflows find them naturally.
   - Stores compressed image bytes + metadata in MongoDB (fancy_catalogue_categories,
     fancy_catalogue_photos) so uploads survive ephemeral container restarts (e.g. Render).
4. Pipeline handoff:
   - Never auto-generates descriptions on upload; marks new categories and photos with
     pipeline_status="pending" and exposes a clean listing helper for downstream pipelines.
"""

import base64
import hashlib
import io
import json
import os
import re
import threading
import time
from collections import deque
from datetime import datetime
import requests
from bson.binary import Binary
from PIL import Image, ImageOps
from werkzeug.utils import secure_filename


# Guard against decompression-bomb images (allows up to ~40 MP photos)
Image.MAX_IMAGE_PIXELS = 40_000_000

CATEGORIES_COLLECTION = "fancy_catalogue_categories"
PHOTOS_COLLECTION = "fancy_catalogue_photos"
CATALOGUE_ORDER_DOC_ID = "fancy_catalogue_order"
CATALOGUE_OVERRIDES_DOC_ID = "fancy_catalogue_overrides"
CATALOGUE_PHOTO_ORDERS_DOC_ID = "fancy_catalogue_photo_orders"

# ── Thread-safe in-memory caches (matching fbooking_service.py pattern) ──
# Eliminates remote MongoDB Atlas round-trips & N+1 queries on catalogue loads.
_CACHE_LOCK = threading.Lock()
_DESC_FILE_LOCK = threading.Lock()
_CATEGORIES_CACHE = {"ts": 0.0, "docs": None}
_ORDER_CACHE = {"ts": 0.0, "order": None}
_OVERRIDES_CACHE = {"ts": 0.0, "data": None}
_PHOTO_ORDERS_CACHE = {"ts": 0.0, "orders": None}
_PHOTOS_INDEX_CACHE = {"ts": 0.0, "by_folder": None}
_DISK_FILES_CACHE = {}  # folder -> {"ts": float, "files": set}
_DESCRIPTIONS_CACHE = {"mtime": None, "path": None, "data": {}}

# Active Gemini vision models tried in priority order (no extra SDK required; uses requests REST API)
DESCRIPTION_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-flash-latest",
)

_CATEGORIES_TTL_SECONDS = 120.0
_ORDER_TTL_SECONDS = 120.0
_OVERRIDES_TTL_SECONDS = 120.0
_PHOTO_ORDERS_TTL_SECONDS = 120.0
_PHOTOS_INDEX_TTL_SECONDS = 120.0
_DISK_FILES_TTL_SECONDS = 60.0

ICON_SIZE = 512
ICON_PADDING_RATIO = 0.04  # ~20px margin on 512x512 canvas so icons breathe inside the gold ring
ICON_QUANTIZE_THRESHOLD_BYTES = 180 * 1024  # compress large photographic PNGs further

MAX_PHOTO_WEBP_BYTES = 40 * 1024  # 40 KB exact cap
MAX_UPLOAD_BYTES = 16 * 1024 * 1024  # 16 MB per raw uploaded file (matches Flask MAX_CONTENT_LENGTH)

ALLOWED_ICON_EXTS = {".png", ".jpg", ".jpeg"}
ALLOWED_ICON_FORMATS = {"PNG", "JPEG"}

ALLOWED_PHOTO_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
ALLOWED_PHOTO_FORMATS = {"PNG", "JPEG", "WEBP"}

ALLOWED_TAGS = {"divine", "nature", "culture", "fun"}

VALID_CATEGORY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 &'\-]{0,39}$")
VALID_IMAGE_EXT_TUPLE = (".png", ".jpg", ".jpeg", ".webp")


def _get_db():
    from website.general.db import db
    return db


def sanitize_category_name(raw_name):
    """Validates and normalizes a category display name."""
    if not isinstance(raw_name, str):
        return None, "Category name must be text."
    cleaned = re.sub(r"\s+", " ", raw_name).strip()
    if not cleaned:
        return None, "Category name is required."
    if len(cleaned) > 40:
        return None, "Category name must be 40 characters or fewer."
    if not VALID_CATEGORY_NAME_RE.match(cleaned):
        return None, "Category name may only contain letters, numbers, spaces, hyphens, apostrophes, and '&'."
    return cleaned, None


def category_to_folder(category_name):
    """Maps a category display name to a safe disk folder name matching current conventions."""
    folder = re.sub(r"[^A-Za-z0-9]+", "_", str(category_name or "")).strip("_")
    folder = secure_filename(folder)
    return folder


def category_to_icon_filename(folder):
    """Produces a clean, deterministic, Linux-safe PNG icon filename."""
    safe = secure_filename(str(folder or "")).strip("._")
    return f"{safe}.png"


def sanitize_photo_stem(raw_name):
    """Sanitizes a photo filename stem while preserving readable costume names."""
    if not raw_name:
        return "Costume"
    stem = os.path.splitext(str(raw_name))[0]
    # Remove any directory components
    stem = os.path.basename(stem)
    stem = stem.replace("/", "_").replace("\\", "_")
    stem = re.sub(r"[^A-Za-z0-9 _\-]+", "", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" .-_")
    if len(stem) > 64:
        stem = stem[:64].strip(" .-_")
    return stem or "Costume"


def display_name_from_filename(filename):
    """Matches existing catalogue display naming convention in groutes.py."""
    stem = os.path.splitext(filename)[0]
    clean = stem.replace("_", " ").replace("-", " ")
    clean = re.sub(r"[^a-zA-Z ]", "", clean)
    clean = re.sub(r"\s+", " ", clean).strip().title()
    return clean or stem


def _validate_raw_image_bytes(file_bytes, allowed_formats):
    """Opens, verifies format, normalizes EXIF orientation, and returns a PIL Image."""
    if not file_bytes:
        raise ValueError("Uploaded file is empty.")
    if len(file_bytes) > MAX_UPLOAD_BYTES:
        raise ValueError("File exceeds maximum allowed size of 16 MB.")
    try:
        with Image.open(io.BytesIO(file_bytes)) as probe:
            img_format = (probe.format or "").upper()
            if img_format not in allowed_formats:
                allowed_list = ", ".join(sorted(allowed_formats))
                raise ValueError(f"Unsupported image format '{img_format or 'unknown'}'. Allowed: {allowed_list}.")
            probe.verify()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Invalid or corrupted image file: {exc}") from exc

    img = Image.open(io.BytesIO(file_bytes))
    img = ImageOps.exif_transpose(img)
    img.load()
    return img


def _has_real_transparency(rgba_img):
    """Returns True if an RGBA image contains meaningfully transparent pixels."""
    alpha = rgba_img.getchannel("A")
    extrema = alpha.getextrema()
    return extrema[0] < 245


def _remove_edge_background(rgba_img, tolerance=32):
    """
    Flood-fills exterior pixels matching the corner colors and makes them transparent.
    Only touches pixels connected to the outer border, protecting interior whites/colors.
    """
    img = rgba_img.copy()
    w, h = img.size
    px = img.load()

    corners = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    seed_colors = []
    for cx, cy in corners:
        r, g, b, a = px[cx, cy]
        if a > 200:
            seed_colors.append((r, g, b))
    if not seed_colors:
        return img

    # Pick dominant corner color (simple majority / first bright match)
    ref = seed_colors[0]
    visited = bytearray(w * h)
    q = deque()

    def matches(r, g, b):
        return (
            abs(r - ref[0]) <= tolerance
            and abs(g - ref[1]) <= tolerance
            and abs(b - ref[2]) <= tolerance
        )

    for cx, cy in corners:
        r, g, b, a = px[cx, cy]
        if matches(r, g, b):
            idx = cy * w + cx
            if not visited[idx]:
                visited[idx] = 1
                q.append((cx, cy))

    while q:
        x, y = q.popleft()
        r, g, b, a = px[x, y]
        px[x, y] = (r, g, b, 0)
        for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if 0 <= nx < w and 0 <= ny < h:
                idx = ny * w + nx
                if not visited[idx]:
                    nr, ng, nb, na = px[nx, ny]
                    if na > 0 and matches(nr, ng, nb):
                        visited[idx] = 1
                        q.append((nx, ny))
    return img


def process_category_icon(file_bytes, remove_bg=False):
    """
    Converts JPEG or PNG upload into a properly compressed 512x512 RGBA PNG icon
    matching the exact format of existing icons in website/static/Icons/.

    Returns: (png_bytes: bytes, meta: dict)
    """
    raw_img = _validate_raw_image_bytes(file_bytes, ALLOWED_ICON_FORMATS)
    original_size = len(file_bytes)
    original_format = (raw_img.format or "IMAGE").upper()

    rgba = raw_img.convert("RGBA")

    if remove_bg and not _has_real_transparency(rgba):
        rgba = _remove_edge_background(rgba, tolerance=34)

    # Crop tight around non-transparent bounding box if transparency exists
    if _has_real_transparency(rgba):
        bbox = rgba.getchannel("A").getbbox()
        if bbox:
            rgba = rgba.crop(bbox)

    # Fit cleanly inside 512x512 transparent square canvas with subtle breathing padding
    inner_max = max(1, int(round(ICON_SIZE * (1.0 - 2.0 * ICON_PADDING_RATIO))))
    w, h = rgba.size
    if w > 0 and h > 0:
        scale = min(inner_max / w, inner_max / h)
        new_w = max(1, min(inner_max, int(round(w * scale))))
        new_h = max(1, min(inner_max, int(round(h * scale))))
        if (new_w, new_h) != (w, h):
            rgba = rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
    offset_x = (ICON_SIZE - rgba.width) // 2
    offset_y = (ICON_SIZE - rgba.height) // 2
    canvas.paste(rgba, (offset_x, offset_y), rgba)

    # 1. Try lossless optimized RGBA PNG first
    lossless_buf = io.BytesIO()
    canvas.save(lossless_buf, format="PNG", optimize=True, compress_level=9)
    best_bytes = lossless_buf.getvalue()
    compression_method = "lossless-rgba-png"

    # 2. If still bulky (common for photographic JPEGs converted to PNG),
    # apply adaptive 256-color palette quantization with full alpha support.
    if len(best_bytes) > ICON_QUANTIZE_THRESHOLD_BYTES:
        quantized = canvas.quantize(
            colors=256,
            method=Image.Quantize.FASTOCTREE,
            dither=Image.Dither.FLOYDSTEINBERG,
        )
        quant_buf = io.BytesIO()
        quantized.save(quant_buf, format="PNG", optimize=True, compress_level=9)
        quant_bytes = quant_buf.getvalue()
        if len(quant_bytes) < len(best_bytes):
            best_bytes = quant_bytes
            compression_method = "quantized-256-png"

    meta = {
        "width": ICON_SIZE,
        "height": ICON_SIZE,
        "mode": "RGBA",
        "format": "PNG",
        "original_format": original_format,
        "original_size_bytes": original_size,
        "size_bytes": len(best_bytes),
        "compression_method": compression_method,
        "background_removed": bool(remove_bg),
    }
    return best_bytes, meta


def _to_rgb_for_webp(img):
    """Converts image cleanly to RGB (compositing alpha over white, matching existing catalogue photos)."""
    if img.mode == "RGB":
        return img
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    return img.convert("RGB")


def _encode_webp(rgb_img, quality):
    buf = io.BytesIO()
    rgb_img.save(buf, format="WEBP", quality=int(quality), method=6)
    return buf.getvalue()


def process_catalogue_photo(file_bytes, target_max_bytes=MAX_PHOTO_WEBP_BYTES):
    """
    Converts an uploaded JPEG/PNG/WebP costume photo into WebP strictly <= 40 KB
    (40,960 bytes) while maximizing resolution and visual quality.

    Strategy:
      - Normalize EXIF orientation and convert to RGB.
      - Walk down a max-dimension ladder starting at 1280 px (or original size if smaller).
      - At each dimension, binary-search WebP quality (method=6) in [25, 86] to pick
        the highest quality that fits within target_max_bytes.

    Returns: (webp_bytes: bytes, meta: dict)
    """
    raw_img = _validate_raw_image_bytes(file_bytes, ALLOWED_PHOTO_FORMATS)
    original_size = len(file_bytes)
    original_format = (raw_img.format or "IMAGE").upper()
    rgb = _to_rgb_for_webp(raw_img)
    orig_w, orig_h = rgb.size
    orig_max_dim = max(orig_w, orig_h)

    dim_ladder = [1280, 1080, 960, 840, 720, 600, 512, 420, 360, 280, 220]
    candidates = []
    if orig_max_dim <= dim_ladder[0]:
        candidates.append(orig_max_dim)
    for d in dim_ladder:
        if d < orig_max_dim:
            candidates.append(d)
    if not candidates:
        candidates = [dim_ladder[0]]

    best_bytes = None
    best_quality = None
    best_size = None

    for max_dim in candidates:
        if orig_max_dim > max_dim:
            scale = max_dim / orig_max_dim
            new_w = max(1, int(round(orig_w * scale)))
            new_h = max(1, int(round(orig_h * scale)))
            resized = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)
        else:
            resized = rgb

        # Quick check at minimum acceptable quality for this resolution
        min_q, max_q = 25, 86
        low_bytes = _encode_webp(resized, min_q)
        if len(low_bytes) > target_max_bytes:
            # Keep smallest seen so far as absolute fallback
            if best_bytes is None or len(low_bytes) < len(best_bytes):
                best_bytes = low_bytes
                best_quality = min_q
                best_size = resized.size
            continue

        # Binary search highest quality fitting under target_max_bytes
        fit_bytes = low_bytes
        fit_q = min_q
        lo, hi = min_q + 1, max_q
        while lo <= hi:
            mid = (lo + hi) // 2
            encoded = _encode_webp(resized, mid)
            if len(encoded) <= target_max_bytes:
                fit_bytes = encoded
                fit_q = mid
                lo = mid + 1
            else:
                hi = mid - 1

        best_bytes = fit_bytes
        best_quality = fit_q
        best_size = resized.size
        break

    # Final safety clamp if an unusually noisy image is still over cap at 220px/q=25
    if best_bytes and len(best_bytes) > target_max_bytes:
        resized = rgb.copy()
        for q in (20, 15, 10, 5):
            resized.thumbnail((220, 220), Image.Resampling.LANCZOS)
            encoded = _encode_webp(resized, q)
            if len(encoded) < len(best_bytes):
                best_bytes = encoded
                best_quality = q
                best_size = resized.size
            if len(encoded) <= target_max_bytes:
                break

    meta = {
        "width": best_size[0] if best_size else orig_w,
        "height": best_size[1] if best_size else orig_h,
        "original_width": orig_w,
        "original_height": orig_h,
        "original_format": original_format,
        "original_size_bytes": original_size,
        "size_bytes": len(best_bytes),
        "quality": best_quality,
        "format": "WEBP",
        "target_max_bytes": target_max_bytes,
        "within_target": len(best_bytes) <= target_max_bytes,
    }
    return best_bytes, meta


def _safe_write_bytes(target_path, data):
    """Writes bytes atomically to disk if directory is writable."""
    os.makedirs(os.path.dirname(target_path), exist_ok=True)
    tmp_path = f"{target_path}.tmp"
    with open(tmp_path, "wb") as fh:
        fh.write(data)
    os.replace(tmp_path, target_path)


def invalidate_catalogue_cache(categories=False, order=False, overrides=False, photo_orders=False, photos=False, folder=None, descriptions=False):
    """Invalidates in-memory catalogue caches immediately after any admin mutation."""
    with _CACHE_LOCK:
        if categories:
            _CATEGORIES_CACHE["ts"] = 0.0
            _CATEGORIES_CACHE["docs"] = None
        if order:
            _ORDER_CACHE["ts"] = 0.0
            _ORDER_CACHE["order"] = None
        if overrides:
            _OVERRIDES_CACHE["ts"] = 0.0
            _OVERRIDES_CACHE["data"] = None
        if photo_orders:
            _PHOTO_ORDERS_CACHE["ts"] = 0.0
            _PHOTO_ORDERS_CACHE["orders"] = None
        if photos:
            _PHOTOS_INDEX_CACHE["ts"] = 0.0
            _PHOTOS_INDEX_CACHE["by_folder"] = None
            if folder:
                _DISK_FILES_CACHE.pop(folder, None)
            else:
                _DISK_FILES_CACHE.clear()
        if descriptions:
            _DESCRIPTIONS_CACHE["mtime"] = None


def get_cached_photo_orders():
    """Returns dict {folder: [filename, ...]} from MongoDB, cached in memory."""
    now = time.monotonic()
    with _CACHE_LOCK:
        if _PHOTO_ORDERS_CACHE["orders"] is not None and (now - _PHOTO_ORDERS_CACHE["ts"]) < _PHOTO_ORDERS_TTL_SECONDS:
            return _PHOTO_ORDERS_CACHE["orders"]

    orders = {}
    try:
        db = _get_db()
        doc = db["admin_preferences"].find_one({"_id": CATALOGUE_PHOTO_ORDERS_DOC_ID}, {"orders": 1})
        if isinstance(doc, dict) and isinstance(doc.get("orders"), dict):
            orders = {
                str(k): list(v)
                for k, v in doc["orders"].items()
                if isinstance(v, list)
            }
    except Exception:
        with _CACHE_LOCK:
            if _PHOTO_ORDERS_CACHE["orders"] is not None:
                return _PHOTO_ORDERS_CACHE["orders"]
        return {}

    with _CACHE_LOCK:
        _PHOTO_ORDERS_CACHE["ts"] = now
        _PHOTO_ORDERS_CACHE["orders"] = orders
    return orders


def _save_photo_orders(orders_map):
    db = _get_db()
    db["admin_preferences"].update_one(
        {"_id": CATALOGUE_PHOTO_ORDERS_DOC_ID},
        {"$set": {"orders": orders_map, "updated_at": datetime.utcnow()}},
        upsert=True,
    )
    invalidate_catalogue_cache(photo_orders=True)


def _sync_photo_order_on_folder_change(old_folder, new_folder=None):
    """Moves or removes a folder's saved photo order when the category is renamed or deleted."""
    try:
        orders = dict(get_cached_photo_orders())
        if old_folder not in orders:
            return
        if new_folder:
            orders[new_folder] = orders.pop(old_folder)
        else:
            orders.pop(old_folder, None)
        _save_photo_orders(orders)
    except Exception:
        pass


def _sync_photo_order_on_file_change(folder, old_filename, new_filename=None):
    """Renames or removes a filename inside a folder's saved photo order."""
    try:
        orders = dict(get_cached_photo_orders())
        cur = orders.get(folder)
        if not cur or old_filename not in cur:
            return
        if new_filename:
            updated = []
            seen = set()
            for item in cur:
                mapped = new_filename if item == old_filename else item
                if mapped not in seen:
                    seen.add(mapped)
                    updated.append(mapped)
            orders[folder] = updated
        else:
            orders[folder] = [item for item in cur if item != old_filename]
        _save_photo_orders(orders)
    except Exception:
        pass


def save_fancy_photo_order(raw_category, raw_order, static_root=None, default_icon_map=None):
    """Saves admin-defined display order of photos inside a specific category."""
    default_icon_map = default_icon_map or {}
    if not isinstance(raw_order, list) or not raw_order:
        return False, {"error": "Order must be a non-empty list of photo filenames."}, 400

    cat_info = resolve_category_info(raw_category, default_icon_map)
    folder = cat_info["folder"] if cat_info else secure_filename(str(raw_category or "").strip())
    if not folder:
        return False, {"error": "Invalid category."}, 400

    current_photos = get_category_photos(folder, static_root)
    valid_files = [p["file"] for p in current_photos]
    valid_set = set(valid_files)
    if not valid_set:
        return False, {"error": "No photos found in this category to reorder."}, 404

    cleaned = []
    seen = set()
    invalid = []
    for item in raw_order:
        if not isinstance(item, str) or item not in valid_set:
            invalid.append(str(item))
            continue
        if item not in seen:
            seen.add(item)
            cleaned.append(item)

    if invalid:
        return False, {"error": f"Unknown photo filename(s): {', '.join(invalid[:5])}"}, 400

    # Append any photos omitted from payload so none are ever lost
    for fname in valid_files:
        if fname not in seen:
            cleaned.append(fname)

    try:
        orders = dict(get_cached_photo_orders())
        orders[folder] = cleaned
        _save_photo_orders(orders)
    except Exception as exc:
        return False, {"error": f"Failed to save photo order: {exc}"}, 500

    return True, {
        "success": True,
        "folder": folder,
        "order": cleaned,
        "message": "Photo order saved and live for all visitors.",
    }, 200


def reset_fancy_photo_order(raw_category, static_root=None, default_icon_map=None):
    """Resets a category's photo order back to alphabetical default."""
    default_icon_map = default_icon_map or {}
    cat_info = resolve_category_info(raw_category, default_icon_map)
    folder = cat_info["folder"] if cat_info else secure_filename(str(raw_category or "").strip())
    if not folder:
        return False, {"error": "Invalid category."}, 400

    try:
        orders = dict(get_cached_photo_orders())
        if folder in orders:
            orders.pop(folder, None)
            _save_photo_orders(orders)
    except Exception as exc:
        return False, {"error": f"Failed to reset photo order: {exc}"}, 500

    default_order = [p["file"] for p in get_category_photos(folder, static_root)]
    return True, {
        "success": True,
        "folder": folder,
        "order": default_order,
        "message": "Photo order reset to default.",
    }, 200


def _empty_overrides():
    return {
        "hidden_defaults": [],
        "renamed_defaults": {},
        "deleted_photos": [],
    }


def get_cached_overrides():
    """Returns built-in category/photo overrides & tombstones from MongoDB, cached in memory."""
    now = time.monotonic()
    with _CACHE_LOCK:
        if _OVERRIDES_CACHE["data"] is not None and (now - _OVERRIDES_CACHE["ts"]) < _OVERRIDES_TTL_SECONDS:
            return _OVERRIDES_CACHE["data"]

    data = _empty_overrides()
    try:
        db = _get_db()
        doc = db["admin_preferences"].find_one({"_id": CATALOGUE_OVERRIDES_DOC_ID})
        if isinstance(doc, dict):
            data["hidden_defaults"] = list(doc.get("hidden_defaults") or [])
            data["renamed_defaults"] = dict(doc.get("renamed_defaults") or {})
            data["deleted_photos"] = list(doc.get("deleted_photos") or [])
    except Exception:
        with _CACHE_LOCK:
            if _OVERRIDES_CACHE["data"] is not None:
                return _OVERRIDES_CACHE["data"]
        return data

    with _CACHE_LOCK:
        _OVERRIDES_CACHE["ts"] = now
        _OVERRIDES_CACHE["data"] = data
    return data


def _save_overrides(overrides_dict):
    db = _get_db()
    db["admin_preferences"].update_one(
        {"_id": CATALOGUE_OVERRIDES_DOC_ID},
        {
            "$set": {
                "hidden_defaults": list(dict.fromkeys(overrides_dict.get("hidden_defaults") or [])),
                "renamed_defaults": dict(overrides_dict.get("renamed_defaults") or {}),
                "deleted_photos": list(dict.fromkeys(overrides_dict.get("deleted_photos") or [])),
                "updated_at": datetime.utcnow(),
            }
        },
        upsert=True,
    )
    invalidate_catalogue_cache(overrides=True)


def _update_descriptions_json(static_root, mutate_fn):
    """Safely reads, mutates, and atomically writes static/fancy_descriptions.json."""
    if not static_root:
        return
    desc_path = os.path.join(static_root, "fancy_descriptions.json")
    with _DESC_FILE_LOCK:
        data = {}
        if os.path.exists(desc_path):
            try:
                with open(desc_path, "r", encoding="utf-8") as fh:
                    parsed = json.load(fh)
                    if isinstance(parsed, dict):
                        data = parsed
            except Exception:
                data = {}

        changed = mutate_fn(data)
        if changed:
            try:
                sorted_data = dict(sorted(data.items(), key=lambda kv: kv[0].lower()))
                encoded = json.dumps(sorted_data, indent=4, ensure_ascii=False).encode("utf-8")
                _safe_write_bytes(desc_path, encoded)
            except OSError:
                pass
            invalidate_catalogue_cache(descriptions=True)


def _safe_child_path(base_dir, name):
    """Returns absolute child path if strictly inside base_dir, else None."""
    if not base_dir or not name or "/" in name or "\\" in name or ".." in name:
        return None
    root = os.path.abspath(base_dir)
    candidate = os.path.abspath(os.path.join(root, os.path.basename(name)))
    if not candidate.startswith(root + os.sep):
        return None
    return candidate


def _safe_remove_file(path):
    try:
        if path and os.path.isfile(path):
            os.remove(path)
            return True
    except OSError:
        pass
    return False


def _replace_in_saved_order(old_name, new_name=None):
    """Replaces or removes a category name inside admin_preferences saved order if present."""
    try:
        db = _get_db()
        doc = db["admin_preferences"].find_one({"_id": CATALOGUE_ORDER_DOC_ID}, {"order": 1})
        if not doc or not isinstance(doc.get("order"), list):
            return
        order = list(doc["order"])
        if old_name not in order:
            return
        if new_name:
            new_order = []
            seen = set()
            for item in order:
                mapped = new_name if item == old_name else item
                if mapped not in seen:
                    seen.add(mapped)
                    new_order.append(mapped)
        else:
            new_order = [item for item in order if item != old_name]
        db["admin_preferences"].update_one(
            {"_id": CATALOGUE_ORDER_DOC_ID},
            {"$set": {"order": new_order, "updated_at": datetime.utcnow()}},
        )
        invalidate_catalogue_cache(order=True)
    except Exception:
        pass


def get_cached_descriptions(static_root):
    """Loads fancy_descriptions.json once and re-parses only when file mtime changes."""
    if not static_root:
        return {}
    desc_path = os.path.join(static_root, "fancy_descriptions.json")
    try:
        mtime = os.path.getmtime(desc_path) if os.path.exists(desc_path) else -1
    except OSError:
        mtime = -1

    with _CACHE_LOCK:
        if (
            _DESCRIPTIONS_CACHE["path"] == desc_path
            and _DESCRIPTIONS_CACHE["mtime"] == mtime
        ):
            return _DESCRIPTIONS_CACHE["data"]

    data = {}
    if mtime != -1:
        try:
            with open(desc_path, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
                if isinstance(parsed, dict):
                    data = parsed
        except Exception:
            data = {}

    with _CACHE_LOCK:
        _DESCRIPTIONS_CACHE["path"] = desc_path
        _DESCRIPTIONS_CACHE["mtime"] = mtime
        _DESCRIPTIONS_CACHE["data"] = data
    return data


def get_cached_saved_order():
    """Returns admin-saved category order from MongoDB, cached in memory."""
    now = time.monotonic()
    with _CACHE_LOCK:
        if _ORDER_CACHE["order"] is not None and (now - _ORDER_CACHE["ts"]) < _ORDER_TTL_SECONDS:
            return list(_ORDER_CACHE["order"])

    saved_order = []
    try:
        db = _get_db()
        doc = db["admin_preferences"].find_one({"_id": CATALOGUE_ORDER_DOC_ID}, {"order": 1})
        if doc and isinstance(doc.get("order"), list):
            saved_order = doc["order"]
    except Exception:
        with _CACHE_LOCK:
            if _ORDER_CACHE["order"] is not None:
                return list(_ORDER_CACHE["order"])
        return []

    with _CACHE_LOCK:
        _ORDER_CACHE["ts"] = now
        _ORDER_CACHE["order"] = list(saved_order)
    return list(saved_order)


def get_dynamic_categories():
    """Returns all admin-created categories from MongoDB (without raw image bytes), cached in memory."""
    now = time.monotonic()
    with _CACHE_LOCK:
        if _CATEGORIES_CACHE["docs"] is not None and (now - _CATEGORIES_CACHE["ts"]) < _CATEGORIES_TTL_SECONDS:
            return list(_CATEGORIES_CACHE["docs"])

    try:
        db = _get_db()
        docs = list(
            db[CATEGORIES_COLLECTION]
            .find(
                {},
                {
                    "icon_bytes": 0,
                },
            )
            .sort("created_at", 1)
        )
    except Exception:
        with _CACHE_LOCK:
            if _CATEGORIES_CACHE["docs"] is not None:
                return list(_CATEGORIES_CACHE["docs"])
        return []

    with _CACHE_LOCK:
        _CATEGORIES_CACHE["ts"] = now
        _CATEGORIES_CACHE["docs"] = docs
    return list(docs)


def get_all_photos_index():
    """
    Fetches ALL dynamic photo metadata (excluding image_bytes) grouped by folder
    in a single MongoDB query, cached in memory to prevent N+1 queries.
    Returns: dict {folder: {filename: doc}}
    """
    now = time.monotonic()
    with _CACHE_LOCK:
        if (
            _PHOTOS_INDEX_CACHE["by_folder"] is not None
            and (now - _PHOTOS_INDEX_CACHE["ts"]) < _PHOTOS_INDEX_TTL_SECONDS
        ):
            return _PHOTOS_INDEX_CACHE["by_folder"]

    by_folder = {}
    try:
        db = _get_db()
        for doc in db[PHOTOS_COLLECTION].find({}, {"image_bytes": 0}):
            folder = doc.get("folder")
            fname = doc.get("filename")
            if folder and fname:
                by_folder.setdefault(folder, {})[fname] = doc
    except Exception:
        with _CACHE_LOCK:
            if _PHOTOS_INDEX_CACHE["by_folder"] is not None:
                return _PHOTOS_INDEX_CACHE["by_folder"]
        return {}

    with _CACHE_LOCK:
        _PHOTOS_INDEX_CACHE["ts"] = now
        _PHOTOS_INDEX_CACHE["by_folder"] = by_folder
    return by_folder


def _get_disk_files_for_folder(safe_folder, static_root):
    """Cached os.listdir() for a category folder so hot gallery pages avoid repeated directory scans."""
    if not static_root or not safe_folder:
        return set()
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _DISK_FILES_CACHE.get(safe_folder)
        if entry and (now - entry["ts"]) < _DISK_FILES_TTL_SECONDS:
            return entry["files"]

    folder_path = os.path.join(static_root, "Products", "Fancy", safe_folder)
    files = set()
    if os.path.isdir(folder_path):
        try:
            files = {
                f for f in os.listdir(folder_path)
                if f.lower().endswith(VALID_IMAGE_EXT_TUPLE)
            }
        except OSError:
            files = set()

    with _CACHE_LOCK:
        _DISK_FILES_CACHE[safe_folder] = {"ts": now, "files": files}
    return files


def get_all_fancy_categories(default_icon_map):
    """
    Merges DEFAULT_FANCY_ICON_MAP (respecting admin rename/delete/icon overrides)
    with admin-created MongoDB categories.
    Returns:
      - icon_map: dict {category_name: icon_filename}
      - meta_map: dict {category_name: {name, folder, icon_filename, icon_url, tag, is_dynamic, default_key, pipeline_status}}
    """
    overrides = get_cached_overrides()
    hidden_defaults = set(overrides.get("hidden_defaults") or [])
    renamed_defaults = overrides.get("renamed_defaults") or {}

    icon_map = {}
    meta_map = {}
    for orig_name, orig_icon in default_icon_map.items():
        if orig_name in hidden_defaults:
            continue
        ov = renamed_defaults.get(orig_name) or {}
        eff_name = str(ov.get("name") or orig_name).strip()
        eff_folder = str(ov.get("folder") or category_to_folder(orig_name)).strip()
        eff_icon = str(ov.get("icon_filename") or orig_icon).strip()
        eff_tag = ov.get("tag") or None
        uses_media_icon = bool(ov.get("uses_media_icon"))
        icon_url = f"/catalogue/media/icon/{eff_icon}" if uses_media_icon else f"/static/Icons/{eff_icon}"

        icon_map[eff_name] = eff_icon
        meta_map[eff_name] = {
            "name": eff_name,
            "folder": eff_folder,
            "icon_filename": eff_icon,
            "icon_url": icon_url,
            "tag": eff_tag,
            "is_dynamic": False,
            "default_key": orig_name,
            "pipeline_status": "done",
        }

    for doc in get_dynamic_categories():
        if doc.get("is_override"):
            continue
        name = str(doc.get("name") or "").strip()
        icon_file = str(doc.get("icon_filename") or "").strip()
        folder = str(doc.get("folder") or category_to_folder(name)).strip()
        if not name or not icon_file:
            continue
        icon_map[name] = icon_file
        meta_map[name] = {
            "name": name,
            "folder": folder,
            "icon_filename": icon_file,
            "icon_url": f"/catalogue/media/icon/{icon_file}",
            "tag": doc.get("tag") or "fun",
            "is_dynamic": True,
            "default_key": None,
            "pipeline_status": doc.get("pipeline_status") or "pending",
        }

    return icon_map, meta_map


def resolve_category_info(raw_sub, default_icon_map):
    """
    Resolves a URL/form category name or folder slug to canonical info dict or None.
    Matches case-insensitively against default categories and MongoDB dynamic categories.
    """
    if not raw_sub:
        return None
    icon_map, meta_map = get_all_fancy_categories(default_icon_map)
    raw_clean = str(raw_sub).strip()
    raw_lower = raw_clean.lower()
    raw_folder = category_to_folder(raw_clean).lower()

    for name, meta in meta_map.items():
        if name.lower() == raw_lower or meta["folder"].lower() == raw_folder:
            return meta
    return None


def create_fancy_category(raw_name, file_bytes, tag="fun", remove_bg=False, static_root=None, default_icon_map=None):
    """
    Validates inputs, converts JPEG/PNG icon to compressed 512x512 RGBA PNG,
    writes icon & folder to disk (when possible), persists in MongoDB with
    pipeline_status='pending', and appends to saved catalogue order if present.
    """
    default_icon_map = default_icon_map or {}
    clean_name, err = sanitize_category_name(raw_name)
    if err:
        return False, {"error": err}, 400

    clean_tag = str(tag or "fun").strip().lower()
    if clean_tag not in ALLOWED_TAGS:
        clean_tag = "fun"

    folder = category_to_folder(clean_name)
    if not folder:
        return False, {"error": "Could not build a valid folder name from that category name."}, 400

    existing_icon_map, existing_meta_map = get_all_fancy_categories(default_icon_map)
    for existing_name, meta in existing_meta_map.items():
        if existing_name.lower() == clean_name.lower() or meta["folder"].lower() == folder.lower():
            return False, {"error": f"Category '{existing_name}' already exists."}, 409

    icon_filename = category_to_icon_filename(folder)
    if static_root:
        existing_icons = {f.lower() for f in os.listdir(os.path.join(static_root, "Icons"))} if os.path.isdir(os.path.join(static_root, "Icons")) else set()
        # Avoid overwriting an unrelated existing static icon
        if icon_filename.lower() in existing_icons:
            icon_filename = f"cat_{folder}.png"

    try:
        png_bytes, img_meta = process_category_icon(file_bytes, remove_bg=remove_bg)
    except ValueError as exc:
        return False, {"error": str(exc)}, 400

    # Write to disk so local git workflows & pipelines immediately see the files
    disk_written = False
    if static_root:
        try:
            icon_path = os.path.join(static_root, "Icons", icon_filename)
            _safe_write_bytes(icon_path, png_bytes)
            folder_path = os.path.join(static_root, "Products", "Fancy", folder)
            os.makedirs(folder_path, exist_ok=True)
            disk_written = True
        except OSError:
            disk_written = False

    now = datetime.utcnow()
    doc = {
        "_id": folder,
        "name": clean_name,
        "folder": folder,
        "icon_filename": icon_filename,
        "icon_bytes": Binary(png_bytes),
        "icon_size_bytes": img_meta["size_bytes"],
        "icon_original_size_bytes": img_meta["original_size_bytes"],
        "icon_width": img_meta["width"],
        "icon_height": img_meta["height"],
        "icon_mode": img_meta["mode"],
        "icon_compression": img_meta["compression_method"],
        "tag": clean_tag,
        "pipeline_status": "pending",
        "created_at": now,
        "updated_at": now,
    }

    try:
        db = _get_db()
        db[CATEGORIES_COLLECTION].insert_one(doc)
        # If admin has a saved custom order, append the new category so ordering stays consistent
        order_doc = db["admin_preferences"].find_one({"_id": CATALOGUE_ORDER_DOC_ID}, {"order": 1})
        if order_doc and isinstance(order_doc.get("order"), list) and clean_name not in order_doc["order"]:
            db["admin_preferences"].update_one(
                {"_id": CATALOGUE_ORDER_DOC_ID},
                {"$push": {"order": clean_name}, "$set": {"updated_at": now}},
            )
    except Exception as exc:
        return False, {"error": f"Failed to save category in database: {exc}"}, 500

    invalidate_catalogue_cache(categories=True, order=True)

    return True, {
        "success": True,
        "category": {
            "name": clean_name,
            "folder": folder,
            "icon_filename": icon_filename,
            "icon_url": f"/catalogue/media/icon/{icon_filename}",
            "tag": clean_tag,
            "url": f"/catalogue/fancy/{folder}/",
            "pipeline_status": "pending",
            "disk_written": disk_written,
            "icon": img_meta,
        },
        "message": f"Category '{clean_name}' created with compressed {img_meta['width']}x{img_meta['height']} PNG icon ({img_meta['size_bytes'] / 1024:.1f} KB).",
    }, 201


def _pick_unique_photo_filename(stem, existing_lower_set):
    """Returns '<stem>.webp' or '<stem>_2.webp', etc., guaranteed not in existing_lower_set."""
    candidate = f"{stem}.webp"
    if candidate.lower() not in existing_lower_set:
        existing_lower_set.add(candidate.lower())
        return candidate
    idx = 2
    while True:
        candidate = f"{stem}_{idx}.webp"
        if candidate.lower() not in existing_lower_set:
            existing_lower_set.add(candidate.lower())
            return candidate
        idx += 1


def upload_fancy_photos(raw_category, files_payload, static_root=None, default_icon_map=None):
    """
    Compresses one or more uploaded costume photos into WebP <= 40 KB,
    saves them to website/static/Products/Fancy/<folder>/ AND MongoDB
    with pipeline_status='pending' (descriptions left empty for the pipeline).

    files_payload: list of dicts [{"filename": str, "bytes": bytes, "custom_name": str|None}]
    Returns: (ok: bool, response_dict: dict, http_status: int)
    """
    default_icon_map = default_icon_map or {}
    if not files_payload:
        return False, {"error": "Please select at least one photo to upload."}, 400

    cat_info = resolve_category_info(raw_category, default_icon_map)
    folder = cat_info["folder"] if cat_info else secure_filename(str(raw_category or "").strip())
    cat_name = cat_info["name"] if cat_info else folder

    # Verify category exists in default map, MongoDB, or static folder
    folder_path = os.path.join(static_root, "Products", "Fancy", folder) if static_root and folder else None
    folder_exists_on_disk = bool(folder_path and os.path.isdir(folder_path))
    if not cat_info and not folder_exists_on_disk:
        return False, {"error": f"Category '{raw_category}' was not found."}, 404

    existing_names_lower = set()
    if folder_exists_on_disk:
        for f in os.listdir(folder_path):
            if f.lower().endswith(VALID_IMAGE_EXT_TUPLE):
                existing_names_lower.add(f.lower())

    db = _get_db()
    try:
        for doc in db[PHOTOS_COLLECTION].find({"folder": folder}, {"filename": 1}):
            if doc.get("filename"):
                existing_names_lower.add(str(doc["filename"]).lower())
    except Exception:
        pass

    uploaded = []
    errors = []
    now = datetime.utcnow()

    for item in files_payload:
        orig_fname = os.path.basename(str(item.get("filename") or "costume"))
        raw_bytes = item.get("bytes") or b""
        custom_name = item.get("custom_name")

        ext = os.path.splitext(orig_fname)[1].lower()
        if ext and ext not in ALLOWED_PHOTO_EXTS:
            errors.append({"filename": orig_fname, "error": f"Unsupported file extension '{ext}'."})
            continue

        try:
            webp_bytes, meta = process_catalogue_photo(raw_bytes, target_max_bytes=MAX_PHOTO_WEBP_BYTES)
        except ValueError as exc:
            errors.append({"filename": orig_fname, "error": str(exc)})
            continue

        stem = sanitize_photo_stem(custom_name if custom_name else orig_fname)
        final_filename = _pick_unique_photo_filename(stem, existing_names_lower)
        rel_path = f"{folder}/{final_filename}"
        display_name = display_name_from_filename(final_filename)

        disk_written = False
        if folder_path:
            try:
                _safe_write_bytes(os.path.join(folder_path, final_filename), webp_bytes)
                disk_written = True
            except OSError:
                disk_written = False

        doc = {
            "_id": rel_path,
            "folder": folder,
            "category_name": cat_name,
            "filename": final_filename,
            "rel_path": rel_path,
            "display_name": display_name,
            "image_bytes": Binary(webp_bytes),
            "size_bytes": meta["size_bytes"],
            "original_size_bytes": meta["original_size_bytes"],
            "original_filename": orig_fname,
            "width": meta["width"],
            "height": meta["height"],
            "quality": meta["quality"],
            "description": "",
            "pipeline_status": "pending",
            "created_at": now,
            "updated_at": now,
        }

        try:
            db[PHOTOS_COLLECTION].replace_one({"_id": rel_path}, doc, upsert=True)
            # If a photo with the same rel_path was previously deleted, un-hide it
            overrides = get_cached_overrides()
            if rel_path in (overrides.get("deleted_photos") or []):
                overrides["deleted_photos"] = [x for x in overrides["deleted_photos"] if x != rel_path]
                _save_overrides(overrides)
        except Exception as exc:
            errors.append({"filename": orig_fname, "error": f"Database save failed: {exc}"})
            continue

        uploaded.append({
            "file": final_filename,
            "name": display_name,
            "rel_path": rel_path,
            "folder": folder,
            "category_name": cat_name,
            "img_url": f"/catalogue/media/photo/{folder}/{final_filename}",
            "desc": f"A premium quality stage-wear costume representing {display_name}, designed with comfortable fabrics and vibrant colors to make your child shine on stage.",
            "pipeline_pending": True,
            "pipeline_status": "pending",
            "disk_written": disk_written,
            "original_size_bytes": meta["original_size_bytes"],
            "size_bytes": meta["size_bytes"],
            "width": meta["width"],
            "height": meta["height"],
            "quality": meta["quality"],
            "within_target": meta["within_target"],
        })

    if not uploaded:
        first_err = errors[0]["error"] if errors else "No photos could be processed."
        return False, {"success": False, "error": first_err, "errors": errors, "uploaded": []}, 400

    invalidate_catalogue_cache(photos=True, folder=folder)

    # Start the automatic description generation pipeline immediately in the background
    new_rel_paths = [item["rel_path"] for item in uploaded]
    pipeline_started = trigger_description_pipeline_async(new_rel_paths, static_root)

    msg = f"Uploaded {len(uploaded)} photo{'s' if len(uploaded) != 1 else ''} as compressed WebP (<= 40 KB)."
    if pipeline_started:
        msg += " Hidden from customers until description is ready — generating now."
    else:
        msg += " Hidden from customers until description is ready."
    if errors:
        msg += f" ({len(errors)} failed)"

    return True, {
        "success": True,
        "folder": folder,
        "category_name": cat_name,
        "uploaded": uploaded,
        "errors": errors,
        "pipeline_started": pipeline_started,
        "message": msg,
    }, 201


def get_category_photos(folder, static_root, descriptions_map=None, include_pending=True):
    """
    Merges photos on disk in website/static/Products/Fancy/<folder>/ with
    cached DB-stored photo metadata from fancy_catalogue_photos (zero per-category DB queries).

    When include_pending=False (public storefront / sync API), any uploaded photo
    whose description is not yet generated (pipeline_status in pending/processing/failed
    with no real description) is excluded so customers never see an unfinished photo.

    Descriptions prioritize:
      1. fancy_descriptions.json (written by the downstream pipeline)
      2. MongoDB photo doc 'description' (if populated by pipeline)
      3. Existing default fallback description (only for legacy static photos)
    """
    safe_folder = secure_filename(str(folder or ""))
    if descriptions_map is None:
        descriptions_map = get_cached_descriptions(static_root)

    disk_files = _get_disk_files_for_folder(safe_folder, static_root)
    db_photos = get_all_photos_index().get(safe_folder, {})
    deleted_set = set(get_cached_overrides().get("deleted_photos") or [])

    all_alpha = sorted(
        f for f in (disk_files | set(db_photos.keys()))
        if f"{safe_folder}/{f}" not in deleted_set
    )
    saved_photo_order = get_cached_photo_orders().get(safe_folder) or []
    if saved_photo_order:
        alpha_set = set(all_alpha)
        ordered_files = []
        seen = set()
        for fname in saved_photo_order:
            if fname in alpha_set and fname not in seen:
                seen.add(fname)
                ordered_files.append(fname)
        for fname in all_alpha:
            if fname not in seen:
                ordered_files.append(fname)
        all_filenames = ordered_files
    else:
        all_filenames = all_alpha

    images = []
    for fname in all_filenames:
        clean = display_name_from_filename(fname)
        key = f"{safe_folder}/{fname}"
        db_doc = db_photos.get(fname)

        pipe_desc = descriptions_map.get(key)
        db_desc = (db_doc.get("description") or "").strip() if db_doc else ""
        if pipe_desc:
            desc = pipe_desc
            raw_desc = pipe_desc
            pipeline_status = "done"
            pipeline_pending = False
        elif db_desc:
            desc = db_desc
            raw_desc = db_desc
            pipeline_status = "done"
            pipeline_pending = False
        else:
            desc = (
                f"A premium quality stage-wear costume representing {clean}, "
                "designed with comfortable fabrics and vibrant colors to make your child shine on stage."
            )
            raw_desc = ""
            p_state = str(db_doc.get("pipeline_status") or "") if db_doc else ""
            pipeline_status = p_state or "done"
            pipeline_pending = p_state in ("pending", "processing", "failed")

        # Hide unpublished uploads from public customers until description is ready
        if not include_pending and pipeline_pending:
            continue

        if fname in disk_files:
            img_url = f"/static/Products/Fancy/{safe_folder}/{fname}"
        else:
            img_url = f"/catalogue/media/photo/{safe_folder}/{fname}"

        images.append({
            "file": fname,
            "name": clean,
            "desc": desc,
            "raw_desc": raw_desc,
            "img_url": img_url,
            "pipeline_pending": pipeline_pending,
            "pipeline_status": pipeline_status,
        })

    return images


def update_fancy_category(raw_target, new_name=None, new_tag=None, icon_bytes=None, remove_bg=False, static_root=None, default_icon_map=None):
    """
    Edits any catalogue category (dynamic or built-in):
    - Rename display name (and safely rename disk folder + photo DB records + descriptions keys + saved order).
    - Update filter tab group tag.
    - Replace icon (JPEG/PNG -> compressed 512x512 PNG stored on disk & MongoDB).
    """
    default_icon_map = default_icon_map or {}
    cat_info = resolve_category_info(raw_target, default_icon_map)
    if not cat_info:
        return False, {"error": f"Category '{raw_target}' not found."}, 404

    old_name = cat_info["name"]
    old_folder = cat_info["folder"]
    old_icon = cat_info["icon_filename"]
    default_key = cat_info.get("default_key")
    is_dynamic = bool(cat_info.get("is_dynamic"))

    target_name = old_name
    target_folder = old_folder
    if new_name is not None and str(new_name).strip():
        cleaned_name, err = sanitize_category_name(str(new_name))
        if err:
            return False, {"error": err}, 400
        target_name = cleaned_name
        target_folder = category_to_folder(cleaned_name)
        if not target_folder:
            return False, {"error": "Invalid category name for folder."}, 400

    # Check collisions if name or folder changed
    _, all_meta = get_all_fancy_categories(default_icon_map)
    for other_name, other_meta in all_meta.items():
        if other_name == old_name:
            continue
        if other_name.lower() == target_name.lower() or other_meta["folder"].lower() == target_folder.lower():
            return False, {"error": f"Another category named '{other_name}' already exists."}, 409

    target_tag = cat_info.get("tag") or "fun"
    if new_tag is not None and str(new_tag).strip():
        cleaned_tag = str(new_tag).strip().lower()
        if cleaned_tag in ALLOWED_TAGS:
            target_tag = cleaned_tag

    # Process new icon if uploaded
    new_icon_filename = old_icon
    new_icon_png = None
    icon_meta = None
    if icon_bytes:
        try:
            new_icon_png, icon_meta = process_category_icon(icon_bytes, remove_bg=remove_bg)
        except ValueError as exc:
            return False, {"error": str(exc)}, 400
        new_icon_filename = category_to_icon_filename(target_folder)
        if static_root:
            icons_dir = os.path.join(static_root, "Icons")
            existing_icons = {f.lower() for f in os.listdir(icons_dir)} if os.path.isdir(icons_dir) else set()
            if new_icon_filename.lower() in existing_icons and new_icon_filename.lower() != old_icon.lower():
                new_icon_filename = f"cat_{target_folder}_{int(time.time())}.png"
            try:
                _safe_write_bytes(os.path.join(icons_dir, new_icon_filename), new_icon_png)
            except OSError:
                pass

    # Rename disk folder if changed
    if target_folder != old_folder and static_root:
        fancy_base = os.path.abspath(os.path.join(static_root, "Products", "Fancy"))
        old_dir = _safe_child_path(fancy_base, old_folder)
        new_dir = _safe_child_path(fancy_base, target_folder)
        if old_dir and new_dir and os.path.isdir(old_dir) and not os.path.exists(new_dir):
            try:
                os.replace(old_dir, new_dir)
            except OSError as exc:
                return False, {"error": f"Could not rename category folder: {exc}"}, 500

    db = _get_db()
    now = datetime.utcnow()

    # Migrate DB photo documents & descriptions keys if folder changed
    if target_folder != old_folder:
        try:
            old_docs = list(db[PHOTOS_COLLECTION].find({"folder": old_folder}))
            for pd in old_docs:
                old_id = pd["_id"]
                fname = pd.get("filename")
                if not fname:
                    continue
                new_rel = f"{target_folder}/{fname}"
                new_doc = dict(pd)
                new_doc["_id"] = new_rel
                new_doc["folder"] = target_folder
                new_doc["category_name"] = target_name
                new_doc["rel_path"] = new_rel
                new_doc["updated_at"] = now
                db[PHOTOS_COLLECTION].replace_one({"_id": new_rel}, new_doc, upsert=True)
                if old_id != new_rel:
                    db[PHOTOS_COLLECTION].delete_one({"_id": old_id})
        except Exception as exc:
            return False, {"error": f"Failed to update photos for renamed category: {exc}"}, 500

        def _rename_desc_keys(desc_map):
            prefix = f"{old_folder}/"
            keys_to_move = [k for k in list(desc_map.keys()) if k.startswith(prefix)]
            if not keys_to_move:
                return False
            for k in keys_to_move:
                new_k = f"{target_folder}/{k[len(prefix):]}"
                desc_map[new_k] = desc_map.pop(k)
            return True

        _update_descriptions_json(static_root, _rename_desc_keys)

        overrides = get_cached_overrides()
        prefix = f"{old_folder}/"
        if any(p.startswith(prefix) for p in (overrides.get("deleted_photos") or [])):
            overrides["deleted_photos"] = [
                f"{target_folder}/{p[len(prefix):]}" if p.startswith(prefix) else p
                for p in overrides["deleted_photos"]
            ]
            _save_overrides(overrides)
    elif target_name != old_name:
        try:
            db[PHOTOS_COLLECTION].update_many(
                {"folder": old_folder},
                {"$set": {"category_name": target_name, "updated_at": now}},
            )
        except Exception:
            pass

    if is_dynamic:
        existing_doc = db[CATEGORIES_COLLECTION].find_one({"_id": old_folder})
        if not existing_doc:
            existing_doc = db[CATEGORIES_COLLECTION].find_one({"name": old_name})
        if not existing_doc:
            return False, {"error": "Category record missing from database."}, 404

        updated_doc = dict(existing_doc)
        updated_doc["_id"] = target_folder
        updated_doc["name"] = target_name
        updated_doc["folder"] = target_folder
        updated_doc["tag"] = target_tag
        updated_doc["icon_filename"] = new_icon_filename
        updated_doc["updated_at"] = now
        if new_icon_png is not None and icon_meta is not None:
            updated_doc["icon_bytes"] = Binary(new_icon_png)
            updated_doc["icon_size_bytes"] = icon_meta["size_bytes"]
            updated_doc["icon_original_size_bytes"] = icon_meta["original_size_bytes"]
            updated_doc["icon_width"] = icon_meta["width"]
            updated_doc["icon_height"] = icon_meta["height"]
            updated_doc["icon_mode"] = icon_meta["mode"]
            updated_doc["icon_compression"] = icon_meta["compression_method"]

        db[CATEGORIES_COLLECTION].replace_one({"_id": target_folder}, updated_doc, upsert=True)
        if existing_doc["_id"] != target_folder:
            db[CATEGORIES_COLLECTION].delete_one({"_id": existing_doc["_id"]})
        icon_url = f"/catalogue/media/icon/{new_icon_filename}"
    else:
        overrides = get_cached_overrides()
        renamed = dict(overrides.get("renamed_defaults") or {})
        prev_ov = dict(renamed.get(default_key) or {})
        uses_media_icon = bool(prev_ov.get("uses_media_icon")) or (new_icon_png is not None)

        if new_icon_png is not None and icon_meta is not None:
            override_doc_id = f"__override__{category_to_folder(default_key)}"
            db[CATEGORIES_COLLECTION].replace_one(
                {"_id": override_doc_id},
                {
                    "_id": override_doc_id,
                    "is_override": True,
                    "default_key": default_key,
                    "name": target_name,
                    "folder": target_folder,
                    "icon_filename": new_icon_filename,
                    "icon_bytes": Binary(new_icon_png),
                    "icon_size_bytes": icon_meta["size_bytes"],
                    "icon_width": icon_meta["width"],
                    "icon_height": icon_meta["height"],
                    "updated_at": now,
                },
                upsert=True,
            )

        renamed[default_key] = {
            "name": target_name,
            "folder": target_folder,
            "icon_filename": new_icon_filename,
            "tag": target_tag,
            "uses_media_icon": uses_media_icon,
        }
        overrides["renamed_defaults"] = renamed
        _save_overrides(overrides)
        icon_url = f"/catalogue/media/icon/{new_icon_filename}" if uses_media_icon else f"/static/Icons/{new_icon_filename}"

    if target_folder != old_folder:
        _sync_photo_order_on_folder_change(old_folder, target_folder)

    if target_name != old_name:
        _replace_in_saved_order(old_name, target_name)

    invalidate_catalogue_cache(categories=True, order=True, overrides=True, photo_orders=True, photos=True)

    return True, {
        "success": True,
        "category": {
            "old_name": old_name,
            "old_folder": old_folder,
            "name": target_name,
            "folder": target_folder,
            "tag": target_tag,
            "icon_filename": new_icon_filename,
            "icon_url": icon_url,
            "url": f"/catalogue/fancy/{target_folder}/",
            "icon": icon_meta,
        },
        "message": f"Category updated to '{target_name}'.",
    }, 200


def delete_fancy_category(raw_target, confirm_name="", static_root=None, default_icon_map=None):
    """
    Permanently deletes a category and ALL photos inside it.
    Safety guard: confirm_name MUST exactly match the category name (case-insensitive trimmed).
    """
    import shutil

    default_icon_map = default_icon_map or {}
    cat_info = resolve_category_info(raw_target, default_icon_map)
    if not cat_info:
        return False, {"error": f"Category '{raw_target}' not found."}, 404

    name = cat_info["name"]
    folder = cat_info["folder"]
    icon_filename = cat_info["icon_filename"]
    is_dynamic = bool(cat_info.get("is_dynamic"))
    default_key = cat_info.get("default_key")

    if str(confirm_name or "").strip().lower() != name.strip().lower():
        return False, {
            "error": f"Confirmation failed. Please type the exact category name '{name}' to permanently delete it."
        }, 400

    deleted_photos_count = len(get_category_photos(folder, static_root))

    if static_root:
        fancy_base = os.path.abspath(os.path.join(static_root, "Products", "Fancy"))
        target_dir = _safe_child_path(fancy_base, folder)
        if target_dir and os.path.isdir(target_dir):
            try:
                shutil.rmtree(target_dir)
            except OSError:
                pass

    db = _get_db()
    try:
        db[PHOTOS_COLLECTION].delete_many({"folder": folder})
    except Exception:
        pass

    if is_dynamic:
        try:
            db[CATEGORIES_COLLECTION].delete_one({"_id": folder})
            db[CATEGORIES_COLLECTION].delete_one({"name": name})
        except Exception:
            pass
        if static_root and icon_filename:
            icon_path = _safe_child_path(os.path.join(static_root, "Icons"), icon_filename)
            _safe_remove_file(icon_path)
    else:
        overrides = get_cached_overrides()
        hidden = list(overrides.get("hidden_defaults") or [])
        if default_key and default_key not in hidden:
            hidden.append(default_key)
        overrides["hidden_defaults"] = hidden
        renamed = dict(overrides.get("renamed_defaults") or {})
        if default_key in renamed:
            renamed.pop(default_key, None)
        overrides["renamed_defaults"] = renamed
        _save_overrides(overrides)
        try:
            db[CATEGORIES_COLLECTION].delete_one({"_id": f"__override__{category_to_folder(default_key)}"})
        except Exception:
            pass

    def _drop_desc_keys(desc_map):
        prefix = f"{folder}/"
        keys = [k for k in list(desc_map.keys()) if k.startswith(prefix)]
        if not keys:
            return False
        for k in keys:
            desc_map.pop(k, None)
        return True

    _update_descriptions_json(static_root, _drop_desc_keys)
    _replace_in_saved_order(name, None)
    _sync_photo_order_on_folder_change(folder, None)

    invalidate_catalogue_cache(categories=True, order=True, overrides=True, photo_orders=True, photos=True, folder=folder)

    return True, {
        "success": True,
        "deleted_category": name,
        "deleted_folder": folder,
        "deleted_photos_count": deleted_photos_count,
        "message": f"Deleted category '{name}' and {deleted_photos_count} photo(s).",
    }, 200


def update_fancy_photo(raw_category, old_filename, new_name=None, new_description=None, new_image_bytes=None, static_root=None, default_icon_map=None):
    """
    Edits any costume photo inside a category:
    - Rename photo (keeps extension or converts to .webp when image is replaced).
    - Replace image bytes (re-compressed strictly to WebP <= 40 KB).
    - Update or clear description (empty string leaves it ready for pipeline).
    """
    default_icon_map = default_icon_map or {}
    cat_info = resolve_category_info(raw_category, default_icon_map)
    folder = cat_info["folder"] if cat_info else secure_filename(str(raw_category or "").strip())
    cat_name = cat_info["name"] if cat_info else folder

    safe_old = os.path.basename(str(old_filename or "").strip())
    if not safe_old or ".." in safe_old or "/" in safe_old or "\\" in safe_old:
        return False, {"error": "Invalid photo filename."}, 400

    old_rel = f"{folder}/{safe_old}"
    db = _get_db()
    existing_db = db[PHOTOS_COLLECTION].find_one({"_id": old_rel})

    folder_path = os.path.join(static_root, "Products", "Fancy", folder) if static_root else None
    old_disk_path = _safe_child_path(folder_path, safe_old) if folder_path else None
    exists_on_disk = bool(old_disk_path and os.path.isfile(old_disk_path))

    if not existing_db and not exists_on_disk:
        return False, {"error": f"Photo '{safe_old}' was not found in '{cat_name}'."}, 404

    old_ext = os.path.splitext(safe_old)[1].lower() or ".webp"
    new_ext = ".webp" if new_image_bytes else old_ext

    if new_name is not None and str(new_name).strip():
        stem = sanitize_photo_stem(str(new_name))
        target_filename = f"{stem}{new_ext}"
    else:
        stem = os.path.splitext(safe_old)[0]
        target_filename = f"{stem}{new_ext}"

    if target_filename.lower() != safe_old.lower():
        existing_lower = {f.lower() for f in _get_disk_files_for_folder(folder, static_root)}
        for doc_fname in get_all_photos_index().get(folder, {}):
            existing_lower.add(doc_fname.lower())
        existing_lower.discard(safe_old.lower())
        if target_filename.lower() in existing_lower:
            return False, {"error": f"A photo named '{target_filename}' already exists in '{cat_name}'."}, 409

    compressed_bytes = None
    img_meta = None
    if new_image_bytes:
        try:
            compressed_bytes, img_meta = process_catalogue_photo(new_image_bytes, target_max_bytes=MAX_PHOTO_WEBP_BYTES)
        except ValueError as exc:
            return False, {"error": str(exc)}, 400

    current_bytes = None
    if compressed_bytes is None:
        if exists_on_disk and old_disk_path:
            try:
                with open(old_disk_path, "rb") as fh:
                    current_bytes = fh.read()
            except OSError:
                pass
        elif existing_db and existing_db.get("image_bytes"):
            current_bytes = bytes(existing_db["image_bytes"])

    new_disk_path = _safe_child_path(folder_path, target_filename) if folder_path else None
    disk_written = False
    if new_disk_path:
        try:
            if compressed_bytes is not None:
                _safe_write_bytes(new_disk_path, compressed_bytes)
                if old_disk_path and old_disk_path != new_disk_path:
                    _safe_remove_file(old_disk_path)
                disk_written = True
            elif exists_on_disk and old_disk_path and old_disk_path != new_disk_path:
                os.replace(old_disk_path, new_disk_path)
                disk_written = True
            elif exists_on_disk:
                disk_written = True
        except OSError as exc:
            return False, {"error": f"Failed to update photo file on disk: {exc}"}, 500

    descriptions_map = get_cached_descriptions(static_root)
    old_desc_val = descriptions_map.get(old_rel) or (existing_db.get("description") if existing_db else "") or ""
    if new_description is not None:
        final_desc = str(new_description).strip()
    else:
        final_desc = old_desc_val

    new_rel = f"{folder}/{target_filename}"
    display_name = display_name_from_filename(target_filename)
    now = datetime.utcnow()

    def _mutate_desc(desc_map):
        changed = False
        if old_rel != new_rel and old_rel in desc_map:
            moved_val = desc_map.pop(old_rel)
            if new_description is None:
                desc_map[new_rel] = moved_val
            changed = True
        if new_description is not None:
            if final_desc:
                if desc_map.get(new_rel) != final_desc:
                    desc_map[new_rel] = final_desc
                    changed = True
            elif new_rel in desc_map:
                desc_map.pop(new_rel, None)
                changed = True
        return changed

    _update_descriptions_json(static_root, _mutate_desc)

    pipeline_status = "done" if final_desc else (
        existing_db.get("pipeline_status", "pending") if existing_db else "pending"
    )
    if new_image_bytes and not final_desc:
        pipeline_status = "pending"

    new_doc = {
        "_id": new_rel,
        "folder": folder,
        "category_name": cat_name,
        "filename": target_filename,
        "rel_path": new_rel,
        "display_name": display_name,
        "description": final_desc,
        "pipeline_status": pipeline_status,
        "updated_at": now,
        "created_at": existing_db.get("created_at", now) if existing_db else now,
    }
    if compressed_bytes is not None and img_meta is not None:
        new_doc["image_bytes"] = Binary(compressed_bytes)
        new_doc["size_bytes"] = img_meta["size_bytes"]
        new_doc["original_size_bytes"] = img_meta["original_size_bytes"]
        new_doc["width"] = img_meta["width"]
        new_doc["height"] = img_meta["height"]
        new_doc["quality"] = img_meta["quality"]
    elif current_bytes is not None:
        new_doc["image_bytes"] = Binary(current_bytes)
        new_doc["size_bytes"] = len(current_bytes)
    elif existing_db and existing_db.get("image_bytes"):
        new_doc["image_bytes"] = existing_db["image_bytes"]
        new_doc["size_bytes"] = existing_db.get("size_bytes", 0)

    try:
        db[PHOTOS_COLLECTION].replace_one({"_id": new_rel}, new_doc, upsert=True)
        if old_rel != new_rel:
            db[PHOTOS_COLLECTION].delete_one({"_id": old_rel})
    except Exception as exc:
        return False, {"error": f"Failed to save photo changes to database: {exc}"}, 500

    overrides = get_cached_overrides()
    if new_rel in (overrides.get("deleted_photos") or []):
        overrides["deleted_photos"] = [x for x in overrides["deleted_photos"] if x != new_rel]
        _save_overrides(overrides)

    if target_filename != safe_old:
        _sync_photo_order_on_file_change(folder, safe_old, target_filename)

    invalidate_catalogue_cache(photos=True, folder=folder, descriptions=True)

    # Auto-run description pipeline if image was replaced with no manual description (or cleared)
    if pipeline_status == "pending" and (new_image_bytes or (new_description is not None and not final_desc)):
        trigger_description_pipeline_async([new_rel], static_root)

    img_url = (
        f"/static/Products/Fancy/{folder}/{target_filename}"
        if disk_written
        else f"/catalogue/media/photo/{folder}/{target_filename}"
    )
    fallback_desc = (
        f"A premium quality stage-wear costume representing {display_name}, "
        "designed with comfortable fabrics and vibrant colors to make your child shine on stage."
    )

    return True, {
        "success": True,
        "old_file": safe_old,
        "photo": {
            "file": target_filename,
            "name": display_name,
            "rel_path": new_rel,
            "folder": folder,
            "img_url": img_url,
            "desc": final_desc or fallback_desc,
            "raw_desc": final_desc,
            "pipeline_pending": (pipeline_status == "pending"),
            "pipeline_status": pipeline_status,
            "image_meta": img_meta,
        },
        "message": f"Updated '{display_name}' ({target_filename}).",
    }, 200


def delete_fancy_photo(raw_category, filename, confirmed=False, static_root=None, default_icon_map=None):
    """
    Permanently deletes a costume photo from disk, MongoDB, and fancy_descriptions.json.
    Safety guard: confirmed must be True.
    """
    if not confirmed:
        return False, {"error": "Explicit deletion confirmation is required."}, 400

    default_icon_map = default_icon_map or {}
    cat_info = resolve_category_info(raw_category, default_icon_map)
    folder = cat_info["folder"] if cat_info else secure_filename(str(raw_category or "").strip())
    cat_name = cat_info["name"] if cat_info else folder

    safe_name = os.path.basename(str(filename or "").strip())
    if not safe_name or ".." in safe_name or "/" in safe_name or "\\" in safe_name:
        return False, {"error": "Invalid photo filename."}, 400

    rel_path = f"{folder}/{safe_name}"
    folder_path = os.path.join(static_root, "Products", "Fancy", folder) if static_root else None
    disk_path = _safe_child_path(folder_path, safe_name) if folder_path else None
    existed_on_disk = bool(disk_path and os.path.isfile(disk_path))

    db = _get_db()
    existing_db = db[PHOTOS_COLLECTION].find_one({"_id": rel_path}, {"_id": 1})

    if not existed_on_disk and not existing_db:
        return False, {"error": f"Photo '{safe_name}' was not found."}, 404

    if disk_path:
        _safe_remove_file(disk_path)

    try:
        db[PHOTOS_COLLECTION].delete_one({"_id": rel_path})
    except Exception:
        pass

    if not existing_db:
        overrides = get_cached_overrides()
        deleted_list = list(overrides.get("deleted_photos") or [])
        if rel_path not in deleted_list:
            deleted_list.append(rel_path)
            overrides["deleted_photos"] = deleted_list
            _save_overrides(overrides)

    def _remove_desc(desc_map):
        if rel_path in desc_map:
            desc_map.pop(rel_path, None)
            return True
        return False

    _update_descriptions_json(static_root, _remove_desc)
    _sync_photo_order_on_file_change(folder, safe_name, None)
    invalidate_catalogue_cache(photos=True, folder=folder, descriptions=True)

    return True, {
        "success": True,
        "deleted_file": safe_name,
        "folder": folder,
        "message": f"Deleted '{display_name_from_filename(safe_name)}' from {cat_name}.",
    }, 200


def _clean_generated_description(raw_text):
    """Normalizes Gemini output into one crisp plain-text sentence."""
    if not raw_text:
        return ""
    text = re.sub(r"\s+", " ", str(raw_text)).strip()
    text = text.strip('"\'`*')
    if text.startswith("Description:"):
        text = text[len("Description:"):].strip()
    return text


def generate_costume_description_with_gemini(image_bytes, display_name, category_name, mime_type="image/webp"):
    """
    Calls Gemini Vision REST API (no extra SDK required) with the uploaded costume photo
    to generate a concise, vivid catalog description matching fancy_descriptions.json style.
    Returns: (description: str|None, model_used_or_error: str)
    """
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return None, "GEMINI_API_KEY is not configured."

    is_freedom = "freedom" in str(category_name or "").lower()
    if is_freedom:
        prompt = (
            f"This is a fancy dress rental costume photo for '{display_name}' in the '{category_name}' category. "
            "Write exactly ONE concise plain-text sentence (20-35 words) describing the visible costume attire/accessories "
            "and briefly mentioning this freedom fighter's notable contribution to India. "
            "No quotes, no markdown, no bullet points."
        )
    else:
        prompt = (
            f"This is a fancy dress rental costume photo for '{display_name}' in the '{category_name}' category. "
            "Write exactly ONE concise plain-text sentence (20-35 words) matching a kids costume rental catalog: "
            "describe the visible colors, outfit pieces, and accessories accurately, plus the ideal school event, party, or stage role. "
            "No quotes, no markdown, no bullet points."
        )

    parts = [{"text": prompt}]
    if image_bytes:
        parts.append({
            "inline_data": {
                "mime_type": mime_type or "image/webp",
                "data": base64.b64encode(image_bytes).decode("ascii"),
            }
        })

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0.4,
            "maxOutputTokens": 120,
        },
    }

    last_err = "No Gemini model responded."
    for model in DESCRIPTION_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        try:
            resp = requests.post(url, json=payload, timeout=25)
        except Exception as exc:
            last_err = f"{model}: network error ({exc})"
            continue

        if resp.status_code == 200:
            try:
                data = resp.json()
                candidates = data.get("candidates") or []
                out_parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
                raw = " ".join(str(p.get("text") or "") for p in out_parts).strip()
                cleaned = _clean_generated_description(raw)
                if cleaned:
                    return cleaned, model
                last_err = f"{model}: empty response"
            except Exception as exc:
                last_err = f"{model}: parse error ({exc})"
            continue

        if resp.status_code in (404, 429, 500, 502, 503, 504):
            last_err = f"{model}: HTTP {resp.status_code}"
            continue

        last_err = f"{model}: HTTP {resp.status_code} ({resp.text[:160]})"
        break

    return None, last_err


def run_photo_description_job(rel_paths, static_root=None):
    """
    Synchronously runs the description pipeline for the given photo rel_paths.
    Updates MongoDB (description + pipeline_status='done'), writes to
    website/static/fancy_descriptions.json atomically, and invalidates caches.
    """
    results = []
    if not rel_paths:
        return results

    db = _get_db()
    touched_folders = set()

    for rel_path in rel_paths:
        doc = db[PHOTOS_COLLECTION].find_one({"_id": rel_path})
        if not doc:
            results.append({"rel_path": rel_path, "status": "skipped", "error": "Photo record not found."})
            continue

        folder = doc.get("folder") or rel_path.split("/", 1)[0]
        fname = doc.get("filename") or os.path.basename(rel_path)
        cat_name = doc.get("category_name") or folder
        display_name = doc.get("display_name") or display_name_from_filename(fname)
        touched_folders.add(folder)

        # Mark as actively processing
        db[PHOTOS_COLLECTION].update_one(
            {"_id": rel_path},
            {"$set": {"pipeline_status": "processing", "pipeline_error": "", "updated_at": datetime.utcnow()}},
        )
        invalidate_catalogue_cache(photos=True, folder=folder)

        # Fetch compressed image bytes (DB first, then disk fallback)
        img_bytes = bytes(doc["image_bytes"]) if doc.get("image_bytes") else None
        if not img_bytes and static_root:
            disk_p = _safe_child_path(os.path.join(static_root, "Products", "Fancy", folder), fname)
            if disk_p and os.path.isfile(disk_p):
                try:
                    with open(disk_p, "rb") as fh:
                        img_bytes = fh.read()
                except OSError:
                    img_bytes = None

        ext = os.path.splitext(fname)[1].lower()
        mime_map = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
        mime = mime_map.get(ext, "image/webp")

        desc, info = generate_costume_description_with_gemini(
            image_bytes=img_bytes,
            display_name=display_name,
            category_name=cat_name,
            mime_type=mime,
        )

        now = datetime.utcnow()
        if desc:
            db[PHOTOS_COLLECTION].update_one(
                {"_id": rel_path},
                {
                    "$set": {
                        "description": desc,
                        "pipeline_status": "done",
                        "pipeline_model": info,
                        "pipeline_error": "",
                        "pipeline_updated_at": now,
                        "updated_at": now,
                    }
                },
            )

            def _save_desc(desc_map, _k=rel_path, _v=desc):
                desc_map[_k] = _v
                return True

            _update_descriptions_json(static_root, _save_desc)
            results.append({"rel_path": rel_path, "status": "done", "model": info, "description": desc})
        else:
            db[PHOTOS_COLLECTION].update_one(
                {"_id": rel_path},
                {
                    "$set": {
                        "pipeline_status": "failed",
                        "pipeline_error": str(info)[:300],
                        "updated_at": now,
                    }
                },
            )
            results.append({"rel_path": rel_path, "status": "failed", "error": str(info)})

        invalidate_catalogue_cache(photos=True, folder=folder, descriptions=True)

    return results


def trigger_description_pipeline_async(rel_paths, static_root=None):
    """Spawns a non-blocking daemon thread to generate descriptions right after upload."""
    paths = [p for p in (rel_paths or []) if p]
    if not paths:
        return False
    if not (os.environ.get("GEMINI_API_KEY") or "").strip():
        return False

    t = threading.Thread(
        target=run_photo_description_job,
        args=(list(paths), static_root),
        daemon=True,
        name="fancy-desc-pipeline",
    )
    t.start()
    return True


def get_pipeline_status_for_category(raw_category, static_root=None, default_icon_map=None):
    """Returns lightweight live pipeline status for a category (used for admin polling)."""
    default_icon_map = default_icon_map or {}
    cat_info = resolve_category_info(raw_category, default_icon_map)
    folder = cat_info["folder"] if cat_info else secure_filename(str(raw_category or "").strip())

    photos = get_category_photos(folder, static_root)
    pending_count = sum(1 for p in photos if p.get("pipeline_status") in ("pending", "failed"))
    processing_count = sum(1 for p in photos if p.get("pipeline_status") == "processing")

    return {
        "folder": folder,
        "pending_count": pending_count,
        "processing_count": processing_count,
        "photos": [
            {
                "file": p["file"],
                "name": p["name"],
                "desc": p["desc"],
                "raw_desc": p.get("raw_desc", ""),
                "pipeline_pending": bool(p.get("pipeline_pending")),
                "pipeline_status": p.get("pipeline_status", "done"),
            }
            for p in photos
        ],
    }


def transfer_or_copy_fancy_photo(raw_src_category, filename, raw_dst_category, mode="move", static_root=None, default_icon_map=None):
    """
    Transfers (mode='move') or duplicates (mode='copy') a costume photo from one
    catalogue category to another. Preserves image bytes, description, and dual
    disk + MongoDB persistence; safely tombstones moved built-in static photos
    and keeps photo orders and caches consistent.
    """
    mode = str(mode or "move").strip().lower()
    if mode not in ("move", "copy"):
        return False, {"error": "Invalid mode. Must be 'move' or 'copy'."}, 400

    default_icon_map = default_icon_map or {}
    src_info = resolve_category_info(raw_src_category, default_icon_map)
    dst_info = resolve_category_info(raw_dst_category, default_icon_map)

    if not src_info:
        return False, {"error": f"Source category '{raw_src_category}' not found."}, 404
    if not dst_info:
        return False, {"error": f"Destination category '{raw_dst_category}' not found."}, 404

    src_folder = src_info["folder"]
    src_name = src_info["name"]
    dst_folder = dst_info["folder"]
    dst_name = dst_info["name"]

    if src_folder.lower() == dst_folder.lower():
        return False, {"error": "Please select a different destination category."}, 400

    safe_name = os.path.basename(str(filename or "").strip())
    if not safe_name or ".." in safe_name or "/" in safe_name or "\\" in safe_name:
        return False, {"error": "Invalid photo filename."}, 400

    src_rel = f"{src_folder}/{safe_name}"
    db = _get_db()
    existing_src_db = db[PHOTOS_COLLECTION].find_one({"_id": src_rel})

    src_folder_path = os.path.join(static_root, "Products", "Fancy", src_folder) if static_root else None
    src_disk_path = _safe_child_path(src_folder_path, safe_name) if src_folder_path else None
    src_on_disk = bool(src_disk_path and os.path.isfile(src_disk_path))

    if not existing_src_db and not src_on_disk:
        return False, {"error": f"Photo '{safe_name}' was not found in '{src_name}'."}, 404

    # Read source image bytes (disk first, fallback to MongoDB)
    img_bytes = None
    if src_on_disk and src_disk_path:
        try:
            with open(src_disk_path, "rb") as fh:
                img_bytes = fh.read()
        except OSError:
            img_bytes = None
    if img_bytes is None and existing_src_db and existing_src_db.get("image_bytes"):
        img_bytes = bytes(existing_src_db["image_bytes"])
    if not img_bytes:
        return False, {"error": "Could not read source photo image data."}, 500

    # Pick unique destination filename preserving original stem & extension
    dst_existing_lower = {f.lower() for f in _get_disk_files_for_folder(dst_folder, static_root)}
    for fn in get_all_photos_index().get(dst_folder, {}):
        dst_existing_lower.add(fn.lower())

    stem, ext = os.path.splitext(safe_name)
    ext = ext.lower() if ext else ".webp"
    target_filename = safe_name
    if target_filename.lower() in dst_existing_lower:
        idx = 2
        while True:
            cand = f"{stem}_{idx}{ext}"
            if cand.lower() not in dst_existing_lower:
                target_filename = cand
                break
            idx += 1

    dst_rel = f"{dst_folder}/{target_filename}"
    display_name = display_name_from_filename(target_filename)

    # Write destination file to disk (when writable)
    dst_disk_written = False
    dst_folder_path = os.path.join(static_root, "Products", "Fancy", dst_folder) if static_root else None
    dst_disk_path = _safe_child_path(dst_folder_path, target_filename) if dst_folder_path else None
    if dst_disk_path:
        try:
            _safe_write_bytes(dst_disk_path, img_bytes)
            dst_disk_written = True
        except OSError:
            dst_disk_written = False

    # Preserve existing description (from fancy_descriptions.json or DB)
    descriptions_map = get_cached_descriptions(static_root)
    src_desc = descriptions_map.get(src_rel) or (existing_src_db.get("description") if existing_src_db else "") or ""
    src_desc = str(src_desc).strip()
    pipeline_status = "done" if src_desc else "pending"
    now = datetime.utcnow()

    dst_doc = {
        "_id": dst_rel,
        "folder": dst_folder,
        "category_name": dst_name,
        "filename": target_filename,
        "rel_path": dst_rel,
        "display_name": display_name,
        "image_bytes": Binary(img_bytes),
        "size_bytes": len(img_bytes),
        "original_size_bytes": (existing_src_db.get("original_size_bytes") if existing_src_db else len(img_bytes)),
        "width": existing_src_db.get("width") if existing_src_db else None,
        "height": existing_src_db.get("height") if existing_src_db else None,
        "quality": existing_src_db.get("quality") if existing_src_db else None,
        "description": src_desc,
        "pipeline_status": pipeline_status,
        "pipeline_error": "",
        "created_at": now,
        "updated_at": now,
    }
    if existing_src_db and existing_src_db.get("pipeline_model") and src_desc:
        dst_doc["pipeline_model"] = existing_src_db["pipeline_model"]

    try:
        db[PHOTOS_COLLECTION].replace_one({"_id": dst_rel}, dst_doc, upsert=True)
    except Exception as exc:
        if dst_disk_written and dst_disk_path:
            _safe_remove_file(dst_disk_path)
        return False, {"error": f"Failed to save photo in '{dst_name}': {exc}"}, 500

    # Clear tombstone at destination if that path was previously deleted
    overrides = get_cached_overrides()
    ov_changed = False
    if dst_rel in (overrides.get("deleted_photos") or []):
        overrides["deleted_photos"] = [x for x in overrides["deleted_photos"] if x != dst_rel]
        ov_changed = True

    # Sync fancy_descriptions.json
    def _sync_desc(desc_map):
        changed = False
        if src_desc:
            if desc_map.get(dst_rel) != src_desc:
                desc_map[dst_rel] = src_desc
                changed = True
        if mode == "move" and src_rel in desc_map:
            desc_map.pop(src_rel, None)
            changed = True
        return changed

    _update_descriptions_json(static_root, _sync_desc)

    # Remove source when transferring (mode == "move")
    if mode == "move":
        if src_disk_path:
            _safe_remove_file(src_disk_path)
        try:
            db[PHOTOS_COLLECTION].delete_one({"_id": src_rel})
        except Exception:
            pass
        if not existing_src_db:
            deleted_list = list(overrides.get("deleted_photos") or [])
            if src_rel not in deleted_list:
                deleted_list.append(src_rel)
                overrides["deleted_photos"] = deleted_list
                ov_changed = True
        _sync_photo_order_on_file_change(src_folder, safe_name, None)

    if ov_changed:
        _save_overrides(overrides)

    invalidate_catalogue_cache(photos=True, folder=dst_folder, descriptions=True)
    if mode == "move":
        invalidate_catalogue_cache(photos=True, folder=src_folder)

    # Kick off description generation if the destination photo has no description yet
    pipeline_started = False
    if not src_desc:
        pipeline_started = trigger_description_pipeline_async([dst_rel], static_root)

    action_word = "Moved" if mode == "move" else "Copied"
    dst_img_url = (
        f"/static/Products/Fancy/{dst_folder}/{target_filename}"
        if dst_disk_written
        else f"/catalogue/media/photo/{dst_folder}/{target_filename}"
    )

    return True, {
        "success": True,
        "mode": mode,
        "source_file": safe_name,
        "source_folder": src_folder,
        "target_folder": dst_folder,
        "target_category_name": dst_name,
        "target_url": f"/catalogue/fancy/{dst_folder}/",
        "pipeline_started": pipeline_started,
        "photo": {
            "file": target_filename,
            "name": display_name,
            "rel_path": dst_rel,
            "folder": dst_folder,
            "img_url": dst_img_url,
            "desc": src_desc,
            "pipeline_status": pipeline_status,
        },
        "message": f"{action_word} '{display_name}' to {dst_name}" + (f" (saved as {target_filename})." if target_filename != safe_name else "."),
    }, 200


def get_pending_pipeline_items():
    """Returns pending categories and photos awaiting downstream pipeline processing."""
    db = _get_db()
    categories = list(
        db[CATEGORIES_COLLECTION]
        .find({"pipeline_status": "pending"}, {"icon_bytes": 0})
        .sort("created_at", 1)
    )
    photos = list(
        db[PHOTOS_COLLECTION]
        .find({"pipeline_status": "pending"}, {"image_bytes": 0})
        .sort("created_at", 1)
    )

    for c in categories:
        if c.get("created_at"):
            c["created_at"] = c["created_at"].isoformat() + "Z"
        if c.get("updated_at"):
            c["updated_at"] = c["updated_at"].isoformat() + "Z"
    for p in photos:
        if p.get("created_at"):
            p["created_at"] = p["created_at"].isoformat() + "Z"
        if p.get("updated_at"):
            p["updated_at"] = p["updated_at"].isoformat() + "Z"

    return {
        "pending_categories_count": len(categories),
        "pending_photos_count": len(photos),
        "categories": categories,
        "photos": photos,
    }


def fetch_icon_media(filename, static_root):
    """
    Resolves a category icon safely.
    Returns: (disk_path|None, raw_bytes|None, mimetype: str, etag: str|None)
    If served from MongoDB after an ephemeral restart, write-through caches it
    back to local disk so all future requests use OS sendfile speed.
    """
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return None, None, "image/png", None
    safe_name = os.path.basename(filename)

    candidate = None
    if static_root:
        icons_dir = os.path.abspath(os.path.join(static_root, "Icons"))
        candidate = os.path.abspath(os.path.join(icons_dir, safe_name))
        if not candidate.startswith(icons_dir + os.sep):
            return None, None, "image/png", None
        if os.path.isfile(candidate):
            return candidate, None, "image/png", None

    try:
        db = _get_db()
        doc = db[CATEGORIES_COLLECTION].find_one(
            {"icon_filename": safe_name},
            {"icon_bytes": 1},
        )
        if doc and doc.get("icon_bytes"):
            raw = bytes(doc["icon_bytes"])
            if candidate:
                try:
                    _safe_write_bytes(candidate, raw)
                    return candidate, None, "image/png", None
                except OSError:
                    pass
            return None, raw, "image/png", hashlib.md5(raw).hexdigest()
    except Exception:
        pass
    return None, None, "image/png", None


def fetch_photo_media(folder, filename, static_root):
    """
    Resolves a catalogue costume photo safely.
    Returns: (disk_path|None, raw_bytes|None, mimetype: str, etag: str|None)
    Write-through caches MongoDB blobs back to local disk for fast subsequent reads.
    """
    if not folder or not filename or ".." in folder or ".." in filename:
        return None, None, "image/webp", None
    if "/" in folder or "\\" in folder or "/" in filename or "\\" in filename:
        return None, None, "image/webp", None

    safe_folder = secure_filename(folder)
    safe_name = os.path.basename(filename)
    ext = os.path.splitext(safe_name)[1].lower()
    mime_map = {
        ".webp": "image/webp",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
    }
    mime = mime_map.get(ext, "application/octet-stream")

    candidate = None
    if static_root:
        base_dir = os.path.abspath(os.path.join(static_root, "Products", "Fancy", safe_folder))
        candidate = os.path.abspath(os.path.join(base_dir, safe_name))
        if not candidate.startswith(base_dir + os.sep):
            return None, None, mime, None
        if os.path.isfile(candidate):
            return candidate, None, mime, None

    try:
        db = _get_db()
        doc = db[PHOTOS_COLLECTION].find_one(
            {"_id": f"{safe_folder}/{safe_name}"},
            {"image_bytes": 1},
        )
        if doc and doc.get("image_bytes"):
            raw = bytes(doc["image_bytes"])
            if candidate:
                try:
                    _safe_write_bytes(candidate, raw)
                    invalidate_catalogue_cache(photos=True, folder=safe_folder)
                    return candidate, None, "image/webp", None
                except OSError:
                    pass
            return None, raw, "image/webp", hashlib.md5(raw).hexdigest()
    except Exception:
        pass
    return None, None, mime, None
