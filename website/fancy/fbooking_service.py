"""
fbooking_service.py - Core validation, catalog resolution, cycle isolation,
multi-contact customer merging, and financial integrity helpers for Fancy Dress bookings.
"""

import json
import os
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, date
from flask import current_app

from website.general.customer_manager import normalize_mobile, build_flexible_mobile_query


CATEGORY_ALIAS_MAP = {
    "bhagwan": "bhagwan",
    "bharatnatyam": "bharatnatyam",
    "bird": "bird",
    "birds": "bird",
    "bollywood": "bollywood",
    "cartoon": "cartoon",
    "character": "character",
    "choli": "choli",
    "christmas": "christmas",
    "domestic animal": "domestic animal",
    "domestic animals": "domestic animal",
    "flex": "flexi",
    "flexi": "flexi",
    "freedom fighter": "freedom fighter",
    "fruit": "fruit",
    "fruits": "fruit",
    "group": "group",
    "haloween": "haloween",
    "halloween": "haloween",
    "historical character": "historical character",
    "insect": "insects",
    "insects": "insects",
    "international": "international",
    "kediyu": "kediyu",
    "kediya": "kediyu",
    "mascot": "mascot",
    "mask": "mask",
    "mataji": "mataji",
    "mix": "mix",
    "mythological character": "mythological character",
    "national character": "national character",
    "nature": "nature",
    "other": "other",
    "others": "other",
    "profession": "profession",
    "properties": "properties",
    "regional": "regional",
    "rishimuni": "rishimuni",
    "super hero": "super hero",
    "superhero": "super hero",
    "tiranga": "tiranga",
    "vegetable": "vegetables",
    "vegetables": "vegetables",
    "water animal": "water animal",
    "water animals": "water animal",
    "wild animal": "wild animal",
    "wild animals": "wild animal",
}

STATIC_FOLDER_TO_CATEGORY = {
    "Bhagwan": "Bhagwan",
    "Birds": "Bird",
    "Bollywood": "Bollywood",
    "Cartoon": "Cartoon",
    "Christmas": "Christmas",
    "Domestic_Animals": "Domestic Animal",
    "Flexi": "Flexi",
    "Freedom_Fighter": "Freedom Fighter",
    "Fruits": "Fruit",
    "Halloween": "Haloween",
    "Insects": "Insects",
    "International": "International",
    "Mascot": "Mascot",
    "Mask": "Mask",
    "Mataji": "Mataji",
    "Nature": "Nature",
    "Others": "Other",
    "Profession": "Profession",
    "Regional": "Regional",
    "Rishimuni": "Rishimuni",
    "Superhero": "Super Hero",
    "Tiranga": "Tiranga",
    "Vegetables": "Vegetables",
    "Water_Animals": "Water Animal",
    "Wild_Animals": "Wild Animal",
}


CATEGORY_ICON_FILES = {
    "bhagwan": "bhagwan.png",
    "mataji": "mataji.png",
    "profession": "Proffesion.png",
    "freedom fighter": "Freedom Fighter.png",
    "regional": "Regional.png",
    "wild animal": "Wild Animal.png",
    "domestic animal": "Domestic Animal.png",
    "water animal": "Water Animal.png",
    "insects": "Insect.png",
    "bird": "Bird.png",
    "fruit": "Fruit.png",
    "vegetables": "Vegetable.png",
    "haloween": "Halloween.png",
    "christmas": "Christmas.png",
    "cartoon": "Cartoon.png",
    "super hero": "Superhero.png",
    "international": "International.png",
    "flexi": "Flex.png",
    "nature": "Nature.png",
    "tiranga": "Tiranga.png",
    "bollywood": "bollywood.png",
    "mascot": "Mascot.png",
    "mask": "Mask.png",
    "rishimuni": "Rishimuni.png",
    "other": "Other.png",
}


def get_category_icon_filename(cat_name):
    """Returns the exact static/Icons filename for a Fancy category, or '' if none."""
    key = normalize_category_key(cat_name)
    if key in CATEGORY_ICON_FILES:
        return CATEGORY_ICON_FILES[key]
    for part in str(cat_name or "").split(","):
        pkey = normalize_category_key(part)
        if pkey in CATEGORY_ICON_FILES:
            return CATEGORY_ICON_FILES[pkey]
    return ""


