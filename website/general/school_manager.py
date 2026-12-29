"""
Centralized School Database Manager for Fancy Dress (`Fancy_Schools`).

Mirrors `customer_manager.py` for customers:
- Unites all schools across `School_Master` and every Fancy cycle collection
  into the single centralized `Fancy_Schools` master collection.
- Uses `clean_school_name` from `fnormalizer.py` so typos/aliases
  (e.g., 'Jay Somanth School' -> 'Jay Somnath', 'nelson' -> 'Nelson School')
  consolidate cleanly while preserving original spellings in `aliases`.
- Keeps `School_Master` synced so the booking form autocomplete continues to work seamlessly.
"""

import re
from datetime import datetime
from pymongo import UpdateOne

from website.fancy.fnormalizer import clean_school_name, SCHOOL_ALIAS_MAP

_NON_SCHOOL_MARKERS = {
    "", "-", "none", "not available", "na", "n/a", "nil", "no",
    "unknown", "office", "walk-in customer", "walk-in", "walkin", "null",
}

_KEY_STRIP_RE = re.compile(r"[^a-z0-9]+")


def normalize_school_key(raw_school):
    """Returns a lowercase alphanumeric deduplication key for a school name."""
    if not raw_school:
        return ""
    cleaned, is_walkin = clean_school_name(raw_school)
    if is_walkin:
        return ""
    low = cleaned.strip().lower()
    if low in _NON_SCHOOL_MARKERS:
        return ""
    return _KEY_STRIP_RE.sub("", low)


def normalize_school_display(raw_school):
    """Returns (canonical_display_name, is_valid_school)."""
    if not raw_school:
        return "", False
    raw_str = re.sub(r"\s+", " ", str(raw_school)).strip()
    if raw_str.lower() in _NON_SCHOOL_MARKERS:
        return "", False
    canonical, is_walkin = clean_school_name(raw_str)
    if is_walkin or not canonical or canonical.strip().lower() in _NON_SCHOOL_MARKERS:
        return "", False
    return re.sub(r"\s+", " ", canonical).strip(), True


def _merge_aliases(existing_aliases, new_names, canonical_name):
    """Returns a sorted deduplicated list of alternate raw spellings (excluding canonical)."""
    canon_low = (canonical_name or "").strip().lower()
    seen = set()
    result = []
    for item in list(existing_aliases or []) + list(new_names or []):
        s = re.sub(r"\s+", " ", str(item or "")).strip()
        if not s:
            continue
        sl = s.lower()
        if sl == canon_low or sl in _NON_SCHOOL_MARKERS or sl in seen:
            continue
        seen.add(sl)
        result.append(s)
    return sorted(result)


