"""
Comprehensive School & Combined Area Targeting Intelligence Engine (Read-Only).

Guarantees strict COUNT INTEGRITY across multi-branch schools that lack explicit
branch/campus locations:
  - Every school in `Fancy_Schools` has EXACTLY ONE `primary_area` (explicit verified
    branch locality if present, otherwise majority student locality, else 'Unmapped / Other').
    Therefore: sum(area.primary_schools) == total_unique_schools (ZERO double-counting).
  - Every school booking & rupee is attributed strictly to that booking student's resolved
    locality (falling back to the school's explicit locality, else 'Unmapped / Other').
    Therefore: sum(area.school_bookings) == total_school_bookings and
               sum(area.school_revenue)  == total_school_revenue (ZERO double-counting).
  - For branch-untagged schools whose students span 2+ distinct areas, we also compute
    per-area `footprint_schools` (clearly marked with `footprint_shared_multi_branch`)
    and flag those schools as `multi_area_ambiguous` (`needs_branch_tag=True`) so you
    can see every area a school pulls customers from AND know which schools need branch tags.
  - Cross-joins Customer & Locality data so Area Target Score & School Target Score
    highlight where customer demand is high, walk-ins dominate, and schools are untouched/dormant.

Display date standard: dd-mm-yyyy.
"""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
import re

from website.fancy.fnormalizer import SCHOOL_ALIAS_MAP
from website.general.school_manager import normalize_school_display, normalize_school_key
from website.general.customer_insights import (
    MONTH_NAMES,
    DOW_NAMES,
    _norm_mobile,
    _to_float,
    _clean_label,
    _parse_date,
    _extract_customer_mobiles,
    _extract_booking_mobiles,
    _extract_fancy_items,
    _fmt_dmy,
    _pct,
    _pareto_top_share,
    _bucket_spend,
)

_KEY_STRIP_RE = re.compile(r"[^a-z0-9]+")

_GENERIC_SCHOOL_WORDS = {
    "school", "schools", "preschool", "pre", "play", "playgroup", "playschool",
    "high", "higher", "secondary", "primary", "public", "english", "gujarati",
    "hindi", "medium", "international", "global", "academy", "vidyalaya", "vidyalay",
    "vidya", "vidyamandir", "mandir", "sankul", "education", "trust", "convent",
    "foundation", "kids", "kidz", "junior", "juniors", "nursery", "kindergarten",
    "day", "care", "daycare", "the", "of", "and", "in", "at", "shree", "shri", "sri",
    "st", "saint", "smt", "mr", "dr", "ahmedabad", "maninagar", "khokhra", "ghodasar",
    "isanpur", "vastral", "vatva", "nikol", "odhav", "naroda", "amraiwadi", "bapunagar",
    "ctm", "branch", "campus", "east", "west", "new", "old", "no", "girls", "boys",
    "bal", "balmandir", "group", "institute", "centre", "center", "learning", "world",
    "house", "zone", "hub", "shala", "kendra", "bhavan", "vihar",
}


_TOKEN_SYNONYMS = {
    "sarswati": "saraswati",
    "sarasvati": "saraswati",
    "aanand": "anand",
    "aadarsh": "adarsh",
    "litle": "little",
    "nelsons": "nelson",
    "reubs": "rubes",
    "kapadia": "kapadiya",
    "amarose": "amaross",
    "vidhyalaya": "vidhyalay",
    "vidyalaya": "vidhyalay",
    "eurokids": "eurokids",
    "fairyland": "fairyland",
    "hiramanek": "hiramanek",
    "swaminarayan": "swaminarayan",
    "delhi": "dps",
}


def _school_core_tokens(name):
    """Extract normalized distinctive tokens from a school name for non-destructive possible-branch hints."""
    cleaned = re.sub(r"['’`]s\b", "", str(name or "").lower())
    cleaned = cleaned.replace("swami narayan", "swaminarayan")
    cleaned = cleaned.replace("hira manek", "hiramanek")
    cleaned = cleaned.replace("fairy land", "fairyland")
    cleaned = cleaned.replace("euro kids", "eurokids")
    cleaned = cleaned.replace("delhi public school", "dps")
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    toks = []
    for t in cleaned.split():
        if t in _GENERIC_SCHOOL_WORDS or len(t) < 3:
            continue
        toks.append(_TOKEN_SYNONYMS.get(t, t))
    return set(toks)


def _find_possible_existing_match(school_name, active_school_tokens):
    """
    Returns (existing_school_name, existing_bookings, existing_revenue) if an untouched
    prospect likely belongs to the same brand/chain as an existing booking school.
    Strict conservative match to avoid false positives.
    """
    ptoks = _school_core_tokens(school_name)
    if not ptoks:
        return None
    best = None
    for ex_name, ex_toks, ex_bk, ex_rev in active_school_tokens:
        if not ex_toks:
            continue
        inter = ptoks & ex_toks
        if not inter:
            continue
        is_hit = False
        if len(ex_toks) >= 2 and ex_toks.issubset(ptoks):
            is_hit = True
        elif len(ptoks) >= 2 and ptoks.issubset(ex_toks):
            is_hit = True
        elif len(ex_toks) == 1 and len(next(iter(ex_toks))) >= 5 and ex_toks.issubset(ptoks):
            is_hit = True
        elif len(ptoks) == 1 and len(next(iter(ptoks))) >= 5 and ptoks.issubset(ex_toks):
            is_hit = True
        if is_hit:
            cand = (len(inter), ex_rev, ex_bk, ex_name)
            if best is None or cand > best:
                best = cand
    if best:
        return {"name": best[3], "bookings": best[2], "revenue": round(best[1], 0)}
    return None


def _build_school_lookup(schools):
    """Build lookup dicts mapping canonical_key / lowercase name / alias -> school idx."""
    key_to_sidx = {}
    alias_to_sidx = {}
    for idx, s in enumerate(schools):
        name = _clean_label(s.get("name"), "")
        if not name:
            continue
        ck = s.get("canonical_key") or normalize_school_key(name)
        if ck:
            key_to_sidx.setdefault(ck, idx)
        alias_to_sidx.setdefault(name.lower(), idx)
        for al in (s.get("aliases") or []):
            als = str(al or "").strip().lower()
            if als:
                alias_to_sidx.setdefault(als, idx)
                alk = _KEY_STRIP_RE.sub("", als)
                if alk:
                    key_to_sidx.setdefault(alk, idx)
    return key_to_sidx, alias_to_sidx


