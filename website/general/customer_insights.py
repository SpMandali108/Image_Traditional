"""
Comprehensive Customer & Locality Intelligence Engine (Read-Only).

Computes spend, avg spend, bookings, AOV, repeat rate, items rented,
cycle-over-cycle trends, monthly/day-of-week demand, category/costume mix,
school/group/referral analytics, value-tier segmentation, Pareto concentration,
and top customer leaderboards — grouped strictly by each customer's resolved
`mapped_locality` (never modifying map pins, `geo`, or `map_localities`).

Display date standard: dd-mm-yyyy.
"""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
import re

_NON_DIGIT = re.compile(r"\D+")
_EMPTY_MARKERS = {"", "-", "none", "null", "n/a", "na", "nil", "no", "unknown"}

MONTH_NAMES = [
    "", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
]
DOW_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _norm_mobile(val):
    digits = _NON_DIGIT.sub("", str(val or ""))
    if len(digits) >= 10:
        return digits[-10:]
    return digits


def _to_float(val):
    if val is None or isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).replace(",", "").replace("₹", "").strip()
    if not s:
        return 0.0
    try:
        return float(s)
    except Exception:
        m = re.search(r"-?\d+(?:\.\d+)?", s)
        return float(m.group(0)) if m else 0.0


def _clean_label(val, fallback="Unspecified"):
    s = re.sub(r"\s+", " ", str(val or "")).strip()
    if s.lower() in _EMPTY_MARKERS:
        return fallback
    return s


def _parse_date(val):
    if isinstance(val, datetime):
        return val
    s = str(val or "").strip()
    if not s:
        return None
    for fmt in (
        "%Y-%m-%d",
        "%d-%m-%Y",
        "%d-%m-%y",
        "%d/%m/%Y",
        "%d/%m/%y",
        "%Y/%m/%d",
    ):
        try:
            return datetime.strptime(s[:10], fmt)
        except Exception:
            pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


def _extract_customer_mobiles(cust):
    mobs = []
    seen = set()
    primary = _norm_mobile(cust.get("mobile"))
    if primary:
        mobs.append(primary)
        seen.add(primary)
    for item in (cust.get("mobiles") or []):
        num = item.get("number") if isinstance(item, dict) else item
        nm = _norm_mobile(num)
        if nm and nm not in seen:
            mobs.append(nm)
            seen.add(nm)
    return mobs


def _extract_booking_mobiles(doc):
    mobs = []
    seen = set()
    primary = _norm_mobile(doc.get("mobile"))
    if primary:
        mobs.append(primary)
        seen.add(primary)
    for item in (doc.get("mobiles") or []):
        num = item.get("number") if isinstance(item, dict) else item
        nm = _norm_mobile(num)
        if nm and nm not in seen:
            mobs.append(nm)
            seen.add(nm)
    return mobs


def _fmt_dmy(dt):
    return dt.strftime("%d-%m-%Y") if dt else "—"


def _pct(num, den):
    if not den:
        return 0.0
    return round((float(num) / float(den)) * 100.0, 1)


def _pareto_top_share(values, top_fraction=0.10):
    vals = sorted((v for v in values if v > 0), reverse=True)
    if not vals:
        return 0.0, 0
    total = sum(vals)
    if total <= 0:
        return 0.0, 0
    k = max(1, int(round(len(vals) * top_fraction)))
    return round((sum(vals[:k]) / total) * 100.0, 1), k


def _bucket_spend(val, buckets):
    for label, lo, hi in buckets:
        if val >= lo and (hi is None or val < hi):
            return label
    return buckets[-1][0]