def sync_all_fancy_schools(target_db=None):
    """
    Unites all school records from `School_Master` and all Fancy cycle collections
    into `Fancy_Schools` using bulk operations. Preserves admin-edited metadata
    (address, locality, contact details, board, school_type, notes, geo).
    """
    from website.general.db import db as default_db
    database = target_db if target_db is not None else default_db

    fschools_col = database["Fancy_Schools"]

    # Gather existing Fancy_Schools docs and build lookup by canonical_key and aliases
    existing_by_key = {}
    alias_to_key = {}
    try:
        for doc in fschools_col.find():
            key = doc.get("canonical_key") or normalize_school_key(doc.get("name"))
            if not key:
                continue
            existing_by_key[key] = doc
            if doc.get("name"):
                alias_to_key[doc["name"].strip().lower()] = key
            for al in (doc.get("aliases") or []):
                if al:
                    alias_to_key[str(al).strip().lower()] = key
    except Exception as e:
        print(f"[SCHOOL SYNC ERROR] Fetching existing Fancy_Schools: {e}", flush=True)

    # Also preload SCHOOL_ALIAS_MAP targets
    for raw_al, canon in SCHOOL_ALIAS_MAP.items():
        ck = _KEY_STRIP_RE.sub("", canon.strip().lower())
        if ck:
            alias_to_key.setdefault(raw_al.strip().lower(), ck)

    # Collect raw school names from School_Master and all fancy_cycles
    raw_entries = {}  # canonical_key -> {"name": str, "raw_names": set(), "updated_at": datetime}

    def _register(raw_name, updated_at=None):
        raw_clean = re.sub(r"\s+", " ", str(raw_name or "")).strip()
        if not raw_clean or raw_clean.lower() in _NON_SCHOOL_MARKERS:
            return
        canon, is_valid = normalize_school_display(raw_clean)
        if not is_valid:
            return
        key = alias_to_key.get(raw_clean.lower()) or _KEY_STRIP_RE.sub("", canon.lower())
        if not key:
            return
        if key not in raw_entries:
            existing_doc = existing_by_key.get(key)
            chosen_name = (existing_doc.get("name") if existing_doc and existing_doc.get("name") else canon)
            raw_entries[key] = {
                "name": chosen_name,
                "raw_names": {raw_clean},
                "updated_at": updated_at or datetime.utcnow(),
            }
        else:
            raw_entries[key]["raw_names"].add(raw_clean)
            if updated_at and (raw_entries[key]["updated_at"] is None or updated_at > raw_entries[key]["updated_at"]):
                raw_entries[key]["updated_at"] = updated_at

    # 1. Read School_Master
    try:
        for doc in database["School_Master"].find({}, {"name": 1}):
            _register(doc.get("name"))
    except Exception as e:
        print(f"[SCHOOL SYNC NOTICE] School_Master scan: {e}", flush=True)

    # 2. Read all Fancy cycle collections
    f_collections = []
    try:
        for c in database["fancy_cycles"].find({}, {"collection_name": 1, "created_at": 1}).sort("created_at", 1):
            col_name = c.get("collection_name")
            if col_name and col_name not in f_collections:
                f_collections.append(col_name)
    except Exception as e:
        print(f"[SCHOOL SYNC NOTICE] fancy_cycles query: {e}", flush=True)

    existing_cols = set()
    try:
        existing_cols = set(database.list_collection_names())
    except Exception:
        pass

    for legacy in ("Fancy", "Fancy_2025_2026", "Fancy_2026_2026"):
        if legacy in existing_cols and legacy not in f_collections:
            f_collections.append(legacy)

    for col_name in f_collections:
        if existing_cols and col_name not in existing_cols:
            continue
        try:
            for doc in database[col_name].find({"school": {"$exists": True, "$ne": ""}}, {"school": 1, "updated_at": 1, "timestamp": 1}):
                ts = doc.get("updated_at") or doc.get("timestamp")
                _register(doc.get("school"), updated_at=ts if isinstance(ts, datetime) else None)
        except Exception as e:
            print(f"[SCHOOL SYNC ERROR] Reading Fancy collection '{col_name}': {e}", flush=True)

    bulk_ops = []
    for key, info in raw_entries.items():
        existing = existing_by_key.get(key)
        canonical_name = info["name"]
        merged_aliases = _merge_aliases(existing.get("aliases") if existing else [], info["raw_names"], canonical_name)

        if not existing:
            now = info["updated_at"] or datetime.utcnow()
            bulk_ops.append(
                UpdateOne(
                    {"canonical_key": key},
                    {
                        "$setOnInsert": {
                            "canonical_key": key,
                            "name": canonical_name,
                            "aliases": merged_aliases,
                            "school_type": "",
                            "board": "",
                            "contact_name": "",
                            "contact_phone": "",
                            "email": "",
                            "address": "",
                            "locality": "",
                            "notes": "",
                            "created_at": now,
                            "updated_at": now,
                        }
                    },
                    upsert=True,
                )
            )
        else:
            needs_update = False
            upd = {}
            if not existing.get("canonical_key"):
                upd["canonical_key"] = key
                needs_update = True
            if existing.get("aliases", []) != merged_aliases:
                upd["aliases"] = merged_aliases
                needs_update = True
            if needs_update:
                upd["updated_at"] = datetime.utcnow()
                bulk_ops.append(UpdateOne({"_id": existing["_id"]}, {"$set": upd}))

    if bulk_ops:
        try:
            res = fschools_col.bulk_write(bulk_ops, ordered=False)
            return res.upserted_count + res.modified_count
        except Exception as e:
            print(f"[SCHOOL SYNC ERROR] Bulk write Fancy_Schools: {e}", flush=True)
            return 0
    return 0