def normalize_category_key(cat_name):
    """Normalizes category names across Costume_Category_Master, Fancy_Inventory, and static folders."""
    if not cat_name:
        return ""
    cleaned = re.sub(r"[_-]+", " ", str(cat_name).strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return CATEGORY_ALIAS_MAP.get(cleaned, cleaned)


def category_tokens_match(raw_inv_category, target_category):
    """Matches single or multi-tag inventory categories (e.g., 'Cartoon Bird') against target category."""
    target_key = normalize_category_key(target_category)
    if not target_key:
        return False

    raw_str = str(raw_inv_category or "").strip()
    if not raw_str:
        return False

    if normalize_category_key(raw_str) == target_key:
        return True

    # Handle multi-category inventory strings like 'Cartoon Bird', 'Wild Animals Christmas'
    raw_low = re.sub(r"\s+", " ", raw_str.lower()).strip()
    for alias, canon in CATEGORY_ALIAS_MAP.items():
        if canon == target_key and re.search(rf"\b{re.escape(alias)}\b", raw_low):
            return True

    return False


def parse_booking_date_safe(val):
    """Parses date string or datetime to a date object; returns None if invalid."""
    if not val:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d-%m-%y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def dates_overlap(s1, e1, s2, e2):
    """Returns True if date intervals [s1, e1] and [s2, e2] overlap."""
    if not (s1 and e1 and s2 and e2):
        return False
    return s1 <= e2 and e1 >= s2


def normalize_and_validate_mobiles(raw_mobiles):
    """
    Validates and normalizes one or more mobile inputs.
    Accepts a single string, list of strings, or list of {'number': ..., 'is_primary': bool}.
    Returns list of {'number': '10digits', 'is_primary': bool} with exactly 1 primary.
    Raises ValueError on invalid format, duplicates after normalization, or empty list.
    """
    if raw_mobiles is None:
        raw_list = []
    elif isinstance(raw_mobiles, str):
        raw_list = [raw_mobiles] if raw_mobiles.strip() else []
    elif isinstance(raw_mobiles, list):
        raw_list = raw_mobiles
    else:
        raise ValueError("Invalid mobile numbers format.")

    normalized = []
    seen = set()
    primary_indices = []

    for item in raw_list:
        if isinstance(item, dict):
            raw_num = item.get("number") or item.get("mobile") or ""
            is_prim = bool(item.get("is_primary", False))
        else:
            raw_num = str(item or "")
            is_prim = False

        if not str(raw_num).strip():
            continue

        norm = normalize_mobile(raw_num)
        if not norm or len(norm) != 10 or not norm.isdigit():
            raise ValueError(f"Invalid mobile number '{raw_num}'. Each mobile must be a valid 10-digit number.")

        if norm in seen:
            raise ValueError(f"Duplicate mobile number detected after normalization: {norm}.")

        seen.add(norm)
        if is_prim:
            primary_indices.append(len(normalized))
        normalized.append({"number": norm, "is_primary": False})

    if not normalized:
        raise ValueError("At least one valid 10-digit mobile number is required.")

    chosen_primary = primary_indices[0] if primary_indices else 0
    normalized[chosen_primary]["is_primary"] = True
    return normalized


def normalize_and_validate_addresses(raw_addresses):
    """
    Validates and normalizes one or more addresses.
    Accepts a single string, list of strings, or list of {'text': ..., 'is_primary': bool}.
    Returns list of {'text': str, 'is_primary': bool} with exactly 1 primary.
    Raises ValueError if no usable address is provided.
    """
    if raw_addresses is None:
        raw_list = []
    elif isinstance(raw_addresses, str):
        raw_list = [raw_addresses] if raw_addresses.strip() else []
    elif isinstance(raw_addresses, list):
        raw_list = raw_addresses
    else:
        raise ValueError("Invalid addresses format.")

    normalized = []
    seen = set()
    primary_indices = []

    for item in raw_list:
        if isinstance(item, dict):
            raw_text = item.get("text") or item.get("address") or ""
            is_prim = bool(item.get("is_primary", False))
        else:
            raw_text = str(item or "")
            is_prim = False

        cleaned = re.sub(r"\s+", " ", str(raw_text).strip())
        if not cleaned:
            continue

        dedup_key = cleaned.lower()
        if dedup_key in seen:
            if is_prim:
                for idx, entry in enumerate(normalized):
                    if entry["text"].lower() == dedup_key:
                        primary_indices.append(idx)
            continue

        seen.add(dedup_key)
        if is_prim:
            primary_indices.append(len(normalized))
        normalized.append({"text": cleaned, "is_primary": False})

    if not normalized:
        raise ValueError("At least one valid address is required.")

    chosen_primary = primary_indices[0] if primary_indices else 0
    normalized[chosen_primary]["is_primary"] = True
    return normalized


def extract_customer_mobiles(doc):
    """Backward-compatible helper returning normalized mobile list from any customer/booking doc."""
    if not doc:
        return []
    result = []
    seen = set()

    raw_list = doc.get("mobiles")
    if isinstance(raw_list, list):
        for item in raw_list:
            num = item.get("number") if isinstance(item, dict) else item
            is_prim = bool(item.get("is_primary")) if isinstance(item, dict) else False
            norm = normalize_mobile(num)
            if len(norm) == 10 and norm not in seen:
                seen.add(norm)
                result.append({"number": norm, "is_primary": is_prim})

    top_mob = normalize_mobile(doc.get("mobile"))
    if len(top_mob) == 10 and top_mob not in seen:
        seen.add(top_mob)
        result.insert(0, {"number": top_mob, "is_primary": not any(m["is_primary"] for m in result)})

    if result and not any(m["is_primary"] for m in result):
        result[0]["is_primary"] = True
    return result


def extract_customer_addresses(doc):
    """Backward-compatible helper returning normalized address list from any customer/booking doc."""
    if not doc:
        return []
    result = []
    seen = set()

    raw_list = doc.get("addresses")
    if isinstance(raw_list, list):
        for item in raw_list:
            txt = item.get("text") if isinstance(item, dict) else item
            is_prim = bool(item.get("is_primary")) if isinstance(item, dict) else False
            cleaned = re.sub(r"\s+", " ", str(txt or "").strip())
            if cleaned and cleaned.lower() not in seen:
                seen.add(cleaned.lower())
                result.append({"text": cleaned, "is_primary": is_prim})

    top_addr = re.sub(r"\s+", " ", str(doc.get("address") or doc.get("Address") or "").strip())
    if top_addr and top_addr.lower() not in seen:
        seen.add(top_addr.lower())
        result.insert(0, {"text": top_addr, "is_primary": not any(a["is_primary"] for a in result)})

    if result and not any(a["is_primary"] for a in result):
        result[0]["is_primary"] = True
    return result


def build_fancy_customer_mobile_query(mobile):
    """Builds a query matching legacy `mobile` formats and `mobiles.number` array entries."""
    norm = normalize_mobile(mobile)
    if not norm:
        return {"mobile": mobile}
    base_q = build_flexible_mobile_query(norm)
    clauses = list(base_q.get("$or", []))
    clauses.append({"mobiles.number": norm})
    clauses.append({"mobiles": norm})
    return {"$or": clauses}


def find_existing_fancy_customer(database, mobiles_list):
    """Finds an existing Fancy_Customers document matching any of the given normalized mobiles."""
    fcust_col = database["Fancy_Customers"]
    or_clauses = []
    for m in mobiles_list:
        num = m["number"] if isinstance(m, dict) else normalize_mobile(m)
        if not num:
            continue
        q = build_fancy_customer_mobile_query(num)
        or_clauses.extend(q.get("$or", [q]))

    if not or_clauses:
        return None
    return fcust_col.find_one({"$or": or_clauses})


def upsert_fancy_customer_from_booking(
    database,
    name,
    mobiles,
    addresses,
    school="",
    reference="",
    additional_info="",
):
    """
    Creates or updates a Fancy_Customers record without creating duplicate customers
    and without modifying any historical booking records.
    """
    fcust_col = database["Fancy_Customers"]
    primary_mobile = next((m["number"] for m in mobiles if m.get("is_primary")), mobiles[0]["number"])
    primary_address = next((a["text"] for a in addresses if a.get("is_primary")), addresses[0]["text"])

    existing = find_existing_fancy_customer(database, mobiles)
    now = datetime.utcnow()

    if existing:
        existing_mobiles = extract_customer_mobiles(existing)
        merged_mobiles = []
        seen_m = set()
        # Submitted mobiles take precedence for primary flag
        for m in mobiles:
            if m["number"] not in seen_m:
                seen_m.add(m["number"])
                merged_mobiles.append({"number": m["number"], "is_primary": bool(m["is_primary"])})
        for m in existing_mobiles:
            if m["number"] not in seen_m:
                seen_m.add(m["number"])
                merged_mobiles.append({"number": m["number"], "is_primary": False})
        if merged_mobiles and not any(m["is_primary"] for m in merged_mobiles):
            merged_mobiles[0]["is_primary"] = True

        existing_addresses = extract_customer_addresses(existing)
        merged_addresses = []
        seen_a = set()
        for a in addresses:
            key = a["text"].lower()
            if key not in seen_a:
                seen_a.add(key)
                merged_addresses.append({"text": a["text"], "is_primary": bool(a["is_primary"])})
        for a in existing_addresses:
            key = a["text"].lower()
            if key not in seen_a:
                seen_a.add(key)
                merged_addresses.append({"text": a["text"], "is_primary": False})
        if merged_addresses and not any(a["is_primary"] for a in merged_addresses):
            merged_addresses[0]["is_primary"] = True

        upd = {
            "name": name or existing.get("name", ""),
            "mobile": primary_mobile,
            "mobiles": merged_mobiles,
            "address": primary_address,
            "addresses": merged_addresses,
            "school": school if school else existing.get("school", ""),
            "updated_at": now,
        }
        if reference:
            upd["reference"] = reference
        elif existing.get("reference"):
            upd["reference"] = existing.get("reference")

        if additional_info:
            upd["additional_info"] = additional_info
        elif existing.get("additional_info"):
            upd["additional_info"] = existing.get("additional_info")

        fcust_col.update_one({"_id": existing["_id"]}, {"$set": upd})
        return existing["_id"], False

    new_doc = {
        "name": name,
        "mobile": primary_mobile,
        "mobiles": mobiles,
        "address": primary_address,
        "addresses": addresses,
        "school": school,
        "reference": reference,
        "additional_info": additional_info,
        "created_at": now,
        "updated_at": now,
    }
    res = fcust_col.insert_one(new_doc)
    return res.inserted_id, True


def _get_static_root():
    try:
        return os.path.join(current_app.root_path, "static")
    except RuntimeError:
        return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "static"))


