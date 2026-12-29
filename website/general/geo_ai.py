"""
Gemini Grounded Geocoding Engine (Google Maps + Google Search Grounding via GEMINI_API_KEY).

Pure accuracy policy:
  - Uses ONLY `GEMINI_API_KEY` with native Gemini `GoogleMaps` and `GoogleSearch` grounding tools.
  - NEVER writes ungrounded/hallucinated LLM coordinates into MongoDB.
  - Verifies returned coordinates inside Gujarat bounds AND runs Ahmedabad metro distance guard
    so highway destination cities (e.g. 'CTM Vadodara Express Highway') cannot hijack pins.
  - If Google returns 429 RESOURCE_EXHAUSTED (free tier has 0 grounding quota), stops cleanly
    with a clear error message instead of saving guessed coordinates.
"""

import hashlib
import json
import math
import os
import re
import time
from datetime import datetime, timedelta

from bson import ObjectId

from website.general.db import db, fcustomers, fschools, ncustomers, custom_localities
from website.general.utils import EXTERNAL_CITY_NAMES

GEO_CACHE_COL = db["geo_cache"]

DEFAULT_CITY = "Ahmedabad"
DEFAULT_CITY_COORDS = (23.0225, 72.5714)
GUJARAT_BOUNDS = (19.9, 24.8, 68.0, 74.6)

# Active models to try in order for grounded Google Maps / Google Search calls
GROUNDING_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.8-flash",
    "gemini-flash-latest",
)

_PHONE_RE = re.compile(r'\b(?:\+?91[\s\-]?)?[6-9]\d{9}\b')
_PIN_RE = re.compile(r'\b(3[6-9]\d{4})\b')


def has_gemini_key():
    return bool((os.environ.get("GEMINI_API_KEY") or "").strip())


def _clean_text(s):
    return re.sub(r'\s+', ' ', (s or "").replace("\r", " ").replace("\n", " ")).strip(" ,;.-")


def _privacy_strip_address(raw_address):
    """Strip phone numbers while keeping exact building/society/landmark for map lookup."""
    s = _clean_text(raw_address)
    s = _PHONE_RE.sub("", s)
    return _clean_text(s)


def _extract_pincode(text):
    m = _PIN_RE.search(text or "")
    return m.group(1) if m else ""


def _cache_key(text):
    norm = re.sub(r'[^a-z0-9]+', ' ', (text or '').lower()).strip()
    return "gem_grounded_" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:20]


def _in_gujarat(lat, lng):
    try:
        la, lo = float(lat), float(lng)
        return (GUJARAT_BOUNDS[0] <= la <= GUJARAT_BOUNDS[1]) and (GUJARAT_BOUNDS[2] <= lo <= GUJARAT_BOUNDS[3])
    except Exception:
        return False


def _dist_km(lat1, lng1, lat2, lng2):
    x = (lng2 - lng1) * math.cos(math.radians((lat1 + lat2) / 2.0))
    y = lat2 - lat1
    return 111.32 * math.hypot(x, y)


def _mentions_ahmedabad_context(text):
    low = (text or "").lower()
    return any(k in low for k in (
        "ahmedabad", "amdavad", "ahmadabad", "ctm", "maninagar", "khokhra", "khohkra",
        "ghodasar", "isanpur", "vatva", "narol", "odhav", "nikol", "vastral", "bapunagar",
        "amraiwadi", "amariwadi", "hatkeshwar", "hatkeswar", "ramol", "satellite", "bopal",
        "paldi", "vasna", "naranpura", "navrangpura", "bodakdev", "thaltej", "gota",
        "chandkheda", "sabarmati", "ranip", "danilimda", "gomtipur", "expressway",
        "express high", "sg highway", "jashoda", "ramannagar", "daxini", "haripura",
        "new maninagar", "hathijan", "vinzol", "raipur", "kankaria", "bhulabhai",
        "shah-e-alam", "shahlam", "rakhial", "rakhiyal", "pariskar", "parishkar",
    ))


def _is_far_from_ahmedabad(lat, lng, raw_text):
    if not _mentions_ahmedabad_context(raw_text):
        return False
    return _dist_km(DEFAULT_CITY_COORDS[0], DEFAULT_CITY_COORDS[1], float(lat), float(lng)) > 35.0