def upsert_fancy_school_from_booking(target_db, raw_school):
    """
    Ensures a school entered in a Fancy booking exists in both `Fancy_Schools`
    and `School_Master` (preserving any existing admin edits).
    Handles disambiguated dropdown labels like 'EuroKids (Maninagar)' cleanly so
    they match the existing branch document instead of creating a duplicate.
    Returns the school's `_id` or None for walk-in / empty markers.
    """
    raw_in = re.sub(r"\s+", " ", str(raw_school or "")).strip()
    branch_hint = ""
    m_branch = re.match(r"^(.*?)\s*\(([^()]{2,40})\)\s*$", raw_in)
    if m_branch and m_branch.group(1).strip():
        raw_base = m_branch.group(1).strip()
        branch_hint = m_branch.group(2).strip()
    else:
        raw_base = raw_in

    canon, is_valid = normalize_school_display(raw_base)
    if not is_valid:
        return None

    key = _KEY_STRIP_RE.sub("", canon.lower())
    if not key:
        return None

    fschools_col = target_db["Fancy_Schools"]
    raw_clean = raw_base
    now = datetime.utcnow()

    # If a branch locality hint was chosen from the dropdown, match exact (name + locality) first
    existing = None
    if branch_hint:
        existing = fschools_col.find_one(
            {
                "locality": {"$regex": f"^{re.escape(branch_hint)}$", "$options": "i"},
                "$or": [
                    {"canonical_key": key},
                    {"name": {"$regex": f"^{re.escape(raw_clean)}$", "$options": "i"}},
                    {"aliases": {"$regex": f"^{re.escape(raw_clean)}$", "$options": "i"}},
                ],
            }
        )
    if not existing:
        existing = fschools_col.find_one(
            {
                "$or": [
                    {"canonical_key": key},
                    {"name": {"$regex": f"^{re.escape(raw_clean)}$", "$options": "i"}},
                    {"aliases": {"$regex": f"^{re.escape(raw_clean)}$", "$options": "i"}},
                ]
            }
        )

    if existing:
        aliases = _merge_aliases(existing.get("aliases"), [raw_clean], existing.get("name") or canon)
        upd = {}
        if aliases != (existing.get("aliases") or []):
            upd["aliases"] = aliases
        if branch_hint and not (existing.get("locality") or "").strip():
            upd["locality"] = branch_hint
        if upd:
            upd["updated_at"] = now
            fschools_col.update_one({"_id": existing["_id"]}, {"$set": upd})
        return existing["_id"]

    aliases = _merge_aliases([], [raw_clean], canon)
    res = fschools_col.insert_one(
        {
            "canonical_key": key,
            "name": canon,
            "aliases": aliases,
            "school_type": "",
            "board": "",
            "contact_name": "",
            "contact_phone": "",
            "email": "",
            "address": "",
            "locality": branch_hint,
            "notes": "",
            "created_at": now,
            "updated_at": now,
        }
    )

    try:
        target_db["School_Master"].update_one(
            {"name": canon},
            {"$setOnInsert": {"name": canon}},
            upsert=True,
        )
    except Exception:
        pass

    return res.inserted_id


# ==============================================================================
# CSV SCHOOL IMPORT & MERGE ENGINE (preschools.csv & uploaded CSV files)
# ==============================================================================

_OUTSIDE_CITY_RE = re.compile(
    r"\b(vapi|valsad|surat|vadodara|baroda|rajkot|bhavnagar|jamnagar|junagadh|gandhidham|bhuj|"
    r"mehsana|patan|palanpur|anand|nadiad|bharuch|navsari|morbi|surendranagar|porbandar|"
    r"sindh|malir|karachi|mumbai|pune|delhi|jaipur|indore|maharashtra|rajasthan|pakistan)\b",
    re.IGNORECASE,
)