_STATIC_ITEMS_CACHE = {"mtime": None, "root": None, "data": None}
_COLLECTION_NAMES_CACHE = {}  # db_name -> {"ts": float, "names": set}
_COLLECTION_NAMES_TTL_SECONDS = 60.0
_CYCLE_CATEGORIES_CACHE = {}  # (db_name, cycle_id) -> {"ts": float, "data": list}
_CYCLE_CATEGORIES_TTL_SECONDS = 120.0
_CATEGORY_CATALOG_CACHE = {}  # (db_name, cycle_id, cat_key) -> {"ts": float, "data": list}
_CATEGORY_CATALOG_TTL_SECONDS = 180.0
_ALL_PRODUCTS_MAP_CACHE = {}  # (db_name, cycle_id) -> {"ts": float, "data": dict}
_ALL_PRODUCTS_MAP_TTL_SECONDS = 180.0
_SCHOOLS_CACHE = {}  # db_name -> {"ts": float, "data": list}
_SCHOOLS_TTL_SECONDS = 120.0
_HIST_FREQ_CACHE = {"ts": 0.0, "db_name": None, "data": {}}
_HIST_FREQ_TTL_SECONDS = 300.0


def _db_name(database):
    return getattr(database, "name", None) or "default"


def _get_collection_names(database):
    """Returns cached set of collection names for the database (60s TTL)."""
    name = _db_name(database)
    now = time.monotonic()
    entry = _COLLECTION_NAMES_CACHE.get(name)
    if entry and (now - entry["ts"]) < _COLLECTION_NAMES_TTL_SECONDS:
        return entry["names"]
    names = set(database.list_collection_names())
    _COLLECTION_NAMES_CACHE[name] = {"ts": now, "names": names}
    return names


def invalidate_schools_cache(database):
    """Clears cached school dropdown options for the given database."""
    _SCHOOLS_CACHE.pop(_db_name(database), None)


def get_cached_schools(database):
    """
    Returns sorted school dropdown options sourced directly from the unified
    `Fancy_Schools` database (falling back to `School_Master` if empty).
    - Excludes obvious outside-Ahmedabad junk entries (`outside_ahmedabad=True`).
    - When a school brand appears in multiple areas, appends ` (Locality)` if the
      locality is not already in the name so admins can pick the exact branch.
    """
    name = _db_name(database)
    now = time.monotonic()
    entry = _SCHOOLS_CACHE.get(name)
    if entry and (now - entry["ts"]) < _SCHOOLS_TTL_SECONDS:
        return list(entry["data"])

    docs = list(
        database["Fancy_Schools"].find(
            {"outside_ahmedabad": {"$ne": True}},
            {"name": 1, "locality": 1},
        )
    )
    if docs:
        # Group by lowercase stripped name + basic core to detect multi-branch names
        from website.general.school_insights import _school_core_tokens
        core_counts = {}
        name_counts = {}
        prepared = []
        for d in docs:
            nm = str(d.get("name") or "").strip()
            if not nm:
                continue
            loc = str(d.get("locality") or "").strip()
            toks = tuple(sorted(_school_core_tokens(nm)))
            core_k = toks if toks else (nm.lower(),)
            core_counts[core_k] = core_counts.get(core_k, 0) + 1
            name_counts[nm.lower()] = name_counts.get(nm.lower(), 0) + 1
            prepared.append((nm, loc, core_k))

        seen_labels = set()
        schools = []
        for nm, loc, core_k in prepared:
            is_multi = (core_counts.get(core_k, 0) > 1) or (name_counts.get(nm.lower(), 0) > 1)
            if is_multi and loc and loc.lower() not in nm.lower():
                label = f"{nm} ({loc})"
            else:
                label = nm
            lk = label.lower()
            if lk not in seen_labels:
                seen_labels.add(lk)
                schools.append(label)
        schools.sort(key=lambda s: s.lower())
    else:
        schools = sorted(
            [x["name"] for x in database["School_Master"].find({}, {"name": 1}) if x.get("name")]
        )

    _SCHOOLS_CACHE[name] = {"ts": now, "data": schools}
    return list(schools)