def _extract_grounding_sources(response):
    """Extract real verified source titles/URIs from Gemini grounding_metadata."""
    sources = []
    try:
        cands = getattr(response, "candidates", None) or []
        if not cands:
            return sources
        gm = getattr(cands[0], "grounding_metadata", None)
        if not gm:
            return sources
        chunks = getattr(gm, "grounding_chunks", None) or []
        for ch in chunks:
            maps_obj = getattr(ch, "maps", None)
            web_obj = getattr(ch, "web", None)
            if maps_obj:
                t = getattr(maps_obj, "title", "") or ""
                u = getattr(maps_obj, "uri", "") or ""
                sources.append(f"maps:{t}" if t else (u or "google_maps"))
            elif web_obj:
                t = getattr(web_obj, "title", "") or ""
                if t:
                    sources.append(t)
    except Exception:
        pass
    return sources[:5]


def _parse_json_obj(raw_text):
    s = (raw_text or "").strip()
    s = re.sub(r'^```(?:json)?\s*', '', s)
    s = re.sub(r'\s*```$', '', s)
    m = re.search(r'\{[\s\S]*\}', s)
    if m:
        return json.loads(m.group(0))
    return None


def _gemini_grounded_lookup(address_text, locality_hint="", school_hint=""):
    """
    Call Gemini with native GoogleMaps + GoogleSearch grounding tools.
    Returns `(geo_dict, error_msg)`. NEVER accepts ungrounded guesses.
    """
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return None, "GEMINI_API_KEY is not set in .env."

    try:
        from google import genai
        from google.genai import types
    except Exception as e:
        return None, f"google-genai SDK unavailable: {e}"

    client = genai.Client(api_key=api_key)

    parts = [f"Address: {address_text}"]
    if locality_hint:
        parts.append(f"Locality hint: {locality_hint}")
    if school_hint:
        parts.append(f"Nearby school hint: {school_hint}")

    prompt = (
        "Search Google Maps and Google Search to find the EXACT verified GPS coordinates "
        "(latitude, longitude) of this real Indian address in Ahmedabad / Gujarat.\n"
        "CRITICAL ACCURACY RULES:\n"
        "- Do NOT guess or fabricate coordinates from memory.\n"
        "- First search for the exact building / apartment / society / tower / landmark.\n"
        "- If the exact building cannot be verified on Google Maps/Search, search for the exact area/crossroad/school mentioned and set precision='area'.\n"
        "- NEVER confuse highway destination cities with the actual city ('CTM Vadodara Express Highway' = CTM, Ahmedabad, NOT Vadodara!).\n"
        "- Fix spelling typos silently ('khohkra'->'Khokhra', 'pariskar'->'Parishkar', 'hatkeswar'->'Hatkeshwar', 'amariwadi'->'Amraiwadi', 'mninagar'->'Maninagar').\n"
        "- Return ONLY valid JSON (no markdown, no explanation):\n"
        '{"found":true|false,"lat":number|null,"lng":number|null,"precision":"exact"|"area"|"city",'
        '"locality":"canonical area name","city":"Ahmedabad","pincode":"6-digit or empty",'
        '"matched_place":"exact building/landmark found on map","confidence":0.0-1.0}\n\n'
        + "\n".join(parts)
    )

    tool_sets = []
    if hasattr(types, "GoogleMaps"):
        tool_sets.append(("gemini_maps_grounded", [types.Tool(google_maps=types.GoogleMaps())]))
    tool_sets.append(("gemini_search_grounded", [types.Tool(google_search=types.GoogleSearch())]))

    saw_quota_err = False
    last_err = None

    for source_tag, tools_list in tool_sets:
        for model_name in GROUNDING_MODELS:
            try:
                cfg = types.GenerateContentConfig(tools=tools_list, temperature=0.0)
                resp = client.models.generate_content(model=model_name, contents=prompt, config=cfg)
                grounding_sources = _extract_grounding_sources(resp)
                if not grounding_sources:
                    # Enforce strict grounded-only policy: do NOT accept ungrounded LLM memory!
                    last_err = f"{model_name} returned no grounding verification"
                    continue

                data = _parse_json_obj(resp.text or "")
                if not isinstance(data, dict) or not data.get("found"):
                    continue

                lat, lng = data.get("lat"), data.get("lng")
                if not _in_gujarat(lat, lng):
                    continue
                if _is_far_from_ahmedabad(lat, lng, f"{address_text} {locality_hint}"):
                    continue

                prec = str(data.get("precision") or "area").lower()
                if prec not in ("exact", "area", "city"):
                    prec = "area"
                city = _clean_text(data.get("city") or DEFAULT_CITY)
                if "taluka" in city.lower() or "district" in city.lower():
                    if _dist_km(DEFAULT_CITY_COORDS[0], DEFAULT_CITY_COORDS[1], float(lat), float(lng)) <= 35.0:
                        city = DEFAULT_CITY

                return {
                    "lat": round(float(lat), 6),
                    "lng": round(float(lng), 6),
                    "precision": prec,
                    "locality": _clean_text(data.get("locality") or ""),
                    "city": city,
                    "pincode": _clean_text(str(data.get("pincode") or "")) or _extract_pincode(address_text),
                    "display_name": _clean_text(data.get("matched_place") or address_text)[:220],
                    "source": source_tag,
                    "model": model_name,
                    "grounding_sources": grounding_sources,
                    "confidence": round(min(1.0, max(0.0, float(data.get("confidence") or (0.92 if prec == "exact" else 0.78)))), 2),
                    "query_used": address_text[:180],
                }, None
            except Exception as e:
                msg = str(e)
                last_err = msg[:220]
                if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "quota" in msg.lower():
                    saw_quota_err = True
                elif "404" in msg or "NOT_FOUND" in msg:
                    continue
                elif "503" in msg or "UNAVAILABLE" in msg:
                    time.sleep(0.5)
                    continue

    if saw_quota_err:
        return None, (
            "GEMINI_API_KEY returned 429 RESOURCE_EXHAUSTED for Google Maps / Google Search grounding. "
            "Enable billing / grounding quota on this Gemini API key in Google AI Studio to run pure-accuracy live search."
        )
    return None, last_err or "Gemini could not verify exact coordinates via live search."