def _match_school_idx(raw_school, key_to_sidx, alias_to_sidx):
    s = re.sub(r"\s+", " ", str(raw_school or "")).strip()
    if not s:
        return None
    low = s.lower()
    if low in alias_to_sidx:
        return alias_to_sidx[low]
    mapped = SCHOOL_ALIAS_MAP.get(low)
    if mapped:
        ml = mapped.lower()
        if ml in alias_to_sidx:
            return alias_to_sidx[ml]
        mk = _KEY_STRIP_RE.sub("", ml)
        if mk in key_to_sidx:
            return key_to_sidx[mk]
    canon, is_valid = normalize_school_display(s)
    if not is_valid:
        return None
    cl = canon.lower()
    if cl in alias_to_sidx:
        return alias_to_sidx[cl]
    ck = _KEY_STRIP_RE.sub("", cl)
    return key_to_sidx.get(ck)


def _norm_ratio(val, max_val):
    if not max_val or max_val <= 0:
        return 0.0
    return min(1.0, max(0.0, float(val) / float(max_val)))


def _build_school_insights(
    schools,
    cycle_docs,
    customers=None,
    customer_insights=None,
    active_cycle_name="",
):
    """
    Core builder for Fancy School & Combined Customer-School Targeting Intelligence.
    Mutates each in-memory school dict ONLY with `school["stats"]` (and fallback
    `mapped_locality` if missing and derivable from its students).
    """
    now = datetime.utcnow()
    d90 = now - timedelta(days=90)
    d180 = now - timedelta(days=180)
    d365 = now - timedelta(days=365)

    # Map customer mobile -> resolved locality so every booking carries its student's area
    mobile_to_loc = {}
    for c in (customers or []):
        cloc = _clean_label(c.get("mapped_locality") or c.get("locality"), "")
        if not cloc or cloc == "Unmapped / Other":
            continue
        for m in _extract_customer_mobiles(c):
            mobile_to_loc.setdefault(m, cloc)

    # Optional customer-insights lookup by locality name
    ci_loc_map = {}
    if isinstance(customer_insights, dict):
        for r in (customer_insights.get("localities") or []):
            lname = _clean_label(r.get("locality"), "")
            if lname:
                ci_loc_map[lname.lower()] = r

    key_to_sidx, alias_to_sidx = _build_school_lookup(schools)

    s_records = []
    for idx, s in enumerate(schools):
        explicit_loc = _clean_label(s.get("locality"), "")
        geo_obj = s.get("geo") if isinstance(s.get("geo"), dict) else None
        geo_loc = _clean_label(geo_obj.get("locality"), "") if (geo_obj and geo_obj.get("precision") in ("exact", "area")) else ""
        verified_loc = explicit_loc or geo_loc
        mapped_loc = _clean_label(s.get("mapped_locality"), "")
        if mapped_loc == "Unmapped / Other":
            mapped_loc = ""
        if not verified_loc and mapped_loc and s.get("address"):
            verified_loc = mapped_loc

        is_exact_pin = bool(geo_obj and geo_obj.get("precision") == "exact")
        s_records.append({
            "idx": idx,
            "id": str(s.get("_id") or ""),
            "name": _clean_label(s.get("name"), "Unnamed School"),
            "school_type": _clean_label(s.get("school_type"), ""),
            "board": _clean_label(s.get("board"), ""),
            "contact_phone": _clean_label(s.get("contact_phone"), ""),
            "contact_name": _clean_label(s.get("contact_name"), ""),
            "address": _clean_label(s.get("address"), ""),
            "outside_ahmedabad": bool(s.get("outside_ahmedabad")),
            "is_csv_prospect": bool(s.get("is_csv_prospect")),
            "verified_loc": verified_loc,
            "is_exact_pin": is_exact_pin,
            "bookings": 0,
            "active_cycle_bookings": 0,
            "items": 0,
            "spend": 0.0,
            "active_cycle_spend": 0.0,
            "max_order": 0.0,
            "student_bookings": Counter(),
            "cycles": set(),
            "in_active_cycle": False,
            "first_dt": None,
            "last_dt": None,
            "categories": Counter(),
            "dresses": Counter(),
            # Per-area attribution from booking student localities (100% additive!)
            "area_bookings": Counter(),
            "area_active_bookings": Counter(),
            "area_revenue": defaultdict(float),
            "area_students": defaultdict(set),
        })

    # Per-area customer/walk-in tracking directly from cycle bookings
    area_bk_totals = defaultdict(lambda: {
        "all_bookings": 0,
        "all_revenue": 0.0,
        "school_bookings": 0,
        "school_revenue": 0.0,
        "walkin_bookings": 0,
        "walkin_revenue": 0.0,
        "walkin_customers": set(),
        "school_customers": set(),
        "school_items": 0,
        "school_cats": Counter(),
    })

    total_all_bookings = 0
    total_all_revenue = 0.0
    school_bookings_total = 0
    school_revenue_total = 0.0
    school_items_total = 0
    walkin_bookings = 0
    walkin_revenue = 0.0
    unmatched_school_bookings = 0
    unmatched_school_revenue = 0.0

    cycle_stats = []
    monthly_stats = {m: {"month": MONTH_NAMES[m], "bookings": 0, "revenue": 0.0, "items": 0} for m in range(1, 13)}
    dow_stats = {d: {"day": DOW_NAMES[d], "bookings": 0, "revenue": 0.0} for d in range(7)}

    cat_map = defaultdict(lambda: {"count": 0, "qty": 0, "revenue": 0.0, "schools": set()})
    dress_counter = Counter()
    type_map = defaultdict(lambda: {"schools": 0, "bookings": 0, "revenue": 0.0})

    seen_school_ever = set()

    for cyc in cycle_docs:
        cname = cyc["name"]
        col_name = cyc["collection_name"]
        is_active = cyc["status"] == "active"
        docs = cyc["docs"]

        cy_all_b = 0
        cy_all_rev = 0.0
        cy_sch_b = 0
        cy_sch_rev = 0.0
        cy_sch_items = 0
        cy_schools = set()
        cy_new = 0
        cy_returning = 0

        for doc in docs:
            amt = _to_float(doc.get("total_price"))
            if amt <= 0:
                amt = _to_float(doc.get("price"))
            dt = _parse_date(doc.get("start_date")) or _parse_date(doc.get("timestamp"))
            items_list, qty = _extract_fancy_items(doc)
            raw_sch = doc.get("school")

            bmobs = _extract_booking_mobiles(doc)
            pmob = bmobs[0] if bmobs else ""
            student_loc = ""
            for m in bmobs:
                if m in mobile_to_loc:
                    student_loc = mobile_to_loc[m]
                    break

            total_all_bookings += 1
            total_all_revenue += amt
            cy_all_b += 1
            cy_all_rev += amt

            canon_sch, is_valid_sch = normalize_school_display(raw_sch)
            if not is_valid_sch:
                walkin_bookings += 1
                walkin_revenue += amt
                bk_area = student_loc or "Unmapped / Other"
                ab = area_bk_totals[bk_area]
                ab["all_bookings"] += 1
                ab["all_revenue"] += amt
                ab["walkin_bookings"] += 1
                ab["walkin_revenue"] += amt
                if pmob:
                    ab["walkin_customers"].add(pmob)
                continue

            sidx = _match_school_idx(raw_sch, key_to_sidx, alias_to_sidx)
            if sidx is None:
                unmatched_school_bookings += 1
                unmatched_school_revenue += amt
                bk_area = student_loc or "Unmapped / Other"
                ab = area_bk_totals[bk_area]
                ab["all_bookings"] += 1
                ab["all_revenue"] += amt
                ab["walkin_bookings"] += 1
                ab["walkin_revenue"] += amt
                continue

            rec = s_records[sidx]
            bk_area = student_loc or rec["verified_loc"] or "Unmapped / Other"

            rec["bookings"] += 1
            rec["items"] += qty
            rec["spend"] += amt
            if amt > rec["max_order"]:
                rec["max_order"] = amt
            rec["cycles"].add(cname)
            if is_active:
                rec["in_active_cycle"] = True
                rec["active_cycle_bookings"] += 1
                rec["active_cycle_spend"] += amt
                rec["area_active_bookings"][bk_area] += 1

            rec["area_bookings"][bk_area] += 1
            rec["area_revenue"][bk_area] += amt
            if pmob:
                rec["student_bookings"][pmob] += 1
                rec["area_students"][bk_area].add(pmob)

            if dt:
                if rec["first_dt"] is None or dt < rec["first_dt"]:
                    rec["first_dt"] = dt
                if rec["last_dt"] is None or dt > rec["last_dt"]:
                    rec["last_dt"] = dt

            ab = area_bk_totals[bk_area]
            ab["all_bookings"] += 1
            ab["all_revenue"] += amt
            ab["school_bookings"] += 1
            ab["school_revenue"] += amt
            ab["school_items"] += qty
            if pmob:
                ab["school_customers"].add(pmob)

            school_bookings_total += 1
            school_revenue_total += amt
            school_items_total += qty
            cy_sch_b += 1
            cy_sch_rev += amt
            cy_sch_items += qty

            if sidx not in cy_schools:
                cy_schools.add(sidx)
                if sidx in seen_school_ever:
                    cy_returning += 1
                else:
                    cy_new += 1
                    seen_school_ever.add(sidx)

            if dt:
                ms = monthly_stats[dt.month]
                ms["bookings"] += 1
                ms["revenue"] += amt
                ms["items"] += qty
                ds = dow_stats[dt.weekday()]
                ds["bookings"] += 1
                ds["revenue"] += amt

            for cat, dress, q, line_amt in items_list:
                rec["categories"][cat] += q
                ab["school_cats"][cat] += q
                if dress:
                    rec["dresses"][dress] += q
                    dress_counter[dress] += q
                cm = cat_map[cat]
                cm["count"] += 1
                cm["qty"] += q
                cm["revenue"] += (line_amt if line_amt > 0 else (amt / max(len(items_list), 1)))
                cm["schools"].add(sidx)

        cycle_stats.append({
            "name": cname,
            "collection": col_name,
            "status": "active" if is_active else "closed",
            "schools": len(cy_schools),
            "new_schools": cy_new,
            "returning_schools": cy_returning,
            "bookings": cy_sch_b,
            "all_bookings": cy_all_b,
            "school_booking_share": _pct(cy_sch_b, cy_all_b),
            "revenue": round(cy_sch_rev, 0),
            "school_rev_share": _pct(cy_sch_rev, cy_all_rev),
            "items": cy_sch_items,
            "aov": round(cy_sch_rev / max(cy_sch_b, 1), 0) if cy_sch_b else 0,
            "avg_per_school": round(cy_sch_rev / max(len(cy_schools), 1), 0) if cy_schools else 0,
        })

    # ── Resolve Primary Area & Location Integrity Status for every school ──
    loc_integrity_counts = Counter()
    all_area_names = set(area_bk_totals.keys())
    for ci_row in ci_loc_map.values():
        if ci_row.get("locality"):
            all_area_names.add(ci_row["locality"])

    loc_agg = {}

    def _ensure_loc(name):
        nm = _clean_label(name, "Unmapped / Other")
        if nm not in loc_agg:
            loc_agg[nm] = {
                "locality": nm,
                # Additive primary counts (sum == total_unique_schools!)
                "primary_schools": 0,
                "primary_touched": 0,
                "primary_active_cycle": 0,
                "primary_dormant": 0,
                "primary_untouched": 0,
                "primary_verified": 0,
                "primary_multi_area": 0,
                "exact_pins": 0,
                # Footprint (unique schools reaching students in this area — overlap explicitly tracked)
                "footprint_school_ids": set(),
                "footprint_active_ids": set(),
                "footprint_dormant_ids": set(),
                "footprint_untouched_ids": set(),
                "footprint_shared_ids": set(),
                "footprint_exclusive_ids": set(),
                "schools_list": [],
                "primary_top_school": ("", 0.0),
                "categories": Counter(),
            }
        return loc_agg[nm]

    for nm in all_area_names:
        if nm:
            _ensure_loc(nm)

    spend_buckets_def = [
        ("< ₹1k", 0, 1000),
        ("₹1k – ₹3k", 1000, 3000),
        ("₹3k – ₹7.5k", 3000, 7500),
        ("₹7.5k – ₹20k", 7500, 20000),
        ("₹20k+", 20000, None),
    ]
    bucket_counts = {b[0]: {"label": b[0], "schools": 0, "revenue": 0.0} for b in spend_buckets_def}

    segments = {
        "flagship": {"key": "flagship", "label": "Flagship Partners", "desc": "Spend ≥ ₹7,500 or 10+ bookings", "schools": 0, "revenue": 0.0, "color": "#d4af37"},
        "active": {"key": "active", "label": "Active Regulars", "desc": "3–9 bookings", "schools": 0, "revenue": 0.0, "color": "#10b981"},
        "growing": {"key": "growing", "label": "Growing / Occasional", "desc": "1–2 bookings", "schools": 0, "revenue": 0.0, "color": "#38bdf8"},
        "prospect": {"key": "prospect", "label": "Listed Prospects", "desc": "0 linked bookings", "schools": 0, "revenue": 0.0, "color": "#64748b"},
    }
    recency = {"d90": 0, "d180": 0, "d365": 0, "older": 0, "never": 0}

    school_rows = []
    school_spends = []
    active_schools_total = 0
    active_cycle_schools_total = 0
    dormant_schools_total = 0
    prospect_schools_total = 0
    repeat_schools_total = 0
    multi_cycle_schools_total = 0

    for rec in s_records:
        idx = rec["idx"]
        b = rec["bookings"]
        sp = rec["spend"]
        students_cnt = len(rec["student_bookings"])
        repeat_students = sum(1 for v in rec["student_bookings"].values() if v >= 2)
        rep_rate = _pct(repeat_students, students_cnt) if students_cnt else 0.0
        aov = round(sp / b, 0) if b > 0 else 0
        avg_per_student = round(sp / students_cnt, 0) if students_cnt > 0 else 0
        top_cat = rec["categories"].most_common(1)[0][0] if rec["categories"] else "—"
        top_dress = rec["dresses"].most_common(1)[0][0] if rec["dresses"] else "—"

        mapped_area_items = [
            (ar, cnt)
            for ar, cnt in rec["area_bookings"].items()
            if ar and ar != "Unmapped / Other"
        ]
        mapped_area_items.sort(key=lambda x: (-x[1], -rec["area_revenue"].get(x[0], 0.0), x[0]))
        areas_count = len(mapped_area_items)

        area_breakdown = []
        all_sch_areas = sorted(
            rec["area_bookings"].items(),
            key=lambda x: (-x[1], -rec["area_revenue"].get(x[0], 0.0), x[0]),
        )
        for ar, cnt in all_sch_areas:
            area_breakdown.append({
                "area": ar,
                "bookings": cnt,
                "active_cycle_bookings": rec["area_active_bookings"].get(ar, 0),
                "students": len(rec["area_students"].get(ar, set())),
                "revenue": round(rec["area_revenue"].get(ar, 0.0), 0),
                "share_pct": _pct(cnt, b) if b else 0.0,
            })

        if rec["verified_loc"]:
            loc_status = "verified"
            primary_area = rec["verified_loc"]
            needs_branch_tag = False
        elif areas_count >= 2:
            loc_status = "multi_area_ambiguous"
            primary_area = mapped_area_items[0][0]
            needs_branch_tag = True
        elif areas_count == 1:
            loc_status = "inferred_single"
            primary_area = mapped_area_items[0][0]
            needs_branch_tag = False
        else:
            loc_status = "unknown"
            primary_area = "Unmapped / Other"
            needs_branch_tag = False

        rec["location_status"] = loc_status
        rec["primary_area"] = primary_area
        rec["areas_count"] = areas_count
        rec["needs_branch_tag"] = needs_branch_tag
        rec["area_breakdown"] = area_breakdown
        loc_integrity_counts[loc_status] += 1

        if not schools[idx].get("mapped_locality") and primary_area != "Unmapped / Other":
            schools[idx]["mapped_locality"] = primary_area

        is_touched = b > 0
        is_active_cyc = bool(rec["in_active_cycle"])
        is_dormant = bool(is_touched and not is_active_cyc)
        is_untouched = not is_touched

        # Register in EXACTLY ONE primary area bucket (guarantees sum == total_unique_schools)
        pla = _ensure_loc(primary_area)
        pla["primary_schools"] += 1
        if is_touched:
            pla["primary_touched"] += 1
        if is_active_cyc:
            pla["primary_active_cycle"] += 1
        elif is_dormant:
            pla["primary_dormant"] += 1
        else:
            pla["primary_untouched"] += 1
        if loc_status == "verified":
            pla["primary_verified"] += 1
        if needs_branch_tag:
            pla["primary_multi_area"] += 1
        if rec["is_exact_pin"]:
            pla["exact_pins"] += 1
        if sp > pla["primary_top_school"][1] or (not pla["primary_top_school"][0] and rec["name"]):
            pla["primary_top_school"] = (rec["name"], sp)
        pla["categories"].update(rec["categories"])

        # Register in footprint buckets (every area where this school has students OR verified branch)
        footprint_areas = {ar for ar, _ in mapped_area_items}
        if rec["verified_loc"] and rec["verified_loc"] != "Unmapped / Other":
            footprint_areas.add(rec["verified_loc"])
        if not footprint_areas:
            footprint_areas.add("Unmapped / Other")

        is_shared = len(footprint_areas - {"Unmapped / Other"}) >= 2
        for fa in footprint_areas:
            fla = _ensure_loc(fa)
            fla["footprint_school_ids"].add(rec["id"])
            if is_active_cyc:
                fla["footprint_active_ids"].add(rec["id"])
            elif is_dormant:
                fla["footprint_dormant_ids"].add(rec["id"])
            else:
                fla["footprint_untouched_ids"].add(rec["id"])
            if is_shared:
                fla["footprint_shared_ids"].add(rec["id"])
            else:
                fla["footprint_exclusive_ids"].add(rec["id"])

            ar_bk = rec["area_bookings"].get(fa, 0)
            ar_stu = len(rec["area_students"].get(fa, set()))
            ar_rev = round(rec["area_revenue"].get(fa, 0.0), 0)
            ar_act_bk = rec["area_active_bookings"].get(fa, 0)
            fla["schools_list"].append({
                "id": rec["id"],
                "name": rec["name"],
                "bookings": ar_bk,
                "active_cycle_bookings": ar_act_bk,
                "total_bookings": b,
                "students": ar_stu,
                "total_students": students_cnt,
                "revenue": ar_rev,
                "total_revenue": round(sp, 0),
                "is_primary_here": (fa == primary_area),
                "is_multi_area": needs_branch_tag,
                "areas_count": areas_count,
                "location_status": loc_status,
                "status": "Active Cycle" if is_active_cyc else ("Dormant" if is_dormant else "Untouched"),
            })

        t_lbl = rec["school_type"] or "Unspecified"
        type_map[t_lbl]["schools"] += 1
        type_map[t_lbl]["bookings"] += b
        type_map[t_lbl]["revenue"] += sp

        if is_touched:
            active_schools_total += 1
            school_spends.append(sp)
            if b >= 2:
                repeat_schools_total += 1
            if len(rec["cycles"]) >= 2:
                multi_cycle_schools_total += 1
            if is_active_cyc:
                active_cycle_schools_total += 1
            else:
                dormant_schools_total += 1

            blbl = _bucket_spend(sp, spend_buckets_def)
            bucket_counts[blbl]["schools"] += 1
            bucket_counts[blbl]["revenue"] += sp

            if sp >= 7500 or b >= 10:
                seg_k = "flagship"
                tier_lbl = "Flagship"
            elif b >= 3:
                seg_k = "active"
                tier_lbl = "Active"
            else:
                seg_k = "growing"
                tier_lbl = "Growing"

            ldt = rec["last_dt"]
            if ldt is None:
                recency["older"] += 1
            elif ldt >= d90:
                recency["d90"] += 1
            elif ldt >= d180:
                recency["d180"] += 1
            elif ldt >= d365:
                recency["d365"] += 1
            else:
                recency["older"] += 1
        else:
            prospect_schools_total += 1
            seg_k = "prospect"
            tier_lbl = "Prospect"
            recency["never"] += 1

        segments[seg_k]["schools"] += 1
        segments[seg_k]["revenue"] += sp

        top_spread_text = " · ".join(f"{ab['area']}: {ab['bookings']}" for ab in area_breakdown[:3])
        if len(area_breakdown) > 3:
            top_spread_text += f" +{len(area_breakdown) - 3}"

        st_obj = {
            "bookings": b,
            "active_cycle_bookings": rec["active_cycle_bookings"],
            "students": students_cnt,
            "repeat_students": repeat_students,
            "repeat_rate": rep_rate,
            "items": rec["items"],
            "spend": round(sp, 0),
            "active_cycle_spend": round(rec["active_cycle_spend"], 0),
            "avg_spend": aov,
            "avg_per_student": avg_per_student,
            "max_order": round(rec["max_order"], 0),
            "cycles": len(rec["cycles"]),
            "in_active_cycle": is_active_cyc,
            "is_dormant": is_dormant,
            "is_untouched": is_untouched,
            "lifecycle": "Active Cycle" if is_active_cyc else ("Dormant" if is_dormant else "Untouched"),
            "last_date": _fmt_dmy(rec["last_dt"]),
            "first_date": _fmt_dmy(rec["first_dt"]),
            "tier": tier_lbl,
            "seg": seg_k,
            "top_category": top_cat,
            "top_dress": top_dress,
            "top_locality": primary_area,
            "primary_area": primary_area,
            "location_status": loc_status,
            "areas_count": areas_count,
            "needs_branch_tag": needs_branch_tag,
            "area_breakdown": area_breakdown,
            "area_spread_text": top_spread_text,
        }
        schools[idx]["stats"] = st_obj

        school_rows.append({
            "id": rec["id"],
            "name": rec["name"],
            "school_type": rec["school_type"] or "—",
            "board": rec["board"] or "—",
            "contact_phone": rec["contact_phone"] or "",
            "address": rec["address"] or "",
            "outside_ahmedabad": rec["outside_ahmedabad"],
            "is_csv_prospect": rec["is_csv_prospect"],
            "locality": primary_area,
            "primary_area": primary_area,
            "location_status": loc_status,
            "areas_count": areas_count,
            "needs_branch_tag": needs_branch_tag,
            "area_breakdown": area_breakdown[:8],
            "area_spread_text": top_spread_text,
            "tier": tier_lbl,
            "lifecycle": st_obj["lifecycle"],
            "in_active_cycle": is_active_cyc,
            "is_dormant": is_dormant,
            "is_untouched": is_untouched,
            "bookings": b,
            "active_cycle_bookings": rec["active_cycle_bookings"],
            "students": students_cnt,
            "repeat_rate": rep_rate,
            "items": rec["items"],
            "revenue": round(sp, 0),
            "revenue_share": _pct(sp, school_revenue_total),
            "avg_spend": aov,
            "avg_per_student": avg_per_student,
            "max_order": round(rec["max_order"], 0),
            "cycles": len(rec["cycles"]),
            "last_date": _fmt_dmy(rec["last_dt"]),
            "top_category": top_cat,
            "top_dress": top_dress,
            "pin_pct": 100.0 if rec["is_exact_pin"] else 0.0,
            "is_unmapped": primary_area == "Unmapped / Other",
        })

    # ── Build Area Coverage + Combined Customer-School Target Table ──
    mapped_area_keys = [k for k in loc_agg if k != "Unmapped / Other"]
    max_cust_rev = 1.0
    max_remaining = 1.0
    max_walkin_rev = 1.0
    max_avg_spend = 1.0
    for k in mapped_area_keys:
        ci_r = ci_loc_map.get(k.lower()) or {}
        ab = area_bk_totals.get(k) or {}
        la = loc_agg[k]
        crev = float(ci_r.get("revenue") or ab.get("all_revenue") or 0.0)
        wrev = float(ab.get("walkin_revenue") or 0.0)
        rem = la["primary_dormant"] + la["primary_untouched"] + len(la["footprint_dormant_ids"]) * 0.35
        avgs = float(ci_r.get("avg_spend") or 0.0)
        if crev > max_cust_rev: max_cust_rev = crev
        if wrev > max_walkin_rev: max_walkin_rev = wrev
        if rem > max_remaining: max_remaining = rem
        if avgs > max_avg_spend: max_avg_spend = avgs

    locality_rows = []
    area_score_map = {}

    for loc, la in loc_agg.items():
        is_unmapped = (loc == "Unmapped / Other")
        ab = area_bk_totals.get(loc) or {}
        ci_r = ci_loc_map.get(loc.lower()) or {}

        cust_total = int(ci_r.get("customers") or 0)
        cust_buyers = int(ci_r.get("active_customers") or 0)
        cust_repeat_rate = float(ci_r.get("repeat_rate") or 0.0)
        cust_total_rev = round(float(ci_r.get("revenue") or ab.get("all_revenue") or 0.0), 0)
        cust_avg_spend = round(float(ci_r.get("avg_spend") or 0.0), 0)

        sch_bk = int(ab.get("school_bookings") or 0)
        sch_rev = round(float(ab.get("school_revenue") or 0.0), 0)
        sch_items = int(ab.get("school_items") or 0)
        walkin_bk = int(ab.get("walkin_bookings") or 0)
        walkin_rev = round(float(ab.get("walkin_revenue") or 0.0), 0)
        all_bk = int(ab.get("all_bookings") or 0)
        all_rev = round(float(ab.get("all_revenue") or 0.0), 0)

        school_capture_pct = _pct(sch_rev, all_rev) if all_rev > 0 else 0.0
        walkin_pct = _pct(walkin_rev, all_rev) if all_rev > 0 else 0.0

        prim_total = la["primary_schools"]
        prim_touched = la["primary_touched"]
        prim_act = la["primary_active_cycle"]
        prim_dorm = la["primary_dormant"]
        prim_unt = la["primary_untouched"]
        prim_rem = prim_dorm + prim_unt
        touch_pct = _pct(prim_touched, prim_total) if prim_total else 0.0
        cycle_touch_pct = _pct(prim_act, prim_total) if prim_total else 0.0

        fp_total = len(la["footprint_school_ids"])
        fp_act = len(la["footprint_active_ids"])
        fp_dorm = len(la["footprint_dormant_ids"])
        fp_unt = len(la["footprint_untouched_ids"])
        fp_shared = len(la["footprint_shared_ids"])
        fp_excl = len(la["footprint_exclusive_ids"])

        slist = sorted(
            la["schools_list"],
            key=lambda x: (-x["bookings"], -x["revenue"], -x["total_revenue"], x["name"]),
        )

        if is_unmapped:
            target_score = 0
            target_action = "Clean Addresses"
            target_reason = f"{cust_total} unmapped customers / {prim_total} unknown-location schools — map addresses first."
        else:
            d_pts = 30.0 * _norm_ratio(cust_total_rev, max_cust_rev)
            gap_raw = prim_rem + fp_dorm * 0.35
            g_pts = 25.0 * _norm_ratio(gap_raw, max_remaining)
            low_cap_factor = (1.0 - (school_capture_pct / 100.0)) if all_rev > 0 else 0.5
            w_pts = 25.0 * (0.65 * _norm_ratio(walkin_rev, max_walkin_rev) + 0.35 * low_cap_factor)
            l_pts = 20.0 * (0.55 * _norm_ratio(cust_avg_spend, max_avg_spend) + 0.45 * min(1.0, cust_repeat_rate / 50.0))
            target_score = int(round(min(100.0, d_pts + g_pts + w_pts + l_pts)))

            if target_score >= 60 and (prim_rem >= 2 or fp_dorm >= 3):
                target_action = "Priority Target"
            elif walkin_pct >= 55 and all_rev >= 5000:
                target_action = "Capture Walk-ins"
            elif prim_dorm >= 2 or fp_dorm >= 4:
                target_action = "Reactivate Schools"
            elif prim_act >= 2 and sch_rev >= 10000:
                target_action = "Defend & Grow"
            else:
                target_action = "Monitor / Seed"

            parts = []
            if cust_total > 0:
                parts.append(f"{cust_total} cust (₹{cust_total_rev:,.0f})")
            if walkin_pct >= 45 and walkin_bk > 0:
                parts.append(f"{walkin_pct:.0f}% walk-in upside")
            elif sch_rev > 0:
                parts.append(f"{school_capture_pct:.0f}% school capture")
            if prim_dorm > 0 or prim_unt > 0:
                parts.append(f"{prim_dorm} dormant · {prim_unt} untouched left")
            elif fp_dorm > 0:
                parts.append(f"{fp_dorm} dormant footprint schools")
            target_reason = " · ".join(parts) if parts else "Emerging locality"

        area_score_map[loc] = target_score

        locality_rows.append({
            "locality": loc,
            "is_unmapped": is_unmapped,
            "schools": prim_total,
            "primary_schools": prim_total,
            "active_schools": prim_touched,
            "primary_touched": prim_touched,
            "primary_active_cycle": prim_act,
            "primary_dormant": prim_dorm,
            "primary_untouched": prim_unt,
            "primary_remaining": prim_rem,
            "primary_verified": la["primary_verified"],
            "primary_multi_area": la["primary_multi_area"],
            "touch_pct": touch_pct,
            "cycle_touch_pct": cycle_touch_pct,
            "exact_pins": la["exact_pins"],
            "footprint_schools": fp_total,
            "footprint_active_cycle": fp_act,
            "footprint_dormant": fp_dorm,
            "footprint_untouched": fp_unt,
            "footprint_shared_multi_branch": fp_shared,
            "footprint_exclusive": fp_excl,
            "bookings": sch_bk,
            "students": len(ab.get("school_customers") or set()),
            "items": sch_items,
            "revenue": sch_rev,
            "revenue_share": _pct(sch_rev, school_revenue_total),
            "avg_per_school": round(sch_rev / max(fp_act + fp_dorm, 1), 0) if (fp_act + fp_dorm) else 0,
            "cust_total": cust_total,
            "cust_buyers": cust_buyers,
            "cust_total_rev": cust_total_rev,
            "cust_avg_spend": cust_avg_spend,
            "cust_repeat_rate": cust_repeat_rate,
            "walkin_bookings": walkin_bk,
            "walkin_revenue": walkin_rev,
            "walkin_pct": walkin_pct,
            "all_area_bookings": all_bk,
            "all_area_revenue": all_rev,
            "school_capture_pct": school_capture_pct,
            "target_score": target_score,
            "target_action": target_action,
            "target_reason": target_reason,
            "top_school": slist[0]["name"] if slist else (la["primary_top_school"][0] or "—"),
            "top_category": la["categories"].most_common(1)[0][0] if la["categories"] else "—",
            "schools_list": slist,
        })

    locality_rows.sort(key=lambda x: (not x["is_unmapped"], x["target_score"], x["revenue"], x["cust_total_rev"]), reverse=True)

    # ── Detect possible-existing brand/branch matches for untouched prospects (read-only) ──
    id_to_school_doc = {str(sdoc.get("_id") or ""): sdoc for sdoc in schools}
    active_school_tokens = [
        (r["name"], _school_core_tokens(r["name"]), r["bookings"], r["revenue"])
        for r in school_rows
        if r["bookings"] > 0
    ]
    new_prospects_count = 0
    possible_branch_count = 0
    outside_city_count = 0
    for sr in school_rows:
        sr["possible_existing_match"] = None
        sr["prospect_kind"] = ""
        if sr["outside_ahmedabad"]:
            outside_city_count += 1
        if sr["is_untouched"]:
            if sr["outside_ahmedabad"]:
                sr["prospect_kind"] = "outside_city"
            else:
                match = _find_possible_existing_match(sr["name"], active_school_tokens)
                if match:
                    sr["possible_existing_match"] = match
                    sr["prospect_kind"] = "possible_branch"
                    possible_branch_count += 1
                else:
                    sr["prospect_kind"] = "brand_new"
                    new_prospects_count += 1
        sdoc = id_to_school_doc.get(sr["id"])
        if sdoc and isinstance(sdoc.get("stats"), dict):
            sdoc["stats"]["possible_existing_match"] = sr["possible_existing_match"]
            sdoc["stats"]["prospect_kind"] = sr["prospect_kind"]
            sdoc["stats"]["outside_ahmedabad"] = sr["outside_ahmedabad"]

    # ── Compute School Target Score & Action for every school ──
    max_sch_rev = max((r["revenue"] for r in school_rows), default=1.0) or 1.0
    max_sch_bk = max((r["bookings"] for r in school_rows), default=1.0) or 1.0

    for sr in school_rows:
        area_sc = area_score_map.get(sr["primary_area"], 30)
        hist_val = 0.65 * _norm_ratio(sr["revenue"], max_sch_rev) + 0.35 * _norm_ratio(sr["bookings"], max_sch_bk)
        cyc_bonus = min(1.0, sr["cycles"] / 3.0)

        if sr["is_dormant"]:
            t_score = int(round(min(100.0, 42.0 + 36.0 * hist_val + 14.0 * cyc_bonus + 8.0 * (area_sc / 100.0))))
            t_action = "Reactivate Now" if (sr["bookings"] >= 2 or sr["revenue"] >= 800) else "Re-engage"
            t_reason = f"Past: ₹{sr['revenue']:,.0f} ({sr['bookings']} bkgs, {sr['cycles']} cy) · 0 bookings this cycle"
        elif sr["is_untouched"]:
            if sr["prospect_kind"] == "outside_city":
                t_score = 5
                t_action = "Skip (Outside City)"
                t_reason = "Address appears outside Ahmedabad"
            elif sr["prospect_kind"] == "possible_branch":
                pm = sr["possible_existing_match"]
                t_score = int(round(min(100.0, 35.0 + 48.0 * (area_sc / 100.0))))
                t_action = "Verify Branch"
                t_reason = f"Possible branch of existing '{pm['name']}' (₹{pm['revenue']:,.0f}, {pm['bookings']} bkgs)"
            else:
                t_score = int(round(min(100.0, 32.0 + 50.0 * (area_sc / 100.0) + (10.0 if sr["location_status"] == "verified" else 0.0))))
                t_action = "New Lead (Contact)"
                t_reason = f"Brand-new untouched school in {sr['primary_area']} (area score {area_sc})"
        elif sr["bookings"] >= 10 or sr["revenue"] >= 7500:
            t_score = int(round(min(100.0, 50.0 + 35.0 * hist_val + 15.0 * (area_sc / 100.0))))
            t_action = "Defend Flagship"
            t_reason = f"Active cycle flagship · {sr['active_cycle_bookings']} bkgs this cycle · ₹{sr['revenue']:,.0f} lifetime"
        else:
            t_score = int(round(min(100.0, 32.0 + 35.0 * hist_val + 25.0 * (area_sc / 100.0) + 8.0 * cyc_bonus)))
            t_action = "Upsell / Expand"
            t_reason = f"Active in {sr['primary_area']} · {sr['students']} stu · room to grow bulk orders"

        if sr["needs_branch_tag"]:
            t_reason = f"{t_reason} · Untagged across {sr['areas_count']} areas"

        sr["target_score"] = t_score
        sr["target_action"] = t_action
        sr["target_reason"] = t_reason
        sdoc = id_to_school_doc.get(sr["id"])
        if sdoc and isinstance(sdoc.get("stats"), dict):
            sdoc["stats"]["target_score"] = t_score
            sdoc["stats"]["target_action"] = t_action
            sdoc["stats"]["target_reason"] = t_reason

    school_rows.sort(key=lambda x: (x["revenue"], x["bookings"], x["students"]), reverse=True)

    action_rank = {
        "Reactivate Now": 0,
        "New Lead (Contact)": 1,
        "Verify Branch": 2,
        "Re-engage": 3,
        "Upsell / Expand": 4,
        "Defend Flagship": 5,
        "Skip (Outside City)": 6,
    }
    target_schools = sorted(
        school_rows,
        key=lambda x: (action_rank.get(x["target_action"], 5), -x["target_score"], -x["revenue"]),
    )
    multi_branch_schools = sorted(
        [r for r in school_rows if r["needs_branch_tag"]],
        key=lambda x: (-x["areas_count"], -x["bookings"], -x["revenue"]),
    )

    mapped_locs = [r for r in locality_rows if not r["is_unmapped"]]
    active_rows = [r for r in school_rows if r["bookings"] > 0]
    top_rev_school = active_rows[0] if active_rows else None
    top_vol_school = max(active_rows, key=lambda x: (x["students"], x["bookings"]), default=None)
    qual_avg = [r for r in active_rows if r["bookings"] >= 3]
    top_avg_school = max(qual_avg, key=lambda x: x["avg_spend"], default=top_rev_school)
    top_repeat_school = max(qual_avg, key=lambda x: (x["cycles"], x["repeat_rate"], x["bookings"]), default=None)
    top_rev_loc = max(mapped_locs, key=lambda x: x["revenue"], default=None)
    top_target_loc = mapped_locs[0] if mapped_locs else None
    top_dormant_school = next((r for r in target_schools if r["is_dormant"]), None)

    top5_school_rev_share = round(sum(r["revenue_share"] for r in active_rows[:5]), 1)
    top10_school_rev_share, top10_school_count = _pareto_top_share(school_spends, 0.10)

    categories = []
    for cat, cm in cat_map.items():
        categories.append({
            "name": cat,
            "bookings": cm["count"],
            "qty": cm["qty"],
            "revenue": round(cm["revenue"], 0),
            "revenue_share": _pct(cm["revenue"], school_revenue_total),
            "schools": len(cm["schools"]),
            "avg_price": round(cm["revenue"] / max(cm["qty"], 1), 0),
        })
    categories.sort(key=lambda x: (x["revenue"], x["qty"]), reverse=True)

    top_dresses = [{"name": n, "qty": q} for n, q in dress_counter.most_common(15)]

    school_types = [
        {"name": k, "schools": v["schools"], "bookings": v["bookings"], "revenue": round(v["revenue"], 0)}
        for k, v in sorted(type_map.items(), key=lambda x: (x[1]["revenue"], x[1]["schools"]), reverse=True)
    ]

    spend_buckets = []
    max_b_sch = max((v["schools"] for v in bucket_counts.values()), default=1) or 1
    for b in spend_buckets_def:
        item = bucket_counts[b[0]]
        spend_buckets.append({
            "label": item["label"],
            "schools": item["schools"],
            "pct_schools": _pct(item["schools"], active_schools_total),
            "revenue": round(item["revenue"], 0),
            "pct_revenue": _pct(item["revenue"], school_revenue_total),
            "bar_pct": _pct(item["schools"], max_b_sch),
        })

    segment_list = []
    for k in ("flagship", "active", "growing", "prospect"):
        sg = segments[k]
        segment_list.append({
            "key": sg["key"],
            "label": sg["label"],
            "desc": sg["desc"],
            "color": sg["color"],
            "schools": sg["schools"],
            "pct_schools": _pct(sg["schools"], len(schools)),
            "revenue": round(sg["revenue"], 0),
            "pct_revenue": _pct(sg["revenue"], school_revenue_total),
        })

    monthly_list = [
        {"month": v["month"], "bookings": v["bookings"], "revenue": round(v["revenue"], 0), "items": v["items"]}
        for v in monthly_stats.values()
    ]
    dow_list = [
        {"day": v["day"], "bookings": v["bookings"], "revenue": round(v["revenue"], 0)}
        for v in dow_stats.values()
    ]

    top_spenders = school_rows[:15]
    top_repeaters = sorted(active_rows, key=lambda x: (x["bookings"], x["cycles"], x["revenue"]), reverse=True)[:15]

    sum_primary = sum(r["primary_schools"] for r in locality_rows)
    sum_footprint = sum(r["footprint_schools"] for r in locality_rows)
    sum_area_sch_bk = sum(r["bookings"] for r in locality_rows)
    sum_area_sch_rev = round(sum(r["revenue"] for r in locality_rows), 0)

    integrity = {
        "total_unique_schools": len(schools),
        "sum_primary_schools": sum_primary,
        "primary_matches_total": (sum_primary == len(schools)),
        "sum_footprint_touchpoints": sum_footprint,
        "footprint_overlap_delta": max(0, sum_footprint - len(schools)),
        "verified_branch_schools": loc_integrity_counts.get("verified", 0),
        "inferred_single_schools": loc_integrity_counts.get("inferred_single", 0),
        "multi_area_untagged_schools": loc_integrity_counts.get("multi_area_ambiguous", 0),
        "unknown_location_schools": loc_integrity_counts.get("unknown", 0),
        "sum_area_school_bookings": sum_area_sch_bk,
        "total_school_bookings": school_bookings_total,
        "bookings_match_total": (sum_area_sch_bk == school_bookings_total),
        "sum_area_school_revenue": sum_area_sch_rev,
        "total_school_revenue": round(school_revenue_total, 0),
    }

    summary = {
        "total_schools": len(schools),
        "active_schools": active_schools_total,
        "active_cycle_schools": active_cycle_schools_total,
        "dormant_schools": dormant_schools_total,
        "prospect_schools": prospect_schools_total,
        "new_prospects_count": new_prospects_count,
        "possible_branch_count": possible_branch_count,
        "outside_city_count": outside_city_count,
        "remaining_schools": dormant_schools_total + prospect_schools_total,
        "touch_pct": _pct(active_schools_total, len(schools)),
        "cycle_touch_pct": _pct(active_cycle_schools_total, len(schools)),
        "repeat_schools": repeat_schools_total,
        "repeat_rate": _pct(repeat_schools_total, active_schools_total),
        "multi_cycle_schools": multi_cycle_schools_total,
        "total_bookings": school_bookings_total,
        "total_items": school_items_total,
        "total_revenue": round(school_revenue_total, 0),
        "walkin_bookings": walkin_bookings,
        "walkin_revenue": round(walkin_revenue, 0),
        "unmatched_bookings": unmatched_school_bookings,
        "unmatched_revenue": round(unmatched_school_revenue, 0),
        "school_rev_share": _pct(school_revenue_total, total_all_revenue),
        "school_booking_share": _pct(school_bookings_total, total_all_bookings),
        "avg_revenue_per_school": round(school_revenue_total / max(active_schools_total, 1), 0) if active_schools_total else 0,
        "avg_bookings_per_school": round(school_bookings_total / max(active_schools_total, 1), 2) if active_schools_total else 0.0,
        "aov": round(school_revenue_total / max(school_bookings_total, 1), 0) if school_bookings_total else 0,
        "avg_items_per_booking": round(school_items_total / max(school_bookings_total, 1), 2) if school_bookings_total else 0.0,
        "localities_count": len(mapped_locs),
        "cycles_count": len(cycle_docs),
        "top5_school_rev_share": top5_school_rev_share,
        "top10_school_rev_share": top10_school_rev_share,
        "top10_school_count": top10_school_count,
        "top_rev_school": top_rev_school,
        "top_vol_school": top_vol_school,
        "top_avg_school": top_avg_school,
        "top_repeat_school": top_repeat_school,
        "top_rev_loc": top_rev_loc,
        "top_target_loc": top_target_loc,
        "top_dormant_school": top_dormant_school,
        "top_category": categories[0] if categories else None,
        "active_cycle_name": active_cycle_name,
        "multi_area_untagged_count": loc_integrity_counts.get("multi_area_ambiguous", 0),
        "integrity": integrity,
    }

    return {
        "summary": summary,
        "integrity": integrity,
        "schools": school_rows,
        "target_schools": target_schools,
        "multi_branch_schools": multi_branch_schools,
        "localities": locality_rows,
        "target_areas": locality_rows,
        "cycles": cycle_stats,
        "monthly": monthly_list,
        "dow": dow_list,
        "categories": categories[:15],
        "top_dresses": top_dresses,
        "school_types": school_types,
        "segments": segment_list,
        "spend_buckets": spend_buckets,
        "recency": recency,
        "top_spenders": top_spenders,
        "top_repeaters": top_repeaters,
    }


