"""
nanalytics.py - Deterministic aggregation, multidimensional analytics, and drill-down engine
for Navaratri Costumes Dashboard.
Computes cycle KPIs, top performers, multidimensional analyses (by Person, Group, Reference,
Costume, and Timeline), statistical indices, and interactive on-demand drill-down payloads.
"""

from collections import Counter, defaultdict
from datetime import datetime, date
import re
import statistics
from bson import ObjectId


def safe_int(val, default=0):
    """Safely cast value to integer."""
    if val is None or val == '':
        return default
    try:
        return int(float(str(val).replace(',', '').strip()))
    except (ValueError, TypeError, AttributeError):
        return default


def safe_float(val, default=0.0):
    """Safely cast value to float."""
    if val is None or val == '':
        return default
    try:
        return float(str(val).replace(',', '').strip())
    except (ValueError, TypeError, AttributeError):
        return default


def clean_booking_date(raw_date):
    """Strips annotations like '[1]' or extra whitespace from date strings."""
    if not raw_date:
        return ""
    clean = str(raw_date).split('[')[0].strip()
    return clean


def safe_parse_date(d):
    """Parses date string or datetime object to date object."""
    if not d:
        return None
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    if isinstance(d, str):
        clean = clean_booking_date(d)
        for fmt in ["%d-%m-%y", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d/%m/%y"]:
            try:
                return datetime.strptime(clean, fmt).date()
            except ValueError:
                continue
    return None


def natural_sort_key(s):
    """Natural alphanumeric sort key, e.g. C1 < C2 < C10."""
    if not s:
        return ('', 0, '')
    s = str(s).strip()
    m = re.match(r'^([A-Za-z]+)(\d+)$', s)
    if m:
        return (m.group(1).upper(), int(m.group(2)), s)
    return (s.upper(), 0, s)


# ─────────────────────────────────────────────────────────────
# 1. CORE DASHBOARD METRICS CALCULATION
# ─────────────────────────────────────────────────────────────

def compute_navaratri_dashboard_metrics(traditional_data, selected_cycle=None):
    """
    Computes complete cycle KPIs, dimensions analyses, and dataset collections
    for the modern Navaratri Analytics Dashboard.
    """
    if not traditional_data:
        traditional_data = []

    total_customers_trad = len(traditional_data)
    total_collection_trad = sum(safe_int(b.get('total_price')) for b in traditional_data)
    total_given_trad = sum(safe_int(b.get('given_price')) for b in traditional_data)
    total_rem_trad = total_collection_trad - total_given_trad
    collection_rate_pct = round((total_given_trad / total_collection_trad * 100), 1) if total_collection_trad > 0 else 0.0
    avg_trad = round(total_collection_trad / total_customers_trad, 2) if total_customers_trad > 0 else 0.0

    # 1. Costume Rentals Aggregation
    product_counts = Counter()
    choli_counts = Counter()
    kediya_counts = Counter()
    group_outfit_counts = Counter()
    other_counts = Counter()
    total_items_rented = 0

    # Date aggregations
    bookings_by_date_dict = Counter()
    date_customers_dict = defaultdict(list)
    date_revenue_dict = Counter()

    # Days of week aggregation
    days_order = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    dow_counts = Counter()
    dow_revenue = Counter()

    # Person / Customer ledger collection
    persons_list = []
    fully_paid_count = 0
    partially_paid_count = 0
    unpaid_count = 0

    # Group & Reference aggregation
    group_data = defaultdict(lambda: {
        "revenue": 0,
        "given": 0,
        "remaining": 0,
        "costumes_count": 0,
        "cholis_count": 0,
        "kediyas_count": 0,
        "costumes_list": [],
        "members": []
    })

    reference_data = defaultdict(lambda: {
        "revenue": 0,
        "given": 0,
        "remaining": 0,
        "costumes_count": 0,
        "costumes_list": [],
        "referrals": []
    })

    for customer in traditional_data:
        cid = str(customer.get('_id', ''))
        name = (customer.get('Name') or customer.get('name') or 'Unknown').strip().title()
        mobile = re.sub(r'\D', '', str(customer.get('mobile', ''))).strip()
        address = (customer.get('address') or '').strip()
        deposit = customer.get('deposit', '')

        raw_group = (customer.get('group') or '').strip()
        group_name = raw_group if (raw_group and raw_group != '-') else 'Individual / No Group'

        raw_ref = (customer.get('reference') or '').strip()
        ref_name = raw_ref if (raw_ref and raw_ref != '-') else 'Direct Walk-in / Self'

        tot = safe_int(customer.get('total_price'))
        giv = safe_int(customer.get('given_price'))
        rem = tot - giv

        if tot > 0:
            if giv >= tot:
                status_label = "Fully Paid"
                fully_paid_count += 1
            elif giv > 0:
                status_label = "Partially Paid"
                partially_paid_count += 1
            else:
                status_label = "Unpaid"
                unpaid_count += 1
        else:
            status_label = "Zero Billed"

        # Tally bookings
        bookings = customer.get("bookings", {})
        cust_costumes = []
        cust_dates = set()

        if isinstance(bookings, dict):
            for raw_date, products in bookings.items():
                clean_d = clean_booking_date(raw_date)
                if not isinstance(products, list) or not products:
                    continue

                d_obj = safe_parse_date(clean_d)
                if d_obj:
                    dow_name = days_order[d_obj.weekday()]
                    dow_counts[dow_name] += len(products)

                bookings_by_date_dict[clean_d] += len(products)
                date_customers_dict[clean_d].append({
                    "id": cid,
                    "name": name,
                    "mobile": mobile,
                    "costumes": products
                })

                if clean_d:
                    cust_dates.add(clean_d)

                for p in products:
                    if isinstance(p, str) and p.strip():
                        code = p.strip().upper()
                        cust_costumes.append(code)
                        product_counts[code] += 1
                        total_items_rented += 1

                        if code.startswith('C'):
                            choli_counts[code] += 1
                            group_data[group_name]["cholis_count"] += 1
                        elif code.startswith('K'):
                            kediya_counts[code] += 1
                            group_data[group_name]["kediyas_count"] += 1
                        elif code.startswith('G'):
                            group_outfit_counts[code] += 1
                        else:
                            other_counts[code] += 1

        # Customer record
        cust_unique_dresses = len(set(cust_costumes))
        cust_avg_per_dress = round(len(cust_costumes) / cust_unique_dresses, 2) if cust_unique_dresses > 0 else 0.0

        cust_rec = {
            "id": cid,
            "name": name,
            "mobile": mobile,
            "address": address,
            "group": group_name,
            "reference": ref_name,
            "deposit": deposit,
            "total_price": tot,
            "given_price": giv,
            "remaining": rem,
            "item_count": len(cust_costumes),
            "unique_dresses": cust_unique_dresses,
            "avg_booking_per_dress": cust_avg_per_dress,
            "costumes": sorted(cust_costumes, key=natural_sort_key),
            "dates_count": len(cust_dates),
            "dates": sorted(list(cust_dates)),
            "status": status_label
        }
        persons_list.append(cust_rec)

        # Aggregate Group
        group_data[group_name]["revenue"] += tot
        group_data[group_name]["given"] += giv
        group_data[group_name]["remaining"] += rem
        group_data[group_name]["costumes_count"] += len(cust_costumes)
        group_data[group_name]["costumes_list"].extend(cust_costumes)
        group_data[group_name]["members"].append(cust_rec)

        # Aggregate Reference
        reference_data[ref_name]["revenue"] += tot
        reference_data[ref_name]["given"] += giv
        reference_data[ref_name]["remaining"] += rem
        reference_data[ref_name]["costumes_count"] += len(cust_costumes)
        reference_data[ref_name]["costumes_list"].extend(cust_costumes)
        reference_data[ref_name]["referrals"].append(cust_rec)

    # Sort persons
    persons_list.sort(key=lambda x: x["total_price"], reverse=True)
    top_debtors = [c for c in persons_list if c["remaining"] > 0]
    top_debtors.sort(key=lambda x: x["remaining"], reverse=True)

    # Overall Fleet-wide Dress Metrics
    unique_dresses_count = len(product_counts)
    avg_booking_per_dress = round(total_items_rented / unique_dresses_count, 2) if unique_dresses_count > 0 else 0.0
    unique_cholis_count = len(choli_counts)
    avg_booking_per_choli = round(sum(choli_counts.values()) / unique_cholis_count, 2) if unique_cholis_count > 0 else 0.0
    unique_kediyas_count = len(kediya_counts)
    avg_booking_per_kediya = round(sum(kediya_counts.values()) / unique_kediyas_count, 2) if unique_kediyas_count > 0 else 0.0

    # 2. Build Structured Group Dimension List
    groups_list = []
    for gname, ginfo in group_data.items():
        m_count = len(ginfo["members"])
        rev = ginfo["revenue"]
        avg_spend = round(rev / m_count, 2) if m_count > 0 else 0.0
        coll_rate = round((ginfo["given"] / rev * 100), 1) if rev > 0 else 0.0
        g_costumes = ginfo.get("costumes_list", [])
        g_unique_dresses = len(set(g_costumes))
        g_avg_per_dress = round(len(g_costumes) / g_unique_dresses, 2) if g_unique_dresses > 0 else 0.0
        groups_list.append({
            "name": gname,
            "revenue": rev,
            "given": ginfo["given"],
            "remaining": ginfo["remaining"],
            "collection_rate": coll_rate,
            "member_count": m_count,
            "costumes_count": ginfo["costumes_count"],
            "unique_dresses": g_unique_dresses,
            "avg_booking_per_dress": g_avg_per_dress,
            "cholis_count": ginfo["cholis_count"],
            "kediyas_count": ginfo["kediyas_count"],
            "avg_spend": avg_spend,
            "is_individual": (gname == 'Individual / No Group')
        })
    groups_list.sort(key=lambda x: x["revenue"], reverse=True)

    # 3. Build Structured Reference Dimension List
    references_list = []
    for rname, rinfo in reference_data.items():
        ref_count = len(rinfo["referrals"])
        rev = rinfo["revenue"]
        avg_spend = round(rev / ref_count, 2) if ref_count > 0 else 0.0
        coll_rate = round((rinfo["given"] / rev * 100), 1) if rev > 0 else 0.0
        r_costumes = rinfo.get("costumes_list", [])
        r_unique_dresses = len(set(r_costumes))
        r_avg_per_dress = round(len(r_costumes) / r_unique_dresses, 2) if r_unique_dresses > 0 else 0.0
        references_list.append({
            "name": rname,
            "revenue": rev,
            "given": rinfo["given"],
            "remaining": rinfo["remaining"],
            "collection_rate": coll_rate,
            "referral_count": ref_count,
            "costumes_count": rinfo["costumes_count"],
            "unique_dresses": r_unique_dresses,
            "avg_booking_per_dress": r_avg_per_dress,
            "avg_spend": avg_spend,
            "is_direct": (rname == 'Direct Walk-in / Self')
        })
    references_list.sort(key=lambda x: x["revenue"], reverse=True)

    # 4. Top Best Performers
    best_customer_spend = persons_list[0] if persons_list else None
    sorted_by_items = sorted(persons_list, key=lambda x: x["item_count"], reverse=True)
    best_customer_items = sorted_by_items[0] if sorted_by_items else None

    # Filter out placeholder names for top awards
    filtered_groups = [g for g in groups_list if not g["is_individual"]]
    best_group = filtered_groups[0] if filtered_groups else (groups_list[0] if groups_list else None)

    filtered_refs = [r for r in references_list if not r["is_direct"]]
    best_reference = filtered_refs[0] if filtered_refs else (references_list[0] if references_list else None)

    best_c_pair = choli_counts.most_common(1)
    best_c = best_c_pair[0][0] if best_c_pair else "None"
    best_c_count = best_c_pair[0][1] if best_c_pair else 0

    best_k_pair = kediya_counts.most_common(1)
    best_k = best_k_pair[0][0] if best_k_pair else "None"
    best_k_count = best_k_pair[0][1] if best_k_pair else 0

    top_cholis = [{
        "code": code,
        "count": count,
        "vs_fleet_avg": round(count / avg_booking_per_dress, 2) if avg_booking_per_dress > 0 else 1.0,
        "vs_choli_avg": round(count / avg_booking_per_choli, 2) if avg_booking_per_choli > 0 else 1.0
    } for code, count in choli_counts.most_common(16)]

    top_kediyas = [{
        "code": code,
        "count": count,
        "vs_fleet_avg": round(count / avg_booking_per_dress, 2) if avg_booking_per_dress > 0 else 1.0,
        "vs_kediya_avg": round(count / avg_booking_per_kediya, 2) if avg_booking_per_kediya > 0 else 1.0
    } for code, count in kediya_counts.most_common(16)]

    top_products = [{"code": code, "count": count, "vs_fleet_avg": round(count / avg_booking_per_dress, 2) if avg_booking_per_dress > 0 else 1.0} for code, count in product_counts.most_common(20)]

    # 5. Timeline & Daily Dispersion
    sorted_dates = []
    for d_str, count in bookings_by_date_dict.items():
        dt = safe_parse_date(d_str)
        sorted_dates.append({
            "date": d_str,
            "dt": dt or datetime.min.date(),
            "count": count,
            "customers_count": len(date_customers_dict[d_str])
        })
    sorted_dates.sort(key=lambda x: x["dt"])

    timeline_data = [{
        "date": x["date"],
        "count": x["count"],
        "customers_count": x["customers_count"]
    } for x in sorted_dates]

    # Day of week statistics
    dow_list = []
    for d_name in days_order:
        dow_list.append({
            "day": d_name,
            "count": dow_counts.get(d_name, 0)
        })

    # Econometric & Statistical Takeaways
    total_rev_f = float(total_collection_trad)
    top_group_rev = best_group["revenue"] if best_group else 0
    top_group_share = round((top_group_rev / total_rev_f * 100), 1) if total_rev_f > 0 else 0.0

    top_ref_rev = best_reference["revenue"] if best_reference else 0
    top_ref_share = round((top_ref_rev / total_rev_f * 100), 1) if total_rev_f > 0 else 0.0

    statistical_takeaways = [
        f"High Collection Rate: ₹{total_given_trad:,.0f} collected out of ₹{total_collection_trad:,.0f} ({collection_rate_pct}% collection efficiency), with ₹{total_rem_trad:,.0f} outstanding across {len(top_debtors)} customer ledger(s).",
        f"Group Dominance: '{best_group['name'] if best_group else 'None'}' leads as the #1 group generating ₹{top_group_rev:,.0f} ({top_group_share}% of total festival revenue) with {best_group['costumes_count'] if best_group else 0} costume rentals.",
        f"Key Referral Anchor: '{best_reference['name'] if best_reference else 'None'}' accounts for ₹{top_ref_rev:,.0f} ({top_ref_share}% of festival revenue) across {best_reference['referral_count'] if best_reference else 0} referred bookings.",
        f"Wardrobe Fleet Distribution: {sum(choli_counts.values())} Choli rentals vs {sum(kediya_counts.values())} Kediya rentals across {len(product_counts)} distinct costume designs.",
        f"Fleet Wardrobe Velocity: Overall average of {avg_booking_per_dress} bookings per dress design across {unique_dresses_count} unique costumes (Cholis: {avg_booking_per_choli} avg/dress, Kediyas: {avg_booking_per_kediya} avg/dress)."
    ]

    return {
        "total_customers_trad": total_customers_trad,
        "total_collection_trad": total_collection_trad,
        "total_given_trad": total_given_trad,
        "total_rem_trad": total_rem_trad,
        "collection_rate_pct": collection_rate_pct,
        "avg_trad": avg_trad,
        "total_items_rented": total_items_rented,
        "unique_dresses_count": unique_dresses_count,
        "avg_booking_per_dress": avg_booking_per_dress,
        "unique_cholis_count": unique_cholis_count,
        "avg_booking_per_choli": avg_booking_per_choli,
        "unique_kediyas_count": unique_kediyas_count,
        "avg_booking_per_kediya": avg_booking_per_kediya,
        "choli_count": sum(choli_counts.values()),
        "kediya_count": sum(kediya_counts.values()),
        
        "best_c": best_c,
        "best_c_count": best_c_count,
        "best_k": best_k,
        "best_k_count": best_k_count,
        "highest_booking_person": best_customer_spend["name"] if best_customer_spend else "None",
        "highest_booking_value": best_customer_spend["total_price"] if best_customer_spend else 0,

        "best_performers": {
            "customer_by_spend": best_customer_spend,
            "customer_by_items": best_customer_items,
            "top_group": best_group,
            "top_reference": best_reference,
            "best_choli": {
                "code": best_c, 
                "rentals": best_c_count,
                "vs_fleet_avg": round(best_c_count / avg_booking_per_dress, 2) if avg_booking_per_dress > 0 else 1.0
            },
            "best_kediya": {
                "code": best_k, 
                "rentals": best_k_count,
                "vs_fleet_avg": round(best_k_count / avg_booking_per_dress, 2) if avg_booking_per_dress > 0 else 1.0
            }
        },

        # Detailed Dimensions
        "persons": persons_list,
        "groups": groups_list,
        "references": references_list,
        "top_cholis": top_cholis,
        "top_kediyas": top_kediyas,
        "top_products": top_products,
        "top_debtors": top_debtors,
        "timeline_bookings": timeline_data,
        "dow_dispersion": dow_list,
        
        "payment_status": {
            "fully_paid": fully_paid_count,
            "partially_paid": partially_paid_count,
            "unpaid": unpaid_count
        },

        "statistical_takeaways": statistical_takeaways,
        "selected_cycle": selected_cycle
    }


# ─────────────────────────────────────────────────────────────
# 2. DRILL-DOWN ENGINES (PERSON, GROUP, REFERENCE, PRODUCT, DATE)
# ─────────────────────────────────────────────────────────────

def get_person_drilldown(identifier, customers):
    """
    Returns comprehensive profile, bookings, payments, and costumes
    for an individual customer (matched by ID or mobile).
    """
    clean_id = str(identifier).strip()
    target = None

    for c in customers:
        if str(c.get('_id')) == clean_id:
            target = c
            break
        cust_mobile = re.sub(r'\D', '', str(c.get('mobile', ''))).strip()
        if cust_mobile and (cust_mobile == clean_id or cust_mobile.endswith(clean_id) or clean_id.endswith(cust_mobile)):
            target = c
            break
        if (c.get('Name') or c.get('name') or '').strip().lower() == clean_id.lower():
            target = c
            break

    if not target:
        return None

    name = (target.get('Name') or target.get('name') or 'Unknown').strip().title()
    mobile = target.get('mobile', '')
    address = target.get('address', '')
    group = target.get('group', '') or 'Individual / No Group'
    ref = target.get('reference', '') or 'Direct Walk-in / Self'
    deposit = target.get('deposit', '')
    total = safe_int(target.get('total_price'))
    given = safe_int(target.get('given_price'))
    rem = total - given

    bookings_data = []
    all_costumes = []
    bookings_dict = target.get('bookings', {})

    if isinstance(bookings_dict, dict):
        for raw_date, products in bookings_dict.items():
            if not isinstance(products, list):
                continue
            clean_d = clean_booking_date(raw_date)
            costumes_in_date = [p.strip().upper() for p in products if isinstance(p, str) and p.strip()]
            all_costumes.extend(costumes_in_date)
            bookings_data.append({
                "date": clean_d,
                "costumes": sorted(costumes_in_date, key=natural_sort_key),
                "count": len(costumes_in_date)
            })

    bookings_data.sort(key=lambda x: safe_parse_date(x["date"]) or datetime.min.date())

    unique_costumes_count = len(set(all_costumes))
    avg_per_dress = round(len(all_costumes) / unique_costumes_count, 2) if unique_costumes_count > 0 else 0.0

    return {
        "entity_type": "Person / Customer",
        "title": name,
        "subtitle": f"Mobile: {mobile} | {address or 'No address provided'}",
        "metrics": [
            {"label": "Total Rental Spend", "value": f"₹{total:,}", "badge": "Contract Total", "color": "purple"},
            {"label": "Advance Paid", "value": f"₹{given:,}", "badge": "Collected", "color": "emerald"},
            {"label": "Remaining Balance", "value": f"₹{rem:,}", "badge": "Outstanding" if rem > 0 else "Cleared", "color": "rose" if rem > 0 else "emerald"},
            {"label": "Costumes Rented", "value": f"{len(all_costumes)} items", "badge": f"{len(bookings_data)} dates", "color": "blue"},
            {"label": "Avg Bookings / Dress", "value": f"{avg_per_dress:.2f}x", "badge": f"{unique_costumes_count} unique designs", "color": "cyan"},
            {"label": "Affiliated Group", "value": group, "badge": "Group", "color": "amber"},
            {"label": "Reference", "value": ref, "badge": "Lead Source", "color": "purple"}
        ],
        "unique_dresses": unique_costumes_count,
        "avg_booking_per_dress": avg_per_dress,
        "costumes_list": sorted(list(set(all_costumes)), key=natural_sort_key),
        "bookings_table": bookings_data,
        "raw_customer": {
            "id": str(target.get('_id')),
            "name": name,
            "mobile": mobile,
            "deposit": deposit,
            "group": group,
            "reference": ref
        }
    }


def get_group_drilldown(group_name, customers):
    """
    Returns full analysis for a specific group: members, financial breakdown,
    cholis vs kediyas distribution, and member ledger.
    """
    clean_group = str(group_name).strip()
    matched_members = []

    for c in customers:
        g = (c.get('group') or '').strip()
        if not g and clean_group == 'Individual / No Group':
            matched_members.append(c)
        elif g.lower() == clean_group.lower():
            matched_members.append(c)

    if not matched_members:
        return None

    total_rev = 0
    total_given = 0
    all_costumes = []
    choli_count = 0
    kediya_count = 0
    members_list = []

    for m in matched_members:
        tot = safe_int(m.get('total_price'))
        giv = safe_int(m.get('given_price'))
        rem = tot - giv
        total_rev += tot
        total_given += giv

        m_costumes = []
        bookings = m.get('bookings', {})
        if isinstance(bookings, dict):
            for products in bookings.values():
                if isinstance(products, list):
                    for p in products:
                        if isinstance(p, str) and p.strip():
                            code = p.strip().upper()
                            m_costumes.append(code)
                            all_costumes.append(code)
                            if code.startswith('C'):
                                choli_count += 1
                            elif code.startswith('K'):
                                kediya_count += 1

        members_list.append({
            "id": str(m.get('_id')),
            "name": (m.get('Name') or m.get('name') or 'Unknown').strip().title(),
            "mobile": m.get('mobile', ''),
            "total_price": tot,
            "given_price": giv,
            "remaining": rem,
            "costumes_count": len(m_costumes),
            "costumes": sorted(m_costumes, key=natural_sort_key)
        })

    members_list.sort(key=lambda x: x["total_price"], reverse=True)
    total_rem = total_rev - total_given
    coll_pct = round((total_given / total_rev * 100), 1) if total_rev > 0 else 0.0
    avg_per_member = round(total_rev / len(members_list), 2) if members_list else 0.0

    unique_costumes_count = len(set(all_costumes))
    avg_per_dress = round(len(all_costumes) / unique_costumes_count, 2) if unique_costumes_count > 0 else 0.0

    return {
        "entity_type": "Group Analysis",
        "title": clean_group,
        "subtitle": f"{len(members_list)} active members in this group",
        "metrics": [
            {"label": "Total Group Revenue", "value": f"₹{total_rev:,}", "badge": "Group Total", "color": "purple"},
            {"label": "Total Paid", "value": f"₹{total_given:,}", "badge": f"{coll_pct}% Collected", "color": "emerald"},
            {"label": "Outstanding Debt", "value": f"₹{total_rem:,}", "badge": "Receivable", "color": "rose" if total_rem > 0 else "emerald"},
            {"label": "Members Count", "value": f"{len(members_list)} persons", "badge": "Registered", "color": "blue"},
            {"label": "Costumes Rented", "value": f"{len(all_costumes)} items", "badge": f"{choli_count}C / {kediya_count}K", "color": "amber"},
            {"label": "Avg Bookings / Dress", "value": f"{avg_per_dress:.2f}x", "badge": f"{unique_costumes_count} unique designs", "color": "cyan"},
            {"label": "Avg Spend / Member", "value": f"₹{avg_per_member:,.0f}", "badge": "Ticket Size", "color": "purple"}
        ],
        "unique_dresses": unique_costumes_count,
        "avg_booking_per_dress": avg_per_dress,
        "choli_vs_kediya": {
            "cholis": choli_count,
            "kediyas": kediya_count,
            "others": len(all_costumes) - choli_count - kediya_count
        },
        "members": members_list
    }


def get_reference_drilldown(ref_name, customers):
    """
    Returns full analysis for a reference source: referred persons, revenue generated,
    debt status, and referral conversion list.
    """
    clean_ref = str(ref_name).strip()
    matched_referrals = []

    for c in customers:
        r = (c.get('reference') or '').strip()
        if not r and clean_ref == 'Direct Walk-in / Self':
            matched_referrals.append(c)
        elif r.lower() == clean_ref.lower():
            matched_referrals.append(c)

    if not matched_referrals:
        return None

    total_rev = 0
    total_given = 0
    all_costumes = []
    referrals_list = []

    for m in matched_referrals:
        tot = safe_int(m.get('total_price'))
        giv = safe_int(m.get('given_price'))
        rem = tot - giv
        total_rev += tot
        total_given += giv

        m_costumes = []
        bookings = m.get('bookings', {})
        if isinstance(bookings, dict):
            for products in bookings.values():
                if isinstance(products, list):
                    for p in products:
                        if isinstance(p, str) and p.strip():
                            code = p.strip().upper()
                            m_costumes.append(code)
                            all_costumes.append(code)

        referrals_list.append({
            "id": str(m.get('_id')),
            "name": (m.get('Name') or m.get('name') or 'Unknown').strip().title(),
            "mobile": m.get('mobile', ''),
            "group": m.get('group', '-') or '-',
            "total_price": tot,
            "given_price": giv,
            "remaining": rem,
            "costumes_count": len(m_costumes),
            "costumes": sorted(m_costumes, key=natural_sort_key)
        })

    referrals_list.sort(key=lambda x: x["total_price"], reverse=True)
    total_rem = total_rev - total_given
    coll_pct = round((total_given / total_rev * 100), 1) if total_rev > 0 else 0.0
    avg_per_ref = round(total_rev / len(referrals_list), 2) if referrals_list else 0.0
    unique_costumes_count = len(set(all_costumes))
    avg_per_dress = round(len(all_costumes) / unique_costumes_count, 2) if unique_costumes_count > 0 else 0.0

    return {
        "entity_type": "Reference Analysis",
        "title": clean_ref,
        "subtitle": f"Referred {len(referrals_list)} customers this festival",
        "metrics": [
            {"label": "Referred Revenue", "value": f"₹{total_rev:,}", "badge": "Lead Yield", "color": "purple"},
            {"label": "Advance Collected", "value": f"₹{total_given:,}", "badge": f"{coll_pct}%", "color": "emerald"},
            {"label": "Outstanding Debt", "value": f"₹{total_rem:,}", "badge": "Owed", "color": "rose" if total_rem > 0 else "emerald"},
            {"label": "Referrals Count", "value": f"{len(referrals_list)} clients", "badge": "Leads", "color": "blue"},
            {"label": "Costumes Rented", "value": f"{len(all_costumes)} items", "badge": "Total Volume", "color": "amber"},
            {"label": "Avg Bookings / Dress", "value": f"{avg_per_dress:.2f}x", "badge": f"{unique_costumes_count} unique designs", "color": "cyan"},
            {"label": "Avg Spend / Client", "value": f"₹{avg_per_ref:,.0f}", "badge": "Average Yield", "color": "purple"}
        ],
        "unique_dresses": unique_costumes_count,
        "avg_booking_per_dress": avg_per_dress,
        "referrals": referrals_list,
        "clients": referrals_list
    }


def get_product_drilldown(product_code, customers):
    """
    Returns history, dates, renters, and cross-sell pairings for an individual costume code.
    """
    code_clean = str(product_code).strip().upper()
    renters_list = []
    dates_rented = Counter()
    paired_costumes = Counter()
    total_rentals = 0

    all_fleet_items = 0
    all_fleet_codes = set()

    for c in customers:
        cid = str(c.get('_id'))
        name = (c.get('Name') or c.get('name') or 'Unknown').strip().title()
        mobile = c.get('mobile', '')
        group = c.get('group', '-') or '-'

        bookings = c.get('bookings', {})
        if not isinstance(bookings, dict):
            continue

        for raw_date, products in bookings.items():
            if not isinstance(products, list):
                continue
            prods_upper = [p.strip().upper() for p in products if isinstance(p, str) and p.strip()]
            for pr in prods_upper:
                all_fleet_items += 1
                all_fleet_codes.add(pr)

            if code_clean in prods_upper:
                clean_d = clean_booking_date(raw_date)
                dates_rented[clean_d] += 1
                total_rentals += 1

                # Track pairs booked on same date
                for other in prods_upper:
                    if other != code_clean:
                        paired_costumes[other] += 1

                renters_list.append({
                    "id": cid,
                    "name": name,
                    "mobile": mobile,
                    "group": group,
                    "date": clean_d,
                    "paired_with": [p for p in prods_upper if p != code_clean]
                })

    if total_rentals == 0:
        return None

    fleet_avg = round(all_fleet_items / len(all_fleet_codes), 2) if all_fleet_codes else 1.0
    vs_ratio = round(total_rentals / fleet_avg, 2) if fleet_avg > 0 else 1.0

    costume_type = "Choli" if code_clean.startswith('C') else ("Kediya" if code_clean.startswith('K') else "Costume")
    top_pairs = [{"code": code, "count": cnt} for code, cnt in paired_costumes.most_common(6)]

    return {
        "entity_type": f"{costume_type} Analysis",
        "title": f"Costume Code: {code_clean}",
        "subtitle": f"{costume_type} Outfit | Rented {total_rentals} times",
        "metrics": [
            {"label": "Total Rentals", "value": f"{total_rentals} times", "badge": "Velocity", "color": "purple"},
            {"label": "Vs Fleet Avg / Dress", "value": f"{total_rentals} vs {fleet_avg:.2f}", "badge": f"{vs_ratio}x fleet velocity", "color": "amber"},
            {"label": "Unique Clients", "value": f"{len(renters_list)} persons", "badge": "Demand", "color": "emerald"},
            {"label": "Active Festival Nights", "value": f"{len(dates_rented)} nights", "badge": "Peak Days", "color": "blue"},
            {"label": "Costume Type", "value": costume_type, "badge": "Collection", "color": "cyan"}
        ],
        "top_pairs": top_pairs,
        "renters": renters_list
    }


def get_date_drilldown(date_str, customers):
    """
    Returns night-by-night breakdown: all costumes out, all clients booked for that specific date.
    """
    clean_d = clean_booking_date(date_str)
    costumes_out = []
    clients_on_date = []
    total_rev_on_date = 0

    for c in customers:
        bookings = c.get('bookings', {})
        if not isinstance(bookings, dict):
            continue

        for r_date, products in bookings.items():
            if clean_booking_date(r_date) == clean_d and isinstance(products, list) and products:
                costumes_for_client = [p.strip().upper() for p in products if isinstance(p, str) and p.strip()]
                costumes_out.extend(costumes_for_client)
                tot = safe_int(c.get('total_price'))
                total_rev_on_date += tot

                clients_on_date.append({
                    "id": str(c.get('_id')),
                    "name": (c.get('Name') or c.get('name') or 'Unknown').strip().title(),
                    "mobile": c.get('mobile', ''),
                    "group": c.get('group', '-') or '-',
                    "costumes": sorted(costumes_for_client, key=natural_sort_key),
                    "count": len(costumes_for_client),
                    "total_price": tot
                })

    if not clients_on_date:
        return None

    cholis = sum(1 for c in costumes_out if c.startswith('C'))
    kediyas = sum(1 for c in costumes_out if c.startswith('K'))

    return {
        "entity_type": "Festival Night Analytics",
        "title": f"Date: {clean_d}",
        "subtitle": f"{len(costumes_out)} costumes booked for Garba on this date",
        "metrics": [
            {"label": "Costumes in Use", "value": f"{len(costumes_out)} outfits", "badge": f"{cholis}C / {kediyas}K", "color": "purple"},
            {"label": "Clients Booked", "value": f"{len(clients_on_date)} persons", "badge": "Active Clients", "color": "emerald"},
            {"label": "Total Event Value", "value": f"₹{total_rev_on_date:,}", "badge": "Booked Value", "color": "blue"}
        ],
        "costumes_list": sorted(list(set(costumes_out)), key=natural_sort_key),
        "clients": clients_on_date
    }


def get_cycle_drilldown(customers, selected_cycle=None):
    """
    Returns cycle-wide overview drilldown.
    """
    metrics = compute_navaratri_dashboard_metrics(customers, selected_cycle=selected_cycle)
    return {
        "entity_type": "Navaratri Cycle Overview",
        "title": f"Cycle: {selected_cycle.get('name', 'Active Cycle') if selected_cycle else 'Navaratri'}",
        "subtitle": f"Status: {selected_cycle.get('status', 'Active').upper() if selected_cycle else 'ACTIVE'}",
        "metrics": [
            {"label": "Total Bookings", "value": f"{metrics['total_customers_trad']:,}", "badge": "Customers", "color": "purple"},
            {"label": "Gross Collection", "value": f"₹{metrics['total_collection_trad']:,}", "badge": "Gross", "color": "emerald"},
            {"label": "Advance Collected", "value": f"₹{metrics['total_given_trad']:,}", "badge": f"{metrics['collection_rate_pct']}%", "color": "blue"},
            {"label": "Outstanding Debt", "value": f"₹{metrics['total_rem_trad']:,}", "badge": "Due", "color": "rose"},
            {"label": "Costumes Rented", "value": f"{metrics['total_items_rented']} items", "badge": f"{metrics['choli_count']}C / {metrics['kediya_count']}K", "color": "amber"},
            {"label": "Avg Bookings / Dress", "value": f"{metrics['avg_booking_per_dress']:.2f}x", "badge": f"{metrics['unique_dresses_count']} unique dresses", "color": "cyan"},
            {"label": "Average Spend", "value": f"₹{metrics['avg_trad']:,.0f}", "badge": "Per Customer", "color": "purple"}
        ],
        "takeaways": metrics["statistical_takeaways"]
    }