def resolve_customer_coordinates(customer, force_ai=True, use_cache=True):
    raw_addr = _privacy_strip_address(customer.get("address") or "")
    explicit_loc = _clean_text(customer.get("locality") or "")
    school = _clean_text(customer.get("school") or "")

    if not raw_addr:
        for a in (customer.get("addresses") or []):
            t = _privacy_strip_address(a.get("text") if isinstance(a, dict) else str(a or ""))
            if t:
                raw_addr = t
                break

    combined_raw = _clean_text(
        f"{raw_addr}, {explicit_loc}" if explicit_loc and explicit_loc.lower() not in raw_addr.lower() else raw_addr
    )
    if not combined_raw or combined_raw == "-":
        return None, "Customer has no address text"

    key = _cache_key(f"{combined_raw}|{school}")
    if use_cache:
        try:
            cached = GEO_CACHE_COL.find_one({"key": key})
            if cached and cached.get("geo") and "grounded" in str(cached["geo"].get("source", "")):
                created = cached.get("updated_at")
                if not created or (datetime.utcnow() - created) < timedelta(days=90):
                    return dict(cached["geo"]), None
        except Exception:
            pass

    geo, err = _gemini_grounded_lookup(combined_raw, explicit_loc, school)
    if err or not geo:
        return None, err

    geo["updated_at"] = datetime.utcnow()
    try:
        GEO_CACHE_COL.update_one(
            {"key": key},
            {"$set": {"key": key, "query": combined_raw[:200], "geo": geo, "updated_at": datetime.utcnow()}},
            upsert=True,
        )
    except Exception:
        pass
    return geo, None


def geocode_and_save_customer(system, customer_id, force_ai=True):
    col = ncustomers if str(system).lower().startswith("nav") else fcustomers
    query = (
        {"$or": [{"_id": ObjectId(customer_id)}, {"_id": customer_id}]}
        if ObjectId.is_valid(str(customer_id))
        else {"_id": customer_id}
    )
    doc = col.find_one(query)
    if not doc:
        return None, "Customer not found"

    geo, err = resolve_customer_coordinates(doc, force_ai=True, use_cache=not force_ai)
    if err or not geo:
        return None, err or "Could not verify coordinates via Gemini live search"

    upd = {"geo": geo}
    existing_loc = (doc.get("locality") or "").strip()
    if geo.get("locality") and (not existing_loc or existing_loc.lower() in EXTERNAL_CITY_NAMES):
        upd["locality"] = geo["locality"]
    col.update_one(query, {"$set": upd})

    if geo.get("locality") and geo.get("precision") in ("exact", "area"):
        try:
            custom_localities.update_one(
                {"name": geo["locality"]},
                {"$setOnInsert": {
                    "name": geo["locality"],
                    "lat": float(geo["lat"]),
                    "lng": float(geo["lng"]),
                    "created_at": datetime.utcnow(),
                }},
                upsert=True,
            )
        except Exception:
            pass
    return geo, None