def record_school_in_cache(database, school):
    clean = str(school or "").strip()
    if not clean or clean.lower() == "none":
        return
    name = _db_name(database)
    entry = _SCHOOLS_CACHE.get(name)
    if entry and clean not in entry["data"]:
        entry["data"].append(clean)
        entry["data"].sort()


def _load_static_fancy_items():
    """
    Loads static Fancy costume catalog items from static/fancy_descriptions.json
    and static/Products/Fancy/<sub>/ folders. Cached in memory by description mtime.
    Returns dict mapping canonical_category_key -> list of catalog item dicts.
    """
    static_root = _get_static_root()
    fancy_dir = os.path.join(static_root, "Products", "Fancy")
    desc_path = os.path.join(static_root, "fancy_descriptions.json")

    try:
        desc_mtime = os.path.getmtime(desc_path) if os.path.exists(desc_path) else -1
    except OSError:
        desc_mtime = -1

    if (
        _STATIC_ITEMS_CACHE["data"] is not None
        and _STATIC_ITEMS_CACHE["root"] == static_root
        and _STATIC_ITEMS_CACHE["mtime"] == desc_mtime
    ):
        return _STATIC_ITEMS_CACHE["data"]

    descriptions = {}
    if os.path.exists(desc_path):
        try:
            with open(desc_path, "r", encoding="utf-8") as fh:
                descriptions = json.load(fh)
        except Exception:
            descriptions = {}

    by_cat = {}
    for folder, cat_label in STATIC_FOLDER_TO_CATEGORY.items():
        cat_key = normalize_category_key(cat_label)
        folder_path = os.path.join(fancy_dir, folder)
        if not os.path.isdir(folder_path):
            continue

        raw_files = sorted(
            f for f in os.listdir(folder_path)
            if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
        )
        items = by_cat.setdefault(cat_key, [])
        for fname in raw_files:
            stem = os.path.splitext(fname)[0]
            clean = stem.replace("_", " ").replace("-", " ")
            # Match catalogue display naming (groutes.py): strip digits/symbols so 01_Krishna_01 -> Krishna, 12_Vishnu -> Vishnu
            clean = re.sub(r"[^a-zA-Z ]", "", clean)
            clean = re.sub(r"\s+", " ", clean).strip().title() or stem

            desc_key = f"{folder}/{fname}"
            desc_text = descriptions.get(desc_key, "")
            items.append({
                "dress": clean,
                "category": cat_label,
                "description": desc_text,
            })

    _STATIC_ITEMS_CACHE["mtime"] = desc_mtime
    _STATIC_ITEMS_CACHE["root"] = static_root
    _STATIC_ITEMS_CACHE["data"] = by_cat
    return by_cat


def get_cycle_categories(database, selected_cycle):
    """
    Returns sorted list of categories available in the currently selected cycle.
    Never scans older closed cycle booking collections or Fancy_Inventory.
    """
    selected_cycle_id = str(selected_cycle["_id"]) if selected_cycle else None
    cache_key = (_db_name(database), selected_cycle_id)
    now = time.monotonic()
    cached = _CYCLE_CATEGORIES_CACHE.get(cache_key)
    if cached and (now - cached["ts"]) < _CYCLE_CATEGORIES_TTL_SECONDS:
        return list(cached["data"])

    existing_cols = _get_collection_names(database)
    canon_to_label = {}

    for doc in database["Costume_Category_Master"].find({}, {"name": 1}):
        raw = str(doc.get("name") or "").strip()
        if raw:
            canon_to_label.setdefault(normalize_category_key(raw), raw)

    if "Fancy_Cycle_Products" in existing_cols and selected_cycle_id:
        for doc in database["Fancy_Cycle_Products"].find({"cycle_id": selected_cycle_id}, {"category": 1}):
            raw = str(doc.get("category") or "").strip()
            if raw:
                canon_to_label.setdefault(normalize_category_key(raw), raw.title())

    # Include categories already booked strictly inside the selected cycle only
    if selected_cycle and selected_cycle.get("collection_name"):
        col_name = selected_cycle["collection_name"]
        if col_name in existing_cols:
            for raw_cat in database[col_name].distinct("costume"):
                raw = str(raw_cat or "").strip()
                if raw:
                    for part in [p.strip() for p in raw.split(",") if p.strip()]:
                        canon_to_label.setdefault(normalize_category_key(part), part.title())

    result = sorted(set(canon_to_label.values()), key=lambda s: s.lower())
    _CYCLE_CATEGORIES_CACHE[cache_key] = {"ts": now, "data": result}
    return list(result)


def record_category_in_cache(database, selected_cycle, category):
    clean = str(category or "").strip()
    if not clean:
        return
    cycle_id = str(selected_cycle["_id"]) if selected_cycle else None
    cache_key = (_db_name(database), cycle_id)
    cached = _CYCLE_CATEGORIES_CACHE.get(cache_key)
    if cached:
        target_key = normalize_category_key(clean)
        if not any(normalize_category_key(c) == target_key for c in cached["data"]):
            cached["data"].append(clean)
            cached["data"].sort(key=lambda s: s.lower())


def invalidate_product_catalog_cache(category=None, database=None, cycle_id=None, clear_history=False):
    if clear_history:
        _HIST_FREQ_CACHE["ts"] = 0.0
        _HIST_FREQ_CACHE["db_name"] = None
        _HIST_FREQ_CACHE["data"] = {}
    if category is None:
        _CATEGORY_CATALOG_CACHE.clear()
        _ALL_PRODUCTS_MAP_CACHE.clear()
        if clear_history:
            _CYCLE_CATEGORIES_CACHE.clear()
            _COLLECTION_NAMES_CACHE.clear()
        return

    cat_key = normalize_category_key(category)
    db_n = _db_name(database) if database is not None else None
    for k in list(_CATEGORY_CATALOG_CACHE.keys()):
        if k[2] == cat_key and (db_n is None or k[0] == db_n) and (cycle_id is None or k[1] == str(cycle_id)):
            _CATEGORY_CATALOG_CACHE.pop(k, None)
    for k in list(_ALL_PRODUCTS_MAP_CACHE.keys()):
        if (db_n is None or k[0] == db_n) and (cycle_id is None or k[1] == str(cycle_id)):
            _ALL_PRODUCTS_MAP_CACHE.pop(k, None)