# High-confidence Ahmedabad landmarks, typos, Hindi spellings -> canonical locality
_SCHOOL_ADDR_KEYWORDS = [
    (r"\bkhokha?ra\b|\bkhohkra\b", "Khokhra"),
    (r"\bmani\s*nagar\s+east\b|\bmaninagar\s+east\b", "Maninagar East"),
    (r"\bnew\s+mani\s*nagar\b", "New Maninagar"),
    (r"\bmani\s*nagar\b|\bmninagar\b|\bbhairav\s*nath\b|\bput?nit\s*(?:marg|ashram)\b|\buttam\s*nagar\b|\b(?:l\s*g|lg)\s*(?:corner|hospital)\b|\bdaxini\b|\brambaug\b|\bkrishna\s*baug\b|\bjawahar\s*chowk\b|\bpuspakunj\b|\bpushpakunj\b|\bbal\s*vatika\b|\bghoraji\b|\bhirabai\s*tower\b", "Maninagar"),
    (r"\bkankaria\b|\bkankariya\b|\bbal\s*bhavan\b|\blala\s*lajpat\s*rai\b|\bambica\s*mill\b", "Kankaria"),
    (r"\blaxmi\s*narayan\b|\blakshmi\s*narayan\b", "Laxminarayan"),
    (r"\bghodasar\b|\bgdsr\b|\bsmruti\s*mandir\b|\bcadila\b|\bpavitra\s*nagar\b|\bnigam\s*road\b", "Ghodasar"),
    (r"\bvatwa\b|\bvatva\b", "Vatva"),
    (r"\bisanpur\b|\bisnapur\b", "Isanpur"),
    (r"\bjashoda\s*naga[rl]\b|\byashoda\s*nagar\b", "Jashodanagar"),
    (r"\bvastral\b|\bnirant\s*cross\b|\bmadhav\s*homes\b", "Vastral"),
    (r"\bvinzol\b|विनजोल", "Vinzol"),
    (r"\bhathijan\b", "Hathijan"),
    (r"\bamraiwadi\b|\bamariwadi\b|\brabari\s*colony\b|\bmetro\s*pillar\b", "Amraiwadi"),
    (r"\bhatkes?hwar\b|\bhatkeswar\b", "Hatkeshwar"),
    (r"\bbapunagar\b|\blal\s*bahadur\s*shastri\b|\bl\.?b\.?s\.?\s*road\b", "Bapunagar"),
    (r"\bctm\b|\bc\.t\.m\b|\bexpress\s*way\b|\bexpress\s*high\b", "CTM"),
    (r"\bramol\b", "Ramol"),
    (r"\bnarol\b", "Narol"),
    (r"\bodhav\b", "Odhav"),
    (r"\bnikol\b", "Nikol"),
    (r"\bnaroda\b", "Naroda"),
    (r"\bkrishna\s*nagar\b", "Krishnanagar"),
    (r"\bgomtipur\b", "Gomtipur"),
    (r"\brakhia?l\b|\brakhiyal\b", "Rakhial"),
    (r"\bshahibaug\b|\bshahibag\b", "Shahibaug"),
    (r"\bbhulabhai\b", "Bhulabhai Park"),
    (r"\bmithakhali\b|\bnavrangpura\b|\bc\.?g\.?\s*road\b", "Navrangpura"),
    (r"\bpaldi\b", "Paldi"),
    (r"\bvasna\b", "Vasna"),
    (r"\bsatellite\b|\bsatelite\b|\bjodhpur\b|\bprahlad\s*nagar\b", "Satellite"),
    (r"\bbopal\b|\bsouth\s*bopal\b|\bshehla\b", "Bopal"),
    (r"\bvastrapur\b", "Vastrapur"),
    (r"\bbodakdev\b|\bthaltej\b", "Thaltej"),
    (r"\bnaranpura\b", "Naranpura"),
    (r"\bghatlodia\b|\bghatlodiya\b", "Ghatlodia"),
    (r"\bgota\b", "Gota"),
    (r"\bchandkheda\b|\bsabarmati\b", "Chandkheda"),
    (r"\branip\b", "Ranip"),
    (r"\bharipura\b", "Haripura"),
    (r"\blambha\b", "Lambha"),
    (r"\bgeeta\s*mandir\b|\bgita\s*mandir\b", "Geeta Mandir"),
    (r"\bbaherpura\b|\bdanilimda\b", "Danilimda"),
]