def batch_ai_geocode_customers(system, limit=25, only_missing=True):
    if not has_gemini_key():
        return {
            "error": "GEMINI_API_KEY is not set in .env.",
            "processed": 0, "exact": 0, "area": 0, "city": 0, "failed": 0, "items": [],
        }

    col = ncustomers if str(system).lower().startswith("nav") else fcustomers
    candidates = []
    for doc in col.find().sort("updated_at", -1):
        geo = doc.get("geo")
        if only_missing and isinstance(geo, dict) and "grounded" in str(geo.get("source", "")) and geo.get("precision") == "exact":
            continue
        if not (doc.get("address") or doc.get("locality") or doc.get("addresses")):
            continue
        candidates.append(doc)
        if len(candidates) >= limit:
            break

    stats = {"processed": 0, "exact": 0, "area": 0, "city": 0, "failed": 0, "items": []}
    for doc in candidates:
        geo, err = resolve_customer_coordinates(doc, force_ai=True, use_cache=True)
        stats["processed"] += 1
        if not geo:
            stats["failed"] += 1
            if err and ("429" in err or "RESOURCE_EXHAUSTED" in err):
                stats["error"] = err
                break
            continue
        upd = {"geo": geo}
        existing_loc = (doc.get("locality") or "").strip()
        if geo.get("locality") and (not existing_loc or existing_loc.lower() in EXTERNAL_CITY_NAMES):
            upd["locality"] = geo["locality"]
        col.update_one({"_id": doc["_id"]}, {"$set": upd})
        prec = geo.get("precision", "area")
        stats[prec] = stats.get(prec, 0) + 1
        stats["items"].append({
            "id": str(doc["_id"]),
            "lat": geo["lat"],
            "lng": geo["lng"],
            "precision": prec,
            "locality": geo.get("locality", ""),
            "source": geo.get("source", ""),
        })
        time.sleep(0.25)
    return stats


def serialize_customer_pin(doc, system="fancy"):
    geo = doc.get("geo") if isinstance(doc.get("geo"), dict) else None
    if not geo or geo.get("lat") is None or geo.get("lng") is None:
        return None
    lat, lng = float(geo["lat"]), float(geo["lng"])
    if not _in_gujarat(lat, lng):
        return None
    mob = str(doc.get("mobile") or "").strip()
    name = (doc.get("name") or doc.get("Name") or "Unnamed").strip()
    prec = (geo.get("precision") or "area").lower()
    if prec not in ("exact", "area", "city"):
        prec = "area"
    return {
        "id": str(doc["_id"]),
        "name": name,
        "mobile": mob,
        "address": _clean_text(doc.get("address") or ""),
        "school": _clean_text(doc.get("school") or ""),
        "locality": _clean_text(geo.get("locality") or doc.get("locality") or doc.get("mapped_locality") or ""),
        "city": _clean_text(geo.get("city") or DEFAULT_CITY),
        "pincode": _clean_text(geo.get("pincode") or ""),
        "lat": lat,
        "lng": lng,
        "precision": prec,
        "source": geo.get("source") or "",
        "confidence": float(geo.get("confidence") or 0),
        "display_name": geo.get("display_name") or "",
        "url": f"/fancy_profile?mobile={mob}" if system == "fancy" else f"/navaratri_booking?mobile={mob}",
    }