def _extract_fancy_items(doc):
    prods = doc.get("products")
    if isinstance(prods, list) and prods:
        items = []
        qty_sum = 0
        for p in prods:
            if not isinstance(p, dict):
                continue
            q = int(_to_float(p.get("quantity") or 1) or 1)
            q = max(1, q)
            qty_sum += q
            cat = _clean_label(p.get("category") or doc.get("costume"), "Other")
            dress = _clean_label(p.get("dress"), "")
            line_amt = _to_float(p.get("line_total"))
            if line_amt <= 0:
                line_amt = _to_float(p.get("unit_price")) * q
            items.append((cat, dress, q, line_amt))
        if items:
            return items, qty_sum
    cat = _clean_label(doc.get("costume"), "Other")
    amt = _to_float(doc.get("total_price")) or _to_float(doc.get("price"))
    return [(cat, "", 1, amt)], 1


def _extract_navaratri_items(doc):
    bmap = doc.get("bookings")
    total_qty = 0
    date_counts = Counter()
    if isinstance(bmap, dict):
        for date_key, codes in bmap.items():
            if not isinstance(codes, list):
                continue
            n = len(codes)
            if n <= 0:
                continue
            total_qty += n
            dk = str(date_key or "").strip()
            # Clean corrupted date keys like "13-07-25][]["
            m = re.match(r"(\d{2}-\d{2}-\d{2,4})", dk)
            if m:
                dt = _parse_date(m.group(1))
                date_counts[_fmt_dmy(dt) if dt else m.group(1)] += n
    return total_qty, date_counts