# Secondary pincode fallback ONLY when no keyword matched and address is in Ahmedabad
_AHM_PINCODE_TO_LOCALITY = {
    "380008": "Maninagar",
    "380050": "Ghodasar",
    "382418": "Vastral",
    "382440": "Vatva",
    "382445": "Vinzol",
    "382443": "Isanpur",
    "380026": "Amraiwadi",
    "380024": "Bapunagar",
    "380021": "Gomtipur",
    "382415": "Odhav",
    "382350": "Nikol",
    "382330": "Naroda",
    "382340": "Naroda",
    "382345": "Krishnanagar",
    "380004": "Shahibaug",
    "380006": "Navrangpura",
    "380009": "Navrangpura",
    "380013": "Naranpura",
    "380015": "Satellite",
    "380051": "Satellite",
    "380058": "Bopal",
    "380054": "Thaltej",
    "380061": "Ghatlodia",
    "382481": "Gota",
    "382424": "Chandkheda",
    "380005": "Sabarmati",
    "382480": "Ranip",
    "380007": "Paldi",
    "380022": "Danilimda",
    "382405": "Narol",
}


def resolve_school_locality_smart(address, explicit_locality="", active_localities=None):
    """
    Accurately resolves an Ahmedabad school locality from explicit locality or address.
    Returns (locality_name: str, is_outside_city: bool).
    """
    from website.general.utils import resolve_customer_locality

    exp = re.sub(r"\s+", " ", str(explicit_locality or "")).strip()
    addr = re.sub(r"\s+", " ", str(address or "")).strip()
    combined = f"{exp} {addr}".strip()
    if not combined:
        return "", False

    # Flag obvious outside-Ahmedabad / invalid scraper rows first
    if _OUTSIDE_CITY_RE.search(combined) and not re.search(r"\b(ahmedabad|amdavad|ahmadabad)\b", combined, re.I):
        return "", True
    if re.search(r"\b(vapi|valsad|sindh|malir|karachi)\b", combined, re.I):
        return "", True

    if exp:
        loc = resolve_customer_locality({"locality": exp, "address": exp}, active_localities or [])
        if loc:
            return loc, False
        return exp.title(), False

    # 1. Explicit Ahmedabad landmarks / typos / Hindi spellings (highest precision)
    for pat, canon_loc in _SCHOOL_ADDR_KEYWORDS:
        if re.search(pat, addr, re.IGNORECASE):
            return canon_loc, False

    # 2. Existing repository locality matcher
    if active_localities:
        loc = resolve_customer_locality({"address": addr}, active_localities)
        if loc:
            return loc, False

    # 3. Ahmedabad pincode fallback (only when address isn't outside city)
    m_pin = re.search(r"\b(38\d{4})\b", addr)
    if m_pin and m_pin.group(1) in _AHM_PINCODE_TO_LOCALITY:
        return _AHM_PINCODE_TO_LOCALITY[m_pin.group(1)], False

    return "", False


def backfill_missing_school_localities(target_db, active_localities=None):
    """
    Non-destructive backfill: resolves `locality` (and flags `outside_ahmedabad`)
    for any `Fancy_Schools` document that currently has empty `locality` and non-empty `address`.
    Never overwrites existing manual/verified localities.
    """
    if active_localities is None:
        try:
            from website.fancy.froutes import KNOWN_LOCALITIES_FANCY
            active_localities = list(KNOWN_LOCALITIES_FANCY)
        except Exception:
            active_localities = []
        try:
            for cloc in target_db["Custom_Localities"].find({}, {"name": 1}):
                cname = cloc.get("name")
                if cname and cname not in active_localities:
                    active_localities.insert(0, cname)
        except Exception:
            pass

    fschools_col = target_db["Fancy_Schools"]
    cursor = fschools_col.find(
        {"$or": [{"locality": ""}, {"locality": {"$exists": False}}], "address": {"$exists": True, "$ne": ""}},
        {"name": 1, "address": 1},
    )
    updated = 0
    outside = 0
    still_unmapped = 0
    ops = []
    for doc in cursor:
        loc, is_out = resolve_school_locality_smart(doc.get("address"), "", active_localities)
        if is_out:
            ops.append(UpdateOne({"_id": doc["_id"]}, {"$set": {"outside_ahmedabad": True, "updated_at": datetime.utcnow()}}))
            outside += 1
        elif loc:
            ops.append(UpdateOne({"_id": doc["_id"]}, {"$set": {"locality": loc, "outside_ahmedabad": False, "updated_at": datetime.utcnow()}}))
            updated += 1
        else:
            still_unmapped += 1

    if ops:
        fschools_col.bulk_write(ops, ordered=False)
    return {"updated": updated, "outside_ahmedabad": outside, "still_unmapped": still_unmapped}