def compute_fancy_school_insights(db, schools, customers=None, customer_insights=None):
    """Aggregate all Fancy cycles against Fancy_Schools (read-only)."""
    cycles_meta = list(db["fancy_cycles"].find({}, {"name": 1, "collection_name": 1, "status": 1}))
    proj = {
        "mobile": 1, "mobiles": 1, "price": 1, "total_price": 1,
        "costume": 1, "products": 1, "school": 1, "start_date": 1, "timestamp": 1,
    }
    cycle_docs = []
    active_name = ""
    seen_cols = set()
    for cy in cycles_meta:
        cname = cy.get("collection_name")
        if not cname or cname in seen_cols:
            continue
        seen_cols.add(cname)
        if cy.get("status") == "active":
            active_name = cy.get("name") or cname
        try:
            docs = list(db[cname].find({}, proj))
        except Exception:
            docs = []
        cycle_docs.append({
            "name": cy.get("name") or cname,
            "collection_name": cname,
            "status": cy.get("status") or "closed",
            "docs": docs,
        })
    return _build_school_insights(
        schools,
        cycle_docs,
        customers=customers,
        customer_insights=customer_insights,
        active_cycle_name=active_name,
    )


def build_school_insights_with_localities(db, customer_insights=None):
    """
    Standalone read-only helper for Dashboard routes: loads Fancy_Schools and
    Fancy_Customers (with resolved localities), cross-joins customer_insights,
    and returns the full school & area targeting intelligence bundle.
    """
    from website.general.utils import resolve_customer_locality
    from website.fancy.froutes import KNOWN_LOCALITIES_FANCY as base_locs

    active_localities = list(base_locs)
    try:
        for cloc in db["Custom_Localities"].find({}, {"name": 1}):
            cname = cloc.get("name")
            if cname and cname not in active_localities:
                active_localities.insert(0, cname)
    except Exception:
        pass

    schools = list(db["Fancy_Schools"].find())
    customers = list(db["Fancy_Customers"].find({}, {"mobile": 1, "mobiles": 1, "address": 1, "addresses": 1, "locality": 1}))
    for c in customers:
        c["mapped_locality"] = resolve_customer_locality(c, active_localities) or ""

    if customer_insights is None:
        try:
            from website.general.customer_insights import compute_fancy_customer_insights
            customer_insights = compute_fancy_customer_insights(db, customers)
        except Exception:
            customer_insights = None

    return compute_fancy_school_insights(
        db,
        schools,
        customers=customers,
        customer_insights=customer_insights,
    )