def _build_insights(
    customers,
    cycle_docs,
    system="fancy",
    active_cycle_name="",
):
    """
    Core shared builder for both Fancy and Navaratri customer intelligence.
    Mutates each in-memory customer dict ONLY with `cust["stats"]` (never `geo` or `mapped_locality`).
    """
    is_fancy = (system == "fancy")
    now = datetime.utcnow()
    d90 = now - timedelta(days=90)
    d180 = now - timedelta(days=180)
    d365 = now - timedelta(days=365)

    # Map every normalized mobile -> customer index
    mobile_to_cidx = {}
    c_records = []
    for idx, c in enumerate(customers):
        loc = _clean_label(c.get("mapped_locality") or c.get("locality"), "Unmapped / Other")
        is_exact_pin = isinstance(c.get("geo"), dict) and c["geo"].get("precision") == "exact"
        school = _clean_label(c.get("school"), "") if is_fancy else ""
        group = _clean_label(c.get("group"), "") if not is_fancy else ""
        ref = _clean_label(c.get("reference"), "")
        mobs = _extract_customer_mobiles(c)
        for m in mobs:
            mobile_to_cidx.setdefault(m, idx)
        c_records.append({
            "idx": idx,
            "id": str(c.get("_id") or ""),
            "name": _clean_label(c.get("name") or c.get("Name"), "Unnamed"),
            "mobile": str(c.get("mobile") or (mobs[0] if mobs else "")),
            "locality": loc,
            "is_exact_pin": is_exact_pin,
            "school": school,
            "group": group,
            "reference": ref,
            "bookings": 0,
            "items": 0,
            "spend": 0.0,
            "max_order": 0.0,
            "cycles": set(),
            "in_active_cycle": False,
            "first_dt": None,
            "last_dt": None,
            "categories": Counter(),
        })

    # Accumulators
    total_bookings = 0
    total_revenue = 0.0
    total_items = 0
    unlinked_bookings = 0
    unlinked_revenue = 0.0

    cycle_stats = []
    monthly_stats = {m: {"month": MONTH_NAMES[m], "bookings": 0, "revenue": 0.0, "items": 0} for m in range(1, 13)}
    dow_stats = {d: {"day": DOW_NAMES[d], "bookings": 0, "revenue": 0.0} for d in range(7)}

    cat_map = defaultdict(lambda: {"count": 0, "qty": 0, "revenue": 0.0, "customers": set()})
    dress_counter = Counter()
    school_map = defaultdict(lambda: {"customers": set(), "bookings": 0, "revenue": 0.0, "items": 0, "localities": Counter()})
    group_map = defaultdict(lambda: {"customers": set(), "bookings": 0, "revenue": 0.0, "items": 0, "localities": Counter()})
    ref_map = defaultdict(lambda: {"customers": set(), "bookings": 0, "revenue": 0.0})
    deposit_map = Counter()
    nav_date_demand = Counter()

    loc_agg = defaultdict(lambda: {
        "customers": 0,
        "exact_pins": 0,
        "active_customers": 0,
        "active_cycle_customers": 0,
        "repeat_customers": 0,
        "bookings": 0,
        "items": 0,
        "revenue": 0.0,
        "max_order": 0.0,
        "categories": Counter(),
        "schools": Counter(),
        "groups": Counter(),
        "references": Counter(),
    })

    # Register all customers into locality buckets first
    for rec in c_records:
        la = loc_agg[rec["locality"]]
        la["customers"] += 1
        if rec["is_exact_pin"]:
            la["exact_pins"] += 1
        if is_fancy and rec["school"]:
            school_map[rec["school"]]["customers"].add(rec["idx"])
            school_map[rec["school"]]["localities"][rec["locality"]] += 1

    seen_customer_ever = set()

    for cyc in cycle_docs:
        cname = cyc["name"]
        col_name = cyc["collection_name"]
        is_active = cyc["status"] == "active"
        docs = cyc["docs"]

        cy_bookings = 0
        cy_revenue = 0.0
        cy_items = 0
        cy_custs = set()
        cy_new = 0
        cy_returning = 0

        for doc in docs:
            if is_fancy:
                amt = _to_float(doc.get("total_price"))
                if amt <= 0:
                    amt = _to_float(doc.get("price"))
                dt = _parse_date(doc.get("start_date")) or _parse_date(doc.get("timestamp"))
                items_list, qty = _extract_fancy_items(doc)
                doc_school = _clean_label(doc.get("school"), "")
                doc_ref = _clean_label(doc.get("reference"), "")
                doc_group = ""
            else:
                amt = _to_float(doc.get("total_price"))
                if amt <= 0:
                    amt = _to_float(doc.get("given_price"))
                dt = _parse_date(doc.get("timestamp")) or _parse_date(doc.get("updated_at"))
                qty, dcounts = _extract_navaratri_items(doc)
                for dk, dc in dcounts.items():
                    nav_date_demand[dk] += dc
                if not dt and dcounts:
                    first_dk = next(iter(dcounts.keys()))
                    dt = _parse_date(first_dk)
                items_list = []
                doc_school = ""
                doc_group = _clean_label(doc.get("group"), "")
                doc_ref = _clean_label(doc.get("reference"), "")
                dep_raw = doc.get("deposit")
                if dep_raw is None or str(dep_raw).strip() in ("", "-", "None"):
                    deposit_map["Not Recorded"] += 1
                elif _to_float(dep_raw) > 0:
                    deposit_map["Cash Deposit"] += 1
                elif "aadhar" in str(dep_raw).lower() or "aadhaar" in str(dep_raw).lower():
                    deposit_map["Aadhaar Card"] += 1
                elif str(dep_raw).strip() in ("0", "0.0"):
                    deposit_map["No Deposit (₹0)"] += 1
                else:
                    deposit_map[str(dep_raw).strip()[:24]] += 1

            total_bookings += 1
            total_revenue += amt
            total_items += qty
            cy_bookings += 1
            cy_revenue += amt
            cy_items += qty

            if dt:
                ms = monthly_stats[dt.month]
                ms["bookings"] += 1
                ms["revenue"] += amt
                ms["items"] += qty
                ds = dow_stats[dt.weekday()]
                ds["bookings"] += 1
                ds["revenue"] += amt

            bmobs = _extract_booking_mobiles(doc)
            cidx = None
            for m in bmobs:
                if m in mobile_to_cidx:
                    cidx = mobile_to_cidx[m]
                    break

            if cidx is not None:
                rec = c_records[cidx]
                rec["bookings"] += 1
                rec["items"] += qty
                rec["spend"] += amt
                if amt > rec["max_order"]:
                    rec["max_order"] = amt
                rec["cycles"].add(cname)
                if is_active:
                    rec["in_active_cycle"] = True
                if dt:
                    if rec["first_dt"] is None or dt < rec["first_dt"]:
                        rec["first_dt"] = dt
                    if rec["last_dt"] is None or dt > rec["last_dt"]:
                        rec["last_dt"] = dt

                if cidx not in cy_custs:
                    cy_custs.add(cidx)
                    if cidx in seen_customer_ever:
                        cy_returning += 1
                    else:
                        cy_new += 1
                        seen_customer_ever.add(cidx)

                la = loc_agg[rec["locality"]]
                la["bookings"] += 1
                la["items"] += qty
                la["revenue"] += amt
                if amt > la["max_order"]:
                    la["max_order"] = amt

                eff_school = doc_school or rec["school"]
                eff_group = doc_group or rec["group"]
                eff_ref = doc_ref or rec["reference"]

                if is_fancy and eff_school:
                    la["schools"][eff_school] += 1
                    sm = school_map[eff_school]
                    sm["customers"].add(cidx)
                    sm["bookings"] += 1
                    sm["revenue"] += amt
                    sm["items"] += qty
                    sm["localities"][rec["locality"]] += 1

                if (not is_fancy) and eff_group:
                    la["groups"][eff_group] += 1
                    gm = group_map[eff_group]
                    gm["customers"].add(cidx)
                    gm["bookings"] += 1
                    gm["revenue"] += amt
                    gm["items"] += qty
                    gm["localities"][rec["locality"]] += 1

                if eff_ref:
                    la["references"][eff_ref] += 1
                    rm = ref_map[eff_ref]
                    rm["customers"].add(cidx)
                    rm["bookings"] += 1
                    rm["revenue"] += amt

                for cat, dress, q, line_amt in items_list:
                    rec["categories"][cat] += q
                    la["categories"][cat] += q
                    cm = cat_map[cat]
                    cm["count"] += 1
                    cm["qty"] += q
                    cm["revenue"] += (line_amt if line_amt > 0 else (amt / max(len(items_list), 1)))
                    cm["customers"].add(cidx)
                    if dress:
                        dress_counter[dress] += q
            else:
                unlinked_bookings += 1
                unlinked_revenue += amt
                if is_fancy and doc_school:
                    sm = school_map[doc_school]
                    sm["bookings"] += 1
                    sm["revenue"] += amt
                    sm["items"] += qty
                for cat, dress, q, line_amt in items_list:
                    cm = cat_map[cat]
                    cm["count"] += 1
                    cm["qty"] += q
                    cm["revenue"] += (line_amt if line_amt > 0 else (amt / max(len(items_list), 1)))
                    if dress:
                        dress_counter[dress] += q

        cycle_stats.append({
            "name": cname,
            "collection": col_name,
            "status": "active" if is_active else "closed",
            "bookings": cy_bookings,
            "revenue": round(cy_revenue, 0),
            "items": cy_items,
            "customers": len(cy_custs),
            "new_customers": cy_new,
            "returning_customers": cy_returning,
            "aov": round(cy_revenue / max(cy_bookings, 1), 0) if cy_bookings else 0,
            "avg_per_customer": round(cy_revenue / max(len(cy_custs), 1), 0) if cy_custs else 0,
        })

    # Attach per-customer stats & build segments / recency / spend buckets
    spend_buckets_def = (
        [("< ₹500", 0, 500), ("₹500 – ₹1k", 500, 1000), ("₹1k – ₹2.5k", 1000, 2500), ("₹2.5k – ₹5k", 2500, 5000), ("₹5k+", 5000, None)]
        if is_fancy
        else [("< ₹1k", 0, 1000), ("₹1k – ₹2.5k", 1000, 2500), ("₹2.5k – ₹5k", 2500, 5000), ("₹5k – ₹10k", 5000, 10000), ("₹10k+", 10000, None)]
    )
    bucket_counts = {b[0]: {"label": b[0], "customers": 0, "revenue": 0.0} for b in spend_buckets_def}

    vip_threshold = 2500 if is_fancy else 5000
    segments = {
        "vip": {"key": "vip", "label": "VIP Champions", "desc": f"Spend ≥ ₹{vip_threshold:,} or 4+ bookings", "customers": 0, "revenue": 0.0, "color": "#d4af37"},
        "loyal": {"key": "loyal", "label": "Loyal Repeaters", "desc": "2–3 bookings", "customers": 0, "revenue": 0.0, "color": "#10b981"},
        "regular": {"key": "regular", "label": "One-Time Buyers", "desc": "1 booking", "customers": 0, "revenue": 0.0, "color": "#38bdf8"},
        "lead": {"key": "lead", "label": "Profiles w/o Booking", "desc": "0 linked bookings", "customers": 0, "revenue": 0.0, "color": "#64748b"},
    }
    recency = {"d90": 0, "d180": 0, "d365": 0, "older": 0, "never": 0}

    active_customers_total = 0
    active_cycle_customers_total = 0
    repeat_customers_total = 0
    multi_cycle_customers_total = 0
    customer_spends = []

    for rec in c_records:
        idx = rec["idx"]
        b = rec["bookings"]
        sp = rec["spend"]
        aov = round(sp / b, 0) if b > 0 else 0
        top_cat = rec["categories"].most_common(1)[0][0] if rec["categories"] else ""
        la = loc_agg[rec["locality"]]

        if b > 0:
            active_customers_total += 1
            la["active_customers"] += 1
            customer_spends.append(sp)
            if b >= 2:
                repeat_customers_total += 1
                la["repeat_customers"] += 1
            if len(rec["cycles"]) >= 2:
                multi_cycle_customers_total += 1
            if rec["in_active_cycle"]:
                active_cycle_customers_total += 1
                la["active_cycle_customers"] += 1

            blbl = _bucket_spend(sp, spend_buckets_def)
            bucket_counts[blbl]["customers"] += 1
            bucket_counts[blbl]["revenue"] += sp

            if sp >= vip_threshold or b >= 4:
                seg_k = "vip"
            elif b >= 2:
                seg_k = "loyal"
            else:
                seg_k = "regular"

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
            seg_k = "lead"
            recency["never"] += 1

        segments[seg_k]["customers"] += 1
        segments[seg_k]["revenue"] += sp

        customers[idx]["stats"] = {
            "bookings": b,
            "items": rec["items"],
            "spend": round(sp, 0),
            "avg_spend": aov,
            "max_order": round(rec["max_order"], 0),
            "cycles": len(rec["cycles"]),
            "last_date": _fmt_dmy(rec["last_dt"]),
            "first_date": _fmt_dmy(rec["first_dt"]),
            "tier": seg_k,
            "top_category": top_cat,
        }

    # Build Locality Intelligence Rows
    locality_rows = []
    for loc, la in loc_agg.items():
        cust_n = la["customers"]
        act_n = la["active_customers"]
        rev = la["revenue"]
        bk = la["bookings"]
        avg_per_cust = round(rev / cust_n, 0) if cust_n else 0
        avg_per_buyer = round(rev / act_n, 0) if act_n else 0
        aov = round(rev / bk, 0) if bk else 0
        bk_per_cust = round(bk / cust_n, 2) if cust_n else 0.0
        repeat_pct = _pct(la["repeat_customers"], act_n) if act_n else 0.0
        rev_share = _pct(rev, total_revenue)
        cust_share = _pct(cust_n, len(customers))
        pin_pct = _pct(la["exact_pins"], cust_n)
        top_cat = la["categories"].most_common(1)[0][0] if la["categories"] else "—"
        top_school = la["schools"].most_common(1)[0][0] if la["schools"] else "—"
        top_group = la["groups"].most_common(1)[0][0] if la["groups"] else "—"
        top_ref = la["references"].most_common(1)[0][0] if la["references"] else "—"

        if rev >= (total_revenue * 0.08) and total_revenue > 0:
            tier = "Elite"
        elif rev >= (total_revenue * 0.03) and total_revenue > 0:
            tier = "Strong"
        elif bk >= 5:
            tier = "Growing"
        else:
            tier = "Emerging"

        locality_rows.append({
            "locality": loc,
            "customers": cust_n,
            "customer_share": cust_share,
            "active_customers": act_n,
            "active_cycle_customers": la["active_cycle_customers"],
            "repeat_customers": la["repeat_customers"],
            "repeat_rate": repeat_pct,
            "bookings": bk,
            "bookings_per_customer": bk_per_cust,
            "items": la["items"],
            "revenue": round(rev, 0),
            "revenue_share": rev_share,
            "avg_spend": avg_per_buyer,
            "avg_per_profile": avg_per_cust,
            "aov": aov,
            "max_order": round(la["max_order"], 0),
            "exact_pins": la["exact_pins"],
            "pin_pct": pin_pct,
            "top_category": top_cat,
            "top_school": top_school,
            "top_group": top_group,
            "top_reference": top_ref,
            "tier": tier,
            "is_unmapped": loc == "Unmapped / Other",
        })

    locality_rows.sort(key=lambda x: (x["revenue"], x["bookings"], x["customers"]), reverse=True)

    # Mapped-only winners for headline insight cards
    mapped_locs = [r for r in locality_rows if not r["is_unmapped"]]
    top_rev_loc = max(mapped_locs, key=lambda x: x["revenue"], default=None)
    top_vol_loc = max(mapped_locs, key=lambda x: x["customers"], default=None)
    qualified_avg = [r for r in mapped_locs if r["active_customers"] >= 3]
    top_avg_loc = max(qualified_avg, key=lambda x: x["avg_spend"], default=(mapped_locs[0] if mapped_locs else None))
    top_repeat_loc = max(qualified_avg, key=lambda x: x["repeat_rate"], default=None)

    top5_rev_share = round(sum(r["revenue_share"] for r in mapped_locs[:5]), 1)
    top10_rev_share, top10_count = _pareto_top_share(customer_spends, 0.10)

    # Category / School / Group / Referral leaderboards
    categories = []
    for cat, cm in cat_map.items():
        categories.append({
            "name": cat,
            "bookings": cm["count"],
            "qty": cm["qty"],
            "revenue": round(cm["revenue"], 0),
            "revenue_share": _pct(cm["revenue"], total_revenue),
            "customers": len(cm["customers"]),
            "avg_price": round(cm["revenue"] / max(cm["qty"], 1), 0),
        })
    categories.sort(key=lambda x: (x["revenue"], x["qty"]), reverse=True)

    top_dresses = [{"name": n, "qty": q} for n, q in dress_counter.most_common(12)]

    schools = []
    for sch, sm in school_map.items():
        schools.append({
            "name": sch,
            "customers": len(sm["customers"]),
            "bookings": sm["bookings"],
            "items": sm["items"],
            "revenue": round(sm["revenue"], 0),
            "revenue_share": _pct(sm["revenue"], total_revenue),
            "avg_spend": round(sm["revenue"] / max(len(sm["customers"]), 1), 0) if sm["customers"] else 0,
            "top_locality": sm["localities"].most_common(1)[0][0] if sm["localities"] else "—",
        })
    schools.sort(key=lambda x: (x["revenue"], x["bookings"], x["customers"]), reverse=True)

    groups = []
    for grp, gm in group_map.items():
        groups.append({
            "name": grp,
            "customers": len(gm["customers"]),
            "bookings": gm["bookings"],
            "items": gm["items"],
            "revenue": round(gm["revenue"], 0),
            "revenue_share": _pct(gm["revenue"], total_revenue),
            "avg_spend": round(gm["revenue"] / max(len(gm["customers"]), 1), 0) if gm["customers"] else 0,
            "top_locality": gm["localities"].most_common(1)[0][0] if gm["localities"] else "—",
        })
    groups.sort(key=lambda x: (x["revenue"], x["bookings"], x["customers"]), reverse=True)

    references = []
    for rf, rm in ref_map.items():
        references.append({
            "name": rf,
            "customers": len(rm["customers"]),
            "bookings": rm["bookings"],
            "revenue": round(rm["revenue"], 0),
            "revenue_share": _pct(rm["revenue"], total_revenue),
        })
    references.sort(key=lambda x: (x["revenue"], x["bookings"]), reverse=True)

    # Top Customer Leaderboards
    def _serialize_top(rec):
        b = rec["bookings"]
        sp = rec["spend"]
        return {
            "id": rec["id"],
            "name": rec["name"],
            "mobile": rec["mobile"],
            "locality": rec["locality"],
            "bookings": b,
            "items": rec["items"],
            "spend": round(sp, 0),
            "avg_spend": round(sp / max(b, 1), 0),
            "cycles": len(rec["cycles"]),
            "last_date": _fmt_dmy(rec["last_dt"]),
            "top_category": rec["categories"].most_common(1)[0][0] if rec["categories"] else "—",
            "school": rec["school"] or "—",
        }

    top_spenders = [_serialize_top(r) for r in sorted(c_records, key=lambda x: (x["spend"], x["bookings"]), reverse=True)[:15] if r["spend"] > 0]
    top_repeaters = [_serialize_top(r) for r in sorted(c_records, key=lambda x: (x["bookings"], x["spend"]), reverse=True)[:15] if r["bookings"] > 0]

    # Spend buckets & segments formatted
    spend_buckets = []
    max_b_cust = max((v["customers"] for v in bucket_counts.values()), default=1) or 1
    for b in spend_buckets_def:
        item = bucket_counts[b[0]]
        spend_buckets.append({
            "label": item["label"],
            "customers": item["customers"],
            "pct_customers": _pct(item["customers"], active_customers_total),
            "revenue": round(item["revenue"], 0),
            "pct_revenue": _pct(item["revenue"], total_revenue),
            "bar_pct": _pct(item["customers"], max_b_cust),
        })

    segment_list = []
    for k in ("vip", "loyal", "regular", "lead"):
        sg = segments[k]
        segment_list.append({
            "key": sg["key"],
            "label": sg["label"],
            "desc": sg["desc"],
            "color": sg["color"],
            "customers": sg["customers"],
            "pct_customers": _pct(sg["customers"], len(customers)),
            "revenue": round(sg["revenue"], 0),
            "pct_revenue": _pct(sg["revenue"], total_revenue),
        })

    monthly_list = [
        {
            "month": v["month"],
            "bookings": v["bookings"],
            "revenue": round(v["revenue"], 0),
            "items": v["items"],
        }
        for v in monthly_stats.values()
    ]
    dow_list = [
        {"day": v["day"], "bookings": v["bookings"], "revenue": round(v["revenue"], 0)}
        for v in dow_stats.values()
    ]
    deposits_list = [
        {"name": n, "count": cnt, "pct": _pct(cnt, total_bookings)}
        for n, cnt in deposit_map.most_common(8)
    ]
    nav_dates_list = [
        {"date": dk, "qty": q}
        for dk, q in sorted(
            nav_date_demand.items(),
            key=lambda x: x[1],
            reverse=True,
        )[:12]
    ]

    summary = {
        "system": system,
        "total_customers": len(customers),
        "active_customers": active_customers_total,
        "active_cycle_customers": active_cycle_customers_total,
        "dormant_customers": max(0, active_customers_total - active_cycle_customers_total),
        "lead_customers": max(0, len(customers) - active_customers_total),
        "repeat_customers": repeat_customers_total,
        "repeat_rate": _pct(repeat_customers_total, active_customers_total),
        "multi_cycle_customers": multi_cycle_customers_total,
        "total_bookings": total_bookings,
        "total_items": total_items,
        "total_revenue": round(total_revenue, 0),
        "avg_spend_per_buyer": round(total_revenue / max(active_customers_total, 1), 0) if active_customers_total else 0,
        "avg_spend_per_profile": round(total_revenue / max(len(customers), 1), 0) if customers else 0,
        "aov": round(total_revenue / max(total_bookings, 1), 0) if total_bookings else 0,
        "avg_bookings_per_buyer": round(total_bookings / max(active_customers_total, 1), 2) if active_customers_total else 0.0,
        "avg_items_per_booking": round(total_items / max(total_bookings, 1), 2) if total_bookings else 0.0,
        "localities_count": len(mapped_locs),
        "cycles_count": len(cycle_docs),
        "unlinked_bookings": unlinked_bookings,
        "unlinked_revenue": round(unlinked_revenue, 0),
        "top5_locality_rev_share": top5_rev_share,
        "top10_cust_rev_share": top10_rev_share,
        "top10_cust_count": top10_count,
        "top_rev_loc": top_rev_loc,
        "top_vol_loc": top_vol_loc,
        "top_avg_loc": top_avg_loc,
        "top_repeat_loc": top_repeat_loc,
        "top_category": categories[0] if categories else None,
        "top_school": schools[0] if schools else None,
        "top_group": groups[0] if groups else None,
        "active_cycle_name": active_cycle_name,
    }

    return {
        "summary": summary,
        "localities": locality_rows,
        "cycles": cycle_stats,
        "monthly": monthly_list,
        "dow": dow_list,
        "categories": categories[:15],
        "top_dresses": top_dresses,
        "schools": schools[:15],
        "groups": groups[:15],
        "references": references[:12],
        "segments": segment_list,
        "spend_buckets": spend_buckets,
        "recency": recency,
        "top_spenders": top_spenders,
        "top_repeaters": top_repeaters,
        "deposits": deposits_list,
        "nav_peak_dates": nav_dates_list,
    }