def enrich_customers_with_geo(customers, active_coords, system="fancy"):
    """
    Combine exact saved `geo` pins with locality-based area bubbles from `active_coords`.

    - Saved `geo` documents (e.g. verified exact building/landmark pins) appear in `customer_pins`
      and count under their saved precision (`exact`/`area`/`city`).
    - Customers without saved `geo` whose resolved locality is in `active_coords` are restored
      as area-level entries (in memory only; never written to MongoDB) so `map_localities`,
      area bubbles, and the `Areas` map layer always work as before.
    """
    pins = []
    prec_counts = {"exact": 0, "area": 0, "city": 0, "unmapped": 0}
    area_counts = {}
    area_coords = {}

    coords_ci = {}
    for k, v in (active_coords or {}).items():
        if not k or not v or len(v) < 2:
            continue
        try:
            la, lo = float(v[0]), float(v[1])
            coords_ci[str(k).strip().lower()] = (str(k).strip(), la, lo)
        except Exception:
            continue

    for c in customers:
        geo = c.get("geo") if isinstance(c.get("geo"), dict) else None
        if geo and geo.get("lat") is not None and geo.get("lng") is not None:
            prec = (geo.get("precision") or "area").lower()
            if prec not in ("exact", "area", "city"):
                prec = "area"
            prec_counts[prec] += 1
            loc_lbl = (geo.get("locality") or c.get("mapped_locality") or c.get("locality") or geo.get("city") or "").strip()
            if loc_lbl:
                ci_match = coords_ci.get(loc_lbl.lower())
                area_key = ci_match[0] if ci_match else loc_lbl
                c["mapped_locality"] = area_key
                area_counts[area_key] = area_counts.get(area_key, 0) + 1
                if area_key not in area_coords:
                    area_coords[area_key] = (ci_match[1], ci_match[2]) if ci_match else (float(geo["lat"]), float(geo["lng"]))
            pin = serialize_customer_pin(c, system=system)
            if pin:
                pins.append(pin)
            continue

        # Fallback: restore locality area mapping from active_coords (in-memory only)
        loc_hint = (c.get("mapped_locality") or c.get("locality") or "").strip()
        ci_match = coords_ci.get(loc_hint.lower()) if loc_hint else None
        if ci_match:
            area_key, la, lo = ci_match
            c["mapped_locality"] = area_key
            c["area_geo"] = {
                "lat": la,
                "lng": lo,
                "locality": area_key,
                "precision": "area",
                "source": "locality_area",
            }
            prec_counts["area"] += 1
            area_counts[area_key] = area_counts.get(area_key, 0) + 1
            if area_key not in area_coords:
                area_coords[area_key] = (la, lo)
        else:
            prec_counts["unmapped"] += 1

    total_mapped = prec_counts["exact"] + prec_counts["area"] + prec_counts["city"]
    sorted_areas = sorted(area_counts.items(), key=lambda x: x[1], reverse=True)
    map_localities = []
    for loc, count in sorted_areas:
        la, lo = area_coords[loc]
        map_localities.append({
            "area": loc,
            "count": count,
            "percentage": round((count / max(total_mapped, 1)) * 100, 1),
            "lat": la,
            "lng": lo,
        })

    geo_stats = {
        "exact": prec_counts["exact"],
        "area": prec_counts["area"],
        "city": prec_counts["city"],
        "unmapped": prec_counts["unmapped"],
        "total_mapped": total_mapped,
        "coverage_pct": round((total_mapped / max(len(customers), 1)) * 100, 1) if customers else 0.0,
    }
    return pins, map_localities, geo_stats


# ==============================================================================
# SCHOOL GEOCODING & MAP ENRICHMENT (Mirrors customer geo helpers)
# ==============================================================================

def resolve_school_coordinates(school_doc, force_ai=True, use_cache=True):
    """Resolve verified GPS coordinates for a school via grounded Gemini lookup."""
    name = _clean_text(school_doc.get("name") or "")
    raw_addr = _privacy_strip_address(school_doc.get("address") or "")
    explicit_loc = _clean_text(school_doc.get("locality") or "")
    if not name and not raw_addr:
        return None, "School has no name or address"

    parts = [p for p in (name, raw_addr, explicit_loc, "Ahmedabad, Gujarat") if p]
    query_text = _clean_text(", ".join(parts))

    key = _cache_key(f"school|{query_text}")
    if use_cache:
        try:
            cached = GEO_CACHE_COL.find_one({"key": key})
            if cached and cached.get("geo") and "grounded" in str(cached["geo"].get("source", "")):
                created = cached.get("updated_at")
                if not created or (datetime.utcnow() - created) < timedelta(days=90):
                    return dict(cached["geo"]), None
        except Exception:
            pass

    geo, err = _gemini_grounded_lookup(query_text, locality_hint=explicit_loc, school_hint=name)
    if err or not geo:
        return None, err

    geo["updated_at"] = datetime.utcnow()
    try:
        GEO_CACHE_COL.update_one(
            {"key": key},
            {"$set": {"key": key, "query": query_text[:200], "geo": geo, "updated_at": datetime.utcnow()}},
            upsert=True,
        )
    except Exception:
        pass
    return geo, None