def _pick_csv_field(row_lower, candidates):
    for key in candidates:
        val = row_lower.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def import_schools_from_csv_rows(target_db, rows, source_label="csv_import", active_localities=None):
    """
    Imports & merges school rows (dicts from csv.DictReader) into `Fancy_Schools`.
    - Matches existing schools by canonical key, exact name, or alias (so schools
      we already get bookings from are ENRICHED instead of duplicated).
    - Auto-resolves each school's `locality` from its `Address` (or explicit `Locality`)
      using `resolve_customer_locality`.
    - Marks brand-new schools (not seen in bookings) with `source=source_label`
      and `is_csv_prospect=True` so marketing outreach insights clearly separate
      new schools to contact vs existing active/dormant schools.
    - Preserves any non-empty admin-edited fields.
    """
    import csv as _csv  # noqa: F401
    from website.general.utils import resolve_customer_locality
    from website.general.customer_manager import normalize_mobile

    if active_localities is None:
        try:
            from website.fancy.froutes import KNOWN_LOCALITIES_FANCY
            active_localities = list(KNOWN_LOCALITIES_FANCY)
        except Exception:
            active_localities = []
        try:
            for cloc in target_db["Custom_Localities"].find({}, {"name": 1}):
                cname = cloc.get("name")
                if cname and cname not in active_localities:
                    active_localities.insert(0, cname)
        except Exception:
            pass

    fschools_col = target_db["Fancy_Schools"]

    # Build fast in-memory lookup of existing Fancy_Schools
    existing_by_key = {}
    alias_to_key = {}
    for doc in fschools_col.find():
        ck = doc.get("canonical_key") or normalize_school_key(doc.get("name"))
        if not ck:
            continue
        existing_by_key[ck] = doc
        if doc.get("name"):
            alias_to_key[doc["name"].strip().lower()] = ck
        for al in (doc.get("aliases") or []):
            if al:
                alias_to_key[str(al).strip().lower()] = ck

    for raw_al, canon in SCHOOL_ALIAS_MAP.items():
        ck = _KEY_STRIP_RE.sub("", canon.strip().lower())
        if ck:
            alias_to_key.setdefault(raw_al.strip().lower(), ck)

    now = datetime.utcnow()
    stats = {
        "rows_read": 0,
        "added_new": 0,
        "merged_existing": 0,
        "skipped_invalid": 0,
        "locality_resolved": 0,
        "locality_unresolved": 0,
        "areas_touched": set(),
    }

    for raw_row in (rows or []):
        if not isinstance(raw_row, dict):
            continue
        row_l = {str(k or "").strip().lower(): ("" if v is None else str(v).strip()) for k, v in raw_row.items()}
        raw_name = _pick_csv_field(row_l, ("name", "school", "school name", "school_name", "institution", "preschool"))
        if not raw_name or raw_name.lower() in _NON_SCHOOL_MARKERS:
            stats["skipped_invalid"] += 1
            continue
        stats["rows_read"] += 1

        raw_addr = _pick_csv_field(row_l, ("address", "full address", "location", "street", "addr"))
        raw_loc = _pick_csv_field(row_l, ("locality", "area", "zone", "neighbourhood", "neighborhood", "city"))
        raw_type = _pick_csv_field(row_l, ("type", "school_type", "school type", "category"))
        if not raw_type and "preschool" in source_label.lower():
            raw_type = "Preschool"
        raw_board = _pick_csv_field(row_l, ("board", "curriculum"))
        raw_contact = _pick_csv_field(row_l, ("contact_name", "contact", "contact person", "principal", "coordinator"))
        raw_phone = _pick_csv_field(row_l, ("contact_phone", "phone", "mobile", "number", "contact_number"))
        raw_email = _pick_csv_field(row_l, ("email", "mail"))
        raw_notes = _pick_csv_field(row_l, ("notes", "remarks", "comment"))

        # Resolve locality strictly from explicit column or smart Ahmedabad address/pincode matcher
        resolved_loc, is_outside_city = resolve_school_locality_smart(raw_addr, raw_loc, active_localities)

        if resolved_loc:
            stats["locality_resolved"] += 1
            stats["areas_touched"].add(resolved_loc)
        else:
            stats["locality_unresolved"] += 1

        canon, is_valid = normalize_school_display(raw_name)
        if not is_valid:
            stats["skipped_invalid"] += 1
            continue

        # Match existing school ONLY if same canonical key/name (or same branch when verified loc matches)
        base_key = alias_to_key.get(raw_name.lower()) or _KEY_STRIP_RE.sub("", canon.lower())
        existing = existing_by_key.get(base_key)

        norm_phone = normalize_mobile(raw_phone) if raw_phone else ""
        if not norm_phone and raw_phone:
            norm_phone = raw_phone

        if existing:
            upd = {"updated_at": now}
            aliases = _merge_aliases(existing.get("aliases"), [raw_name], existing.get("name") or canon)
            if aliases != (existing.get("aliases") or []):
                upd["aliases"] = aliases
            if raw_addr and not (existing.get("address") or "").strip():
                upd["address"] = raw_addr
            if resolved_loc and not (existing.get("locality") or "").strip():
                upd["locality"] = resolved_loc
            if raw_type and not (existing.get("school_type") or "").strip():
                upd["school_type"] = raw_type
            if raw_board and not (existing.get("board") or "").strip():
                upd["board"] = raw_board
            if raw_contact and not (existing.get("contact_name") or "").strip():
                upd["contact_name"] = raw_contact
            if norm_phone and not (existing.get("contact_phone") or "").strip():
                upd["contact_phone"] = norm_phone
            if raw_email and not (existing.get("email") or "").strip():
                upd["email"] = raw_email
            if raw_notes and not (existing.get("notes") or "").strip():
                upd["notes"] = raw_notes
            sources = list(existing.get("sources") or [])
            if source_label not in sources:
                sources.append(source_label)
                upd["sources"] = sources
            fschools_col.update_one({"_id": existing["_id"]}, {"$set": upd})
            # Refresh local cache
            existing.update(upd)
            stats["merged_existing"] += 1
        else:
            doc = {
                "canonical_key": base_key,
                "name": canon,
                "aliases": _merge_aliases([], [raw_name], canon),
                "school_type": raw_type,
                "board": raw_board,
                "contact_name": raw_contact,
                "contact_phone": norm_phone,
                "email": raw_email,
                "address": raw_addr,
                "locality": resolved_loc,
                "notes": raw_notes,
                "sources": [source_label],
                "is_csv_prospect": True,
                "outside_ahmedabad": bool(is_outside_city),
                "created_at": now,
                "updated_at": now,
            }
            res = fschools_col.insert_one(doc)
            doc["_id"] = res.inserted_id
            existing_by_key[base_key] = doc
            alias_to_key[canon.lower()] = base_key
            alias_to_key[raw_name.lower()] = base_key
            try:
                target_db["School_Master"].update_one(
                    {"name": canon},
                    {"$setOnInsert": {"name": canon}},
                    upsert=True,
                )
            except Exception:
                pass
            stats["added_new"] += 1

    stats["areas_touched"] = sorted(stats["areas_touched"])
    stats["areas_count"] = len(stats["areas_touched"])
    return stats