def record_product_in_catalog_cache(database, selected_cycle, category, dress):
    """Incrementally inserts a newly added product into in-memory caches without re-scanning MongoDB."""
    clean_dress = re.sub(r"\s+", " ", str(dress or "").strip())
    cat_key = normalize_category_key(category)
    if not clean_dress or not cat_key:
        return
    db_n = _db_name(database)
    cycle_id = str(selected_cycle["_id"]) if selected_cycle else None

    cat_entry = _CATEGORY_CATALOG_CACHE.get((db_n, cycle_id, cat_key))
    if cat_entry:
        if not any(it["dress"].lower() == clean_dress.lower() for it in cat_entry["data"]):
            cat_entry["data"].append({
                "dress": clean_dress,
                "category": category,
                "description": "",
                "cycle_id": cycle_id,
            })
            cat_entry["data"].sort(key=lambda x: x["dress"].lower())

    map_entry = _ALL_PRODUCTS_MAP_CACHE.get((db_n, cycle_id))
    if map_entry:
        bucket = map_entry["data"].setdefault(cat_key, [])
        if not any(str(d).lower() == clean_dress.lower() for d in bucket):
            bucket.append(clean_dress)
            bucket.sort(key=lambda s: s.lower())


def get_last_entry_dates(database, selected_cycle):
    """
    Returns {'start_date': 'YYYY-MM-DD', 'end_date': 'YYYY-MM-DD'} of the most recently
    entered booking in the selected cycle (or empty strings if none exist).
    """
    result = {"start_date": "", "end_date": ""}
    if not selected_cycle or not selected_cycle.get("collection_name"):
        return result

    col_name = selected_cycle["collection_name"]
    existing_cols = _get_collection_names(database)
    if col_name not in existing_cols:
        return result

    try:
        doc = database[col_name].find_one(
            {},
            {"start_date": 1, "end_date": 1},
            sort=[("timestamp", -1), ("_id", -1)],
        )
        if not doc:
            return result
        sd = parse_booking_date_safe(doc.get("start_date"))
        ed = parse_booking_date_safe(doc.get("end_date"))
        if sd:
            result["start_date"] = sd.strftime("%Y-%m-%d")
        if ed:
            result["end_date"] = ed.strftime("%Y-%m-%d")
        elif sd:
            result["end_date"] = result["start_date"]
    except Exception:
        pass
    return result


def _product_variant_key(name):
    """
    Produces a strict variant-matching key for grouping different spellings/suffixes
    of the same product name without collapsing distinct costumes (e.g. Raja Ram vs Vanvasi Ram).
    """
    s = re.sub(r"[_/\-]+", " ", str(name or "").strip().lower())
    s = re.sub(r"\bsize(?:\s+\d+)?\s*$", "", s).strip()
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    for suffix in (" dress", " costume", " outfit", " bhagwan"):
        if s.endswith(suffix) and len(s) > len(suffix) + 1:
            s = s[:-len(suffix)].strip()
    if s.endswith("ji") and len(s) > 4:
        s = s[:-2].strip()
    return s.replace(" ", "")


def _clean_display_case(name):
    """Capitalizes word starts while preserving existing uppercase acronyms (e.g. APJ, BR)."""
    return re.sub(r"\b([a-z])", lambda m: m.group(1).upper(), str(name or "").strip())


def _get_historical_product_frequencies(database):
    """
    Scans Fancy cycle collections to count how frequently each raw product name appears
    under each (category_key, variant_key), returning {(cat_key, variant_key): Counter({name: count})}.
    """
    now = time.monotonic()
    db_n = _db_name(database)
    if (
        _HIST_FREQ_CACHE["data"]
        and _HIST_FREQ_CACHE["db_name"] == db_n
        and (now - _HIST_FREQ_CACHE["ts"]) < _HIST_FREQ_TTL_SECONDS
    ):
        return _HIST_FREQ_CACHE["data"]

    from website.fancy.fnormalizer import parse_item_string, ACCESSORY_KEYWORDS

    existing_cols = _get_collection_names(database)
    cycle_cols = []
    if "fancy_cycles" in existing_cols:
        for c in database["fancy_cycles"].find({}, {"collection_name": 1}):
            cn = c.get("collection_name")
            if cn and cn in existing_cols and cn not in cycle_cols:
                cycle_cols.append(cn)

    counts = defaultdict(Counter)
    for col_name in cycle_cols:
        try:
            cursor = database[col_name].find({}, {"costume": 1, "details": 1, "products": 1})
        except Exception:
            continue
        for b in cursor:
            prods = b.get("products")
            if isinstance(prods, list) and prods:
                for p in prods:
                    if not isinstance(p, dict):
                        continue
                    raw_d = re.sub(r"\s+", " ", str(p.get("dress") or "").strip())
                    if not raw_d:
                        continue
                    cat_k = normalize_category_key(p.get("category") or b.get("costume"))
                    vk = _product_variant_key(raw_d)
                    if cat_k and vk:
                        counts[(cat_k, vk)][_clean_display_case(raw_d)] += 1
            elif b.get("details"):
                cat_k = normalize_category_key(b.get("costume"))
                if not cat_k:
                    continue
                raw_det = str(b.get("details")).strip()
                if "+" in raw_det:
                    segs = [s.strip() for s in raw_det.split("+") if s.strip()]
                elif "," in raw_det:
                    segs = [s.strip() for s in raw_det.split(",") if s.strip()]
                else:
                    segs = [raw_det]
                for seg in segs:
                    pname, _, _ = parse_item_string(seg)
                    if not pname or len(pname) > 40 or any(acc in pname.lower() for acc in ACCESSORY_KEYWORDS):
                        continue
                    vk = _product_variant_key(pname)
                    if vk:
                        counts[(cat_k, vk)][_clean_display_case(pname)] += 1

    _HIST_FREQ_CACHE["ts"] = now
    _HIST_FREQ_CACHE["db_name"] = db_n
    _HIST_FREQ_CACHE["data"] = counts
    return counts