def geocode_and_save_school(school_id, force_ai=True):
    """Geocode a single Fancy_Schools record and persist verified `geo` metadata."""
    query = (
        {"$or": [{"_id": ObjectId(school_id)}, {"_id": school_id}]}
        if ObjectId.is_valid(str(school_id))
        else {"_id": school_id}
    )
    doc = fschools.find_one(query)
    if not doc:
        return None, "School not found"

    geo, err = resolve_school_coordinates(doc, force_ai=True, use_cache=not force_ai)
    if err or not geo:
        return None, err or "Could not verify school coordinates via Gemini live search"

    upd = {"geo": geo, "updated_at": datetime.utcnow()}
    existing_loc = (doc.get("locality") or "").strip()
    if geo.get("locality") and (not existing_loc or existing_loc.lower() in EXTERNAL_CITY_NAMES):
        upd["locality"] = geo["locality"]
    if geo.get("display_name") and not (doc.get("address") or "").strip():
        upd["address"] = geo["display_name"]
    fschools.update_one(query, {"$set": upd})

    if geo.get("locality") and geo.get("precision") in ("exact", "area"):
        try:
            custom_localities.update_one(
                {"name": geo["locality"]},
                {"$setOnInsert": {
                    "name": geo["locality"],
                    "lat": float(geo["lat"]),
                    "lng": float(geo["lng"]),
                    "created_at": datetime.utcnow(),
                }},
                upsert=True,
            )
        except Exception:
            pass
    return geo, None


def batch_ai_geocode_schools(limit=20, only_missing=True):
    """Batch geocode Fancy_Schools records via grounded Gemini Maps/Search."""
    if not has_gemini_key():
        return {
            "error": "GEMINI_API_KEY is not set in .env.",
            "processed": 0, "exact": 0, "area": 0, "city": 0, "failed": 0, "items": [],
        }

    candidates = []
    for doc in fschools.find().sort("updated_at", -1):
        geo = doc.get("geo")
        if only_missing and isinstance(geo, dict) and "grounded" in str(geo.get("source", "")) and geo.get("precision") == "exact":
            continue
        if not doc.get("name"):
            continue
        candidates.append(doc)
        if len(candidates) >= limit:
            break

    stats = {"processed": 0, "exact": 0, "area": 0, "city": 0, "failed": 0, "items": []}
    for doc in candidates:
        geo, err = resolve_school_coordinates(doc, force_ai=True, use_cache=True)
        stats["processed"] += 1
        if not geo:
            stats["failed"] += 1
            if err and ("429" in err or "RESOURCE_EXHAUSTED" in err):
                stats["error"] = err
                break
            continue
        upd = {"geo": geo, "updated_at": datetime.utcnow()}
        existing_loc = (doc.get("locality") or "").strip()
        if geo.get("locality") and (not existing_loc or existing_loc.lower() in EXTERNAL_CITY_NAMES):
            upd["locality"] = geo["locality"]
        fschools.update_one({"_id": doc["_id"]}, {"$set": upd})
        prec = geo.get("precision", "area")
        stats[prec] = stats.get(prec, 0) + 1
        stats["items"].append({
            "id": str(doc["_id"]),
            "lat": geo["lat"],
            "lng": geo["lng"],
            "precision": prec,
            "locality": geo.get("locality", ""),
            "source": geo.get("source", ""),
        })
        time.sleep(0.25)
    return stats