def import_preschools_csv_file(target_db, csv_path="preschools.csv", active_localities=None):
    """
    Reads `preschools.csv` from disk and imports/merges all school rows into `Fancy_Schools`.
    Returns a stats dict including `file_found` and `empty_file`.
    """
    import csv
    import os

    if not os.path.exists(csv_path):
        return {
            "file_found": False,
            "empty_file": True,
            "path": csv_path,
            "rows_read": 0,
            "added_new": 0,
            "merged_existing": 0,
            "skipped_invalid": 0,
            "locality_resolved": 0,
            "locality_unresolved": 0,
            "areas_touched": [],
            "areas_count": 0,
        }

    with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        rows = list(reader)

    if not rows:
        return {
            "file_found": True,
            "empty_file": True,
            "path": csv_path,
            "rows_read": 0,
            "added_new": 0,
            "merged_existing": 0,
            "skipped_invalid": 0,
            "locality_resolved": 0,
            "locality_unresolved": 0,
            "areas_touched": [],
            "areas_count": 0,
        }

    stats = import_schools_from_csv_rows(
        target_db,
        rows,
        source_label=os.path.basename(csv_path),
        active_localities=active_localities,
    )
    stats["file_found"] = True
    stats["empty_file"] = False
    stats["path"] = csv_path
    return stats