def get_all_cycle_products_map(database, selected_cycle):
    """
    Returns {normalized_category_key: [sorted dress names]} for the entire cycle
    in ONE batched pass instead of hitting MongoDB once per category dropdown.
    Cached in memory for 180 seconds and updated incrementally when products are added.
    """
    selected_cycle_id = str(selected_cycle["_id"]) if selected_cycle else None
    db_n = _db_name(database)
    cache_key = (db_n, selected_cycle_id)
    now = time.monotonic()
    cached = _ALL_PRODUCTS_MAP_CACHE.get(cache_key)
    if cached and (now - cached["ts"]) < _ALL_PRODUCTS_MAP_TTL_SECONDS:
        return cached["data"]

    existing_cols = _get_collection_names(database)
    buckets = defaultdict(list)
    seen_names = defaultdict(set)
    seen_vks = defaultdict(set)

    def _add(cat_key, dress_name, track_vk=True):
        if not cat_key:
            return
        clean_name = re.sub(r"\s+", " ", str(dress_name or "").strip())
        if not clean_name:
            return
        low = clean_name.lower()
        vk = _product_variant_key(clean_name)
        if low in seen_names[cat_key] or (track_vk and vk and vk in seen_vks[cat_key]):
            return
        seen_names[cat_key].add(low)
        if track_vk and vk:
            seen_vks[cat_key].add(vk)
        buckets[cat_key].append(clean_name)

    # 0. Persistent Product Master (single scan for all categories)
    if "Costume_Product_Master" in existing_cols:
        for doc in database["Costume_Product_Master"].find({}, {"category_key": 1, "category": 1, "dress": 1, "name": 1}):
            ck = doc.get("category_key") or normalize_category_key(doc.get("category"))
            _add(ck, doc.get("dress") or doc.get("name"))

    # 1. Cycle-scoped custom products (single scan)
    if "Fancy_Cycle_Products" in existing_cols and selected_cycle_id:
        for doc in database["Fancy_Cycle_Products"].find({"cycle_id": selected_cycle_id}, {"category": 1, "dress": 1, "name": 1}):
            ck = normalize_category_key(doc.get("category"))
            _add(ck, doc.get("dress") or doc.get("name"))

    # 2. Historical frequency map (already cached in memory for 5 min)
    hist_counts = _get_historical_product_frequencies(database)

    # 3. Static catalog items (cached in memory)
    static_map = _load_static_fancy_items()
    for ck, st_items in static_map.items():
        for st_item in st_items:
            cat_dress = st_item.get("dress") or ""
            vk = _product_variant_key(cat_dress)
            freq = hist_counts.get((ck, vk))
            chosen_name = freq.most_common(1)[0][0] if freq else cat_dress
            _add(ck, chosen_name)

    # 4. Recurring historical names (>= 2 occurrences)
    for (ck, vk), freq in hist_counts.items():
        if ck and vk and vk not in seen_vks[ck] and sum(freq.values()) >= 2:
            _add(ck, freq.most_common(1)[0][0])

    # 5. Selected cycle bookings (single scan)
    if selected_cycle and selected_cycle.get("collection_name"):
        col_name = selected_cycle["collection_name"]
        if col_name in existing_cols:
            for b in database[col_name].find({}, {"products": 1, "costume": 1, "details": 1}):
                prods = b.get("products")
                if isinstance(prods, list) and prods:
                    for p in prods:
                        if isinstance(p, dict):
                            _add(normalize_category_key(p.get("category")), p.get("dress"))
                elif b.get("costume") and b.get("details"):
                    _add(normalize_category_key(b.get("costume")), b.get("details"))

    result = {ck: sorted(vals, key=lambda s: s.lower()) for ck, vals in buckets.items()}
    _ALL_PRODUCTS_MAP_CACHE[cache_key] = {"ts": now, "data": result}
    return result


def get_cycle_catalog_for_category(database, selected_cycle, category, start_date=None, end_date=None, exclude_booking_id=None):
    """
    Returns respective product/dress options for a given category in the selected cycle.
    Uses exact staff-added master names, catalogue names, and picks the most frequently
    occurring product name from previous collections when variants exist (without replacing
    catalogue names with synthetic fnormalizer aliases like 'Lord Vishnu').
    """
    selected_cycle_id = str(selected_cycle["_id"]) if selected_cycle else None
    target_key = normalize_category_key(category)
    if not target_key:
        return []

    cache_key = (_db_name(database), selected_cycle_id, target_key)
    now = time.monotonic()
    cached = _CATEGORY_CATALOG_CACHE.get(cache_key)
    if cached and (now - cached["ts"]) < _CATEGORY_CATALOG_TTL_SECONDS:
        return list(cached["data"])

    existing_cols = _get_collection_names(database)
    seen_names = set()
    seen_variant_keys = set()
    items = []

    def _add_item(dress_name, description="", track_vk=True):
        clean_name = re.sub(r"\s+", " ", str(dress_name or "").strip())
        if not clean_name:
            return
        key = clean_name.lower()
        vk = _product_variant_key(clean_name)
        if key in seen_names or (track_vk and vk and vk in seen_variant_keys):
            return
        seen_names.add(key)
        if track_vk and vk:
            seen_variant_keys.add(vk)
        items.append({
            "dress": clean_name,
            "category": category,
            "description": description,
            "cycle_id": selected_cycle_id,
        })

    # 0. Persistent Product Master (explicitly added by staff per category)
    if "Costume_Product_Master" in existing_cols:
        for doc in database["Costume_Product_Master"].find(
            {"$or": [{"category_key": target_key}, {"category_key": {"$exists": False}}]}
        ):
            if doc.get("category_key") == target_key or normalize_category_key(doc.get("category")) == target_key:
                _add_item(doc.get("dress") or doc.get("name"), doc.get("description", ""))

    # 1. Cycle-scoped custom products if present
    if "Fancy_Cycle_Products" in existing_cols and selected_cycle_id:
        for doc in database["Fancy_Cycle_Products"].find({"cycle_id": selected_cycle_id}):
            if category_tokens_match(doc.get("category"), category):
                _add_item(doc.get("dress") or doc.get("name"))

    # Historical frequency map across cycle collections for picking the most common spelling
    hist_counts = _get_historical_product_frequencies(database)

    # 2. Static Fancy catalog dresses: prefer most-frequent historical name if present, else exact catalogue name
    static_map = _load_static_fancy_items()
    for st_item in static_map.get(target_key, []):
        cat_dress = st_item.get("dress") or ""
        vk = _product_variant_key(cat_dress)
        freq = hist_counts.get((target_key, vk))
        chosen_name = freq.most_common(1)[0][0] if freq else cat_dress
        _add_item(chosen_name, st_item.get("description", ""))

    # 3. Clean recurring historical names (>= 2 occurrences) not already represented by static items
    for (ck, vk), freq in hist_counts.items():
        if ck == target_key and vk and vk not in seen_variant_keys and sum(freq.values()) >= 2:
            _add_item(freq.most_common(1)[0][0])

    # 4. Dresses entered in the currently selected cycle under this category
    if selected_cycle and selected_cycle.get("collection_name"):
        col_name = selected_cycle["collection_name"]
        if col_name in existing_cols:
            for b in database[col_name].find({}, {"products": 1, "costume": 1, "details": 1}):
                prods = b.get("products")
                if isinstance(prods, list) and prods:
                    for p in prods:
                        if isinstance(p, dict) and normalize_category_key(p.get("category")) == target_key:
                            _add_item(p.get("dress"))
                elif normalize_category_key(b.get("costume")) == target_key and b.get("details"):
                    _add_item(b.get("details"))

    items.sort(key=lambda x: x["dress"].lower())
    _CATEGORY_CATALOG_CACHE[cache_key] = {"ts": now, "data": items}
    return list(items)