def compute_fancy_customer_insights(db, customers):
    """Aggregate all Fancy cycles against Fancy_Customers (read-only)."""
    cycles_meta = list(db["fancy_cycles"].find({}, {"name": 1, "collection_name": 1, "status": 1}))
    proj = {
        "mobile": 1, "mobiles": 1, "price": 1, "total_price": 1,
        "costume": 1, "products": 1, "school": 1, "reference": 1,
        "start_date": 1, "timestamp": 1,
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
    return _build_insights(customers, cycle_docs, system="fancy", active_cycle_name=active_name)


def compute_navaratri_customer_insights(db, customers):
    """Aggregate all Navaratri cycles against Navaratri_Customers (read-only)."""
    cycles_meta = list(db["navaratri_cycles"].find({}, {"name": 1, "collection_name": 1, "status": 1}))
    proj = {
        "mobile": 1, "total_price": 1, "given_price": 1,
        "bookings": 1, "deposit": 1, "group": 1, "reference": 1,
        "timestamp": 1, "updated_at": 1,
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
    return _build_insights(customers, cycle_docs, system="navaratri", active_cycle_name=active_name)


def build_insights_with_localities(db, system="fancy"):
    """
    Standalone read-only helper for Dashboard routes: loads customers, merges
    Custom_Localities identically to the Customers pages, resolves each
    customer's locality, and returns the full insights bundle.
    """
    from website.general.utils import resolve_customer_locality

    is_fancy = (str(system).lower() == "fancy")
    if is_fancy:
        from website.fancy.froutes import KNOWN_LOCALITIES_FANCY as base_locs
        col = db["Fancy_Customers"]
    else:
        from website.navaratri.nroutes import KNOWN_LOCALITIES as base_locs
        col = db["Navaratri_Customers"]

    active_localities = list(base_locs)
    try:
        for cloc in db["Custom_Localities"].find({}, {"name": 1}):
            cname = cloc.get("name")
            if cname and cname not in active_localities:
                active_localities.insert(0, cname)
    except Exception:
        pass

    customers = list(col.find())
    for c in customers:
        c["mapped_locality"] = resolve_customer_locality(c, active_localities) or ""

    if is_fancy:
        return compute_fancy_customer_insights(db, customers)
    return compute_navaratri_customer_insights(db, customers)