def serialize_school_pin(doc):
    """Serialize a Fancy_Schools document into a Leaflet map pin dict."""
    geo = doc.get("geo") if isinstance(doc.get("geo"), dict) else None
    if not geo or geo.get("lat") is None or geo.get("lng") is None:
        return None
    lat, lng = float(geo["lat"]), float(geo["lng"])
    if not _in_gujarat(lat, lng):
        return None
    prec = (geo.get("precision") or "area").lower()
    if prec not in ("exact", "area", "city"):
        prec = "area"
    st = doc.get("stats") or {}
    return {
        "id": str(doc["_id"]),
        "name": (doc.get("name") or "Unnamed School").strip(),
        "school_type": _clean_text(doc.get("school_type") or ""),
        "board": _clean_text(doc.get("board") or ""),
        "contact_phone": _clean_text(doc.get("contact_phone") or ""),
        "address": _clean_text(doc.get("address") or ""),
        "locality": _clean_text(geo.get("locality") or doc.get("locality") or doc.get("mapped_locality") or ""),
        "city": _clean_text(geo.get("city") or DEFAULT_CITY),
        "pincode": _clean_text(geo.get("pincode") or ""),
        "lat": lat,
        "lng": lng,
        "precision": prec,
        "source": geo.get("source") or "",
        "confidence": float(geo.get("confidence") or 0),
        "bookings": int(st.get("bookings") or 0),
        "spend": float(st.get("spend") or 0),
        "students": int(st.get("students") or 0),
    }


def enrich_schools_with_geo(schools, active_coords):
    """
    Combine exact saved `geo` pins with locality-based area bubbles from `active_coords`
    for the Fancy Schools map (in-memory only; never overwrites saved `geo`).
    """
    pins = []
    prec_counts = {"exact": 0, "area": 0, "city": 0, "unmapped": 0}
    area_counts = {}
    area_coords = {}

    coords_ci = {}
    for k, v in (active_coords or {}).items():
        if not k or not v or len(v) < 2:
            continue
        try:
            la, lo = float(v[0]), float(v[1])
            coords_ci[str(k).strip().lower()] = (str(k).strip(), la, lo)
        except Exception:
            continue

    for s in schools:
        geo = s.get("geo") if isinstance(s.get("geo"), dict) else None
        if geo and geo.get("lat") is not None and geo.get("lng") is not None:
            prec = (geo.get("precision") or "area").lower()
            if prec not in ("exact", "area", "city"):
                prec = "area"
            prec_counts[prec] += 1
            loc_lbl = (geo.get("locality") or s.get("mapped_locality") or s.get("locality") or geo.get("city") or "").strip()
            if loc_lbl:
                ci_match = coords_ci.get(loc_lbl.lower())
                area_key = ci_match[0] if ci_match else loc_lbl
                s["mapped_locality"] = area_key
                area_counts[area_key] = area_counts.get(area_key, 0) + 1
                if area_key not in area_coords:
                    area_coords[area_key] = (ci_match[1], ci_match[2]) if ci_match else (float(geo["lat"]), float(geo["lng"]))
            pin = serialize_school_pin(s)
            if pin:
                pins.append(pin)
            continue

        loc_hint = (s.get("mapped_locality") or s.get("locality") or "").strip()
        ci_match = coords_ci.get(loc_hint.lower()) if loc_hint else None
        if ci_match:
            area_key, la, lo = ci_match
            s["mapped_locality"] = area_key
            s["area_geo"] = {
                "lat": la,
                "lng": lo,
                "locality": area_key,
                "precision": "area",
                "source": "locality_area",
            }
            prec_counts["area"] += 1
            area_counts[area_key] = area_counts.get(area_key, 0) + 1
            if area_key not in area_coords:
                area_coords[area_key] = (la, lo)
        else:
            prec_counts["unmapped"] += 1

    total_mapped = prec_counts["exact"] + prec_counts["area"] + prec_counts["city"]
    sorted_areas = sorted(area_counts.items(), key=lambda x: x[1], reverse=True)
    map_localities = []
    for loc, count in sorted_areas:
        la, lo = area_coords[loc]
        map_localities.append({
            "area": loc,
            "count": count,
            "percentage": round((count / max(total_mapped, 1)) * 100, 1),
            "lat": la,
            "lng": lo,
        })

    geo_stats = {
        "exact": prec_counts["exact"],
        "area": prec_counts["area"],
        "city": prec_counts["city"],
        "unmapped": prec_counts["unmapped"],
        "total_mapped": total_mapped,
        "coverage_pct": round((total_mapped / max(len(schools), 1)) * 100, 1) if schools else 0.0,
    }
    return pins, map_localities, geo_stats