_KNOWN_MASTER_PRODUCTS = set()  # {(db_name, cat_key, dress_key)}


def upsert_product_to_master(database, category, dress):
    """
    Persists a product/dress under its normalized category into Costume_Product_Master
    so newly added products remain available in that category's dropdown across bookings.
    """
    clean_cat = re.sub(r"\s+", " ", str(category or "").strip())
    clean_dress = re.sub(r"\s+", " ", str(dress or "").strip())
    cat_key = normalize_category_key(clean_cat)
    if not cat_key or not clean_dress:
        raise ValueError("Both category and product name are required.")

    dress_key = clean_dress.lower()
    memo_key = (_db_name(database), cat_key, dress_key)
    if memo_key in _KNOWN_MASTER_PRODUCTS:
        return {
            "category": clean_cat,
            "dress": clean_dress,
            "created": False,
        }

    res = database["Costume_Product_Master"].update_one(
        {"category_key": cat_key, "dress_key": dress_key},
        {
            "$setOnInsert": {
                "category": clean_cat,
                "category_key": cat_key,
                "dress": clean_dress,
                "dress_key": dress_key,
                "created_at": datetime.utcnow(),
            }
        },
        upsert=True,
    )
    _KNOWN_MASTER_PRODUCTS.add(memo_key)
    if res.upserted_id:
        # Only invalidate that category's entry — NEVER wipe historical booking frequencies
        invalidate_product_catalog_cache(category=clean_cat, database=database, clear_history=False)
    return {
        "category": clean_cat,
        "dress": clean_dress,
        "created": bool(res.upserted_id),
    }


def validate_and_resolve_booking_products(
    database,
    selected_cycle,
    raw_products,
    start_date,
    end_date,
    submitted_cycle_id=None,
    exclude_booking_id=None,
    pricing_mode=None,
    overall_amount=None,
):
    """
    Server-side validation of all products in a multi-product Fancy booking.
    Verifies category validity, non-empty product name, cycle ownership,
    duplicate restriction, and computes line_total & booking total_price server-side
    without inventory coupling or product codes. Supports both per-product ('per_item')
    and single overall booking ('overall') pricing modes.
    """
    if not selected_cycle:
        raise ValueError("No active or selected Fancy booking cycle found.")

    selected_cycle_id = str(selected_cycle["_id"])

    if submitted_cycle_id and str(submitted_cycle_id).strip() != selected_cycle_id:
        raise ValueError("Cycle mismatch: submitted cycle does not match the selected active cycle.")

    req_start = parse_booking_date_safe(start_date)
    req_end = parse_booking_date_safe(end_date)
    if not req_start or not req_end:
        raise ValueError("Valid start date and end date are required.")
    if req_start > req_end:
        raise ValueError("End date must be on or after the start date.")

    if not isinstance(raw_products, list) or len(raw_products) == 0:
        raise ValueError("At least one product must be added to the booking.")

    valid_categories = get_cycle_categories(database, selected_cycle)
    valid_cat_keys = {normalize_category_key(c): c for c in valid_categories}

    mode = str(pricing_mode or "per_item").strip().lower()
    is_overall_mode = mode in ("overall", "total")

    if is_overall_mode:
        try:
            overall_val = float(overall_amount if overall_amount not in ("", None) else 0)
        except (TypeError, ValueError):
            raise ValueError("Invalid overall amount.")
        if overall_val < 0:
            raise ValueError("Overall amount cannot be negative.")
    else:
        overall_val = None

    resolved_products = []
    seen_line_keys = set()

    for idx, item in enumerate(raw_products, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Product #{idx}: Invalid product payload.")

        item_cycle_id = item.get("cycle_id")
        if item_cycle_id and str(item_cycle_id).strip() != selected_cycle_id:
            raise ValueError(f"Product #{idx}: Product belongs to an incorrect cycle.")

        raw_cat = str(item.get("category") or "").strip()
        if not raw_cat:
            raise ValueError(f"Product #{idx}: Category is required.")

        cat_key = normalize_category_key(raw_cat)
        if cat_key not in valid_cat_keys:
            raise ValueError(f"Product #{idx}: Invalid category '{raw_cat}' for selected cycle.")
        canonical_cat = valid_cat_keys[cat_key]

        raw_dress = re.sub(r"\s+", " ", str(item.get("dress") or "").strip())
        if not raw_dress:
            raise ValueError(f"Product #{idx}: Product / dress selection is required.")

        details = str(item.get("details") or "").strip()

        try:
            qty = int(item.get("quantity", 1))
        except (TypeError, ValueError):
            raise ValueError(f"Product #{idx}: Invalid quantity.")
        if qty < 1:
            raise ValueError(f"Product #{idx}: Quantity must be at least 1.")

        line_key = (cat_key, raw_dress.lower(), details.lower())
        if line_key in seen_line_keys:
            raise ValueError(
                f"Product #{idx}: Duplicate product '{raw_dress}' in category '{canonical_cat}'. Increase quantity instead."
            )
        seen_line_keys.add(line_key)

        if is_overall_mode:
            unit_price = 0.0
            line_total = 0.0
        else:
            raw_unit_price = item.get("unit_price", item.get("price", 0))
            try:
                unit_price = float(raw_unit_price if raw_unit_price not in ("", None) else 0)
            except (TypeError, ValueError):
                raise ValueError(f"Product #{idx}: Invalid price value.")
            if unit_price < 0:
                raise ValueError(f"Product #{idx}: Price cannot be negative.")
            line_total = round(unit_price * qty, 2)

        resolved_products.append({
            "category": canonical_cat,
            "dress": raw_dress,
            "quantity": qty,
            "unit_price": round(unit_price, 2),
            "line_total": line_total,
            "details": details,
        })

    if is_overall_mode:
        total_price = round(overall_val, 2)
    else:
        total_price = round(sum(p["line_total"] for p in resolved_products), 2)
    return resolved_products, total_price


def compute_booking_financials(booking_doc):
    """
    Computes total_price, amount_paid, and remaining_balance from persisted booking data.
    Backward-compatible with legacy single-product Fancy bookings and supports overall pricing.
    """
    if not booking_doc:
        return {"total_price": 0.0, "amount_paid": 0.0, "remaining_balance": 0.0}

    products = booking_doc.get("products")
    pricing_mode = str(booking_doc.get("pricing_mode") or "").strip().lower()
    stored_total = round(float(booking_doc.get("total_price", booking_doc.get("price", 0)) or 0), 2)

    if pricing_mode in ("overall", "total"):
        total_price = stored_total
    elif isinstance(products, list) and len(products) > 0:
        products_sum = round(
            sum(
                float(p.get("line_total", float(p.get("unit_price", 0) or 0) * int(p.get("quantity", 1) or 1)) or 0)
                for p in products if isinstance(p, dict)
            ),
            2,
        )
        total_price = stored_total if (products_sum == 0 and stored_total > 0) else products_sum
    else:
        total_price = stored_total

    payments = booking_doc.get("payments")
    if isinstance(payments, list) and len(payments) > 0:
        amount_paid = round(sum(float(pm.get("amount", 0) or 0) for pm in payments if isinstance(pm, dict)), 2)
    else:
        amount_paid = round(float(booking_doc.get("amount_paid", booking_doc.get("given_price", 0)) or 0), 2)

    remaining_balance = round(max(0.0, total_price - amount_paid), 2)
    return {
        "total_price": total_price,
        "amount_paid": amount_paid,
        "remaining_balance": remaining_balance,
    }


def build_legacy_summary_fields(resolved_products):
    """
    Builds backward-compatible `costume` and `details` summary strings
    for legacy views (fancy_listing, fancy_calendar, navaratri search, analytics).
    """
    categories = []
    seen_cats = set()
    detail_parts = []
    for p in resolved_products:
        cat = p["category"]
        if cat.lower() not in seen_cats:
            seen_cats.add(cat.lower())
            categories.append(cat)

        part = f"{p['dress']}"
        if int(p.get("quantity", 1)) > 1:
            part += f" * {int(p['quantity'])}"
        if p.get("details"):
            part += f" - {p['details']}"
        detail_parts.append(part)

    return ", ".join(categories), " + ".join(detail_parts)


def hydrate_bookings_with_customers(database, bookings):
    """
    Overlays latest customer profile details from Fancy_Customers onto a list of
    booking dicts in a single batched MongoDB query (no N+1 queries).
    Preserves all order fields (products, prices, dates, payments, status) untouched.
    """
    if not bookings:
        return bookings

    from bson.objectid import ObjectId

    fcust_col = database["Fancy_Customers"]

    cust_ids = []
    seen_cids = set()
    mobiles_set = set()

    for b in bookings:
        cid = b.get("customer_id")
        if cid:
            cid_str = str(cid).strip()
            if cid_str and cid_str not in seen_cids:
                try:
                    cust_ids.append(ObjectId(cid_str))
                    seen_cids.add(cid_str)
                except Exception:
                    pass
        for m in extract_customer_mobiles(b):
            num = m.get("number")
            if num:
                mobiles_set.add(num)

    or_clauses = []
    if cust_ids:
        or_clauses.append({"_id": {"$in": cust_ids}})
    if mobiles_set:
        m_list = list(mobiles_set)
        m_variants = []
        for m in m_list:
            m_variants.append(m)
            m_variants.append(f"+91{m}")
            m_variants.append(f"91{m}")
            m_variants.append(f"0{m}")
            if m.isdigit():
                m_variants.append(int(m))
        or_clauses.append({"mobile": {"$in": m_variants}})
        or_clauses.append({"mobiles.number": {"$in": m_list}})
        or_clauses.append({"mobiles": {"$in": m_variants}})

    by_id = {}
    by_mobile = {}
    if or_clauses:
        proj = {
            "name": 1, "Name": 1,
            "mobile": 1, "mobiles": 1,
            "address": 1, "Address": 1, "addresses": 1,
            "school": 1, "reference": 1,
            "updated_at": 1,
        }
        # Oldest first so the most recently updated profile wins on any shared mobile
        for c in fcust_col.find({"$or": or_clauses}, proj).sort("updated_at", 1):
            by_id[str(c["_id"])] = c
            for m in extract_customer_mobiles(c):
                num = m.get("number")
                if num:
                    by_mobile[num] = c

    for b in bookings:
        cust = None
        cid = b.get("customer_id")
        if cid and str(cid).strip() in by_id:
            cust = by_id[str(cid).strip()]
        if cust is None:
            for m in extract_customer_mobiles(b):
                num = m.get("number")
                if num and num in by_mobile:
                    cust = by_mobile[num]
                    break

        if cust:
            b["customer_id"] = str(cust["_id"])
            c_name = (cust.get("name") or cust.get("Name") or "").strip()
            if c_name:
                b["name"] = c_name
            c_mobiles = extract_customer_mobiles(cust)
            if c_mobiles:
                b["mobiles"] = c_mobiles
                b["mobile"] = next(
                    (m["number"] for m in c_mobiles if m.get("is_primary")),
                    c_mobiles[0]["number"],
                )
            c_addrs = extract_customer_addresses(cust)
            if c_addrs:
                b["addresses"] = c_addrs
                b["address"] = next(
                    (a["text"] for a in c_addrs if a.get("is_primary")),
                    c_addrs[0]["text"],
                )
            c_school = (cust.get("school") or "").strip()
            if c_school:
                b["school"] = c_school
            c_ref = (cust.get("reference") or "").strip()
            if c_ref:
                b["reference"] = c_ref
            b["customer_synced"] = True
        else:
            b_mobiles = extract_customer_mobiles(b)
            if b_mobiles:
                b["mobiles"] = b_mobiles
                b["mobile"] = next(
                    (m["number"] for m in b_mobiles if m.get("is_primary")),
                    b_mobiles[0]["number"],
                )
            b_addrs = extract_customer_addresses(b)
            if b_addrs:
                b["addresses"] = b_addrs
                b["address"] = next(
                    (a["text"] for a in b_addrs if a.get("is_primary")),
                    b_addrs[0]["text"],
                )
            b["customer_synced"] = False

    return bookings
