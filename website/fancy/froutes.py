import json
import io
import re
from typing import Counter
from flask import Blueprint, render_template, request, redirect, url_for, session, jsonify, flash, current_app, send_file
from datetime import datetime, timedelta
from bson.objectid import ObjectId
from fpdf import FPDF
import os

from .fservices import *
from .fmodels import *
from ..general.db import *
from ..general.utils import sanitize_latin1
from ..general.customer_manager import normalize_mobile, build_flexible_mobile_query
from .fbooking_service import (
    normalize_and_validate_mobiles,
    normalize_and_validate_addresses,
    extract_customer_mobiles,
    extract_customer_addresses,
    build_fancy_customer_mobile_query,
    upsert_fancy_customer_from_booking,
    get_cycle_categories,
    get_cycle_catalog_for_category,
    get_all_cycle_products_map,
    get_last_entry_dates,
    get_cached_schools,
    invalidate_schools_cache,
    record_school_in_cache,
    record_category_in_cache,
    record_product_in_catalog_cache,
    upsert_product_to_master,
    normalize_category_key,
    validate_and_resolve_booking_products,
    compute_booking_financials,
    build_legacy_summary_fields,
    hydrate_bookings_with_customers,
    get_category_icon_filename,
    parse_booking_date_safe,
)

from website.fancy.fcycle import fancy_cycles

from website.fancy.fcycle import (
    get_active_cycle,
    get_selected_cycle_id,
    get_all_cycles,
    get_cycle_by_id,
    get_selected_cycle,
    is_selected_cycle_locked,
    set_selected_cycle,
    create_cycle,
    end_cycle,
    reactivate_cycle,
    get_active_collection,
    get_selected_collection
)
from .fnormalizer import normalize_cycle_bookings, clean_school_name
from .fanalytics import (
    compute_dashboard_metrics,
    get_category_drilldown,
    get_product_drilldown,
    get_school_drilldown,
    get_customer_drilldown,
    get_month_drilldown,
    get_day_drilldown,
    get_date_drilldown,
    get_cycle_drilldown,
    safe_parse_date
)
from .fai import (
    generate_dashboard_ai_insights,
    explain_anomaly_spikes,
    generate_festival_forecast_insights,
    generate_drilldown_ai_insights
)

fancy = Blueprint('fancy', __name__)

# ------------------ MAIN ------------------


@fancy.route('/fancy', methods=['GET', 'POST'])
def fbook():
    if not session.get('logged_in'):
        if request.method == 'POST':
            return jsonify({"error": "Unauthorized"}), 401
        return redirect(url_for('auth.login'))

    selected_cycle = get_selected_cycle()

    if request.method == 'POST':
        data = request.get_json(silent=True)

        if is_selected_cycle_locked():
            return jsonify({"error": "Cycle is locked"}), 403

        if not selected_cycle:
            return jsonify({"error": "No active Fancy booking cycle found"}), 400

        if not data or not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON payload"}), 400

        # Normalize top-level keys
        data = {str(k).lower(): v for k, v in data.items()}
        collection = get_selected_collection()

        # Check explicit cycle_id if sent by frontend
        submitted_cycle_id = data.get("cycle_id")
        if submitted_cycle_id and str(submitted_cycle_id).strip() != str(selected_cycle["_id"]):
            return jsonify({"error": "Submitted cycle does not match the currently selected active cycle."}), 400

        name = str(data.get('name') or '').strip()
        if not name:
            return jsonify({"error": "Customer name is required."}), 400
        name = name.title()

        school = str(data.get('school') or '').strip().title()
        reference = str(data.get('reference') or '').strip()
        additional_info = str(data.get('additional_info') or '').strip()
        start_date = str(data.get('start_date') or '').strip()
        end_date = str(data.get('end_date') or '').strip()

        req_start = parse_booking_date_safe(start_date)
        req_end = parse_booking_date_safe(end_date)
        if not req_start or not req_end:
            return jsonify({"error": "Valid start date and end date are required."}), 400
        if req_start > req_end:
            return jsonify({"error": "End date must be on or after start date."}), 400

        is_multi_product = isinstance(data.get('products'), list)

        if is_multi_product:
            raw_pricing_mode = str(data.get('pricing_mode') or 'per_item').strip().lower()
            pricing_mode = 'overall' if raw_pricing_mode in ('overall', 'total') else 'per_item'
            overall_amount = data.get('overall_amount', data.get('total_price', data.get('price')))

            try:
                raw_mobiles = data.get('mobiles') if data.get('mobiles') is not None else data.get('mobile')
                mobiles = normalize_and_validate_mobiles(raw_mobiles)

                raw_addresses = data.get('addresses') if data.get('addresses') is not None else data.get('address')
                addresses = normalize_and_validate_addresses(raw_addresses)

                resolved_products, total_price = validate_and_resolve_booking_products(
                    db,
                    selected_cycle,
                    data.get('products'),
                    start_date,
                    end_date,
                    submitted_cycle_id=submitted_cycle_id,
                    pricing_mode=pricing_mode,
                    overall_amount=overall_amount,
                )
            except ValueError as ve:
                return jsonify({"error": str(ve)}), 400

            raw_paid = data.get('amount_paid', data.get('given_price', 0))
            try:
                amount_paid = round(float(raw_paid if raw_paid not in ("", None) else 0), 2)
            except (TypeError, ValueError):
                return jsonify({"error": "Invalid amount paid."}), 400

            if amount_paid < 0:
                return jsonify({"error": "Amount paid cannot be negative."}), 400
            if amount_paid > total_price:
                return jsonify({
                    "error": f"Amount paid (₹{amount_paid:.2f}) cannot exceed total amount (₹{total_price:.2f})."
                }), 400

            remaining_balance = round(max(0.0, total_price - amount_paid), 2)
            primary_mobile = next(m["number"] for m in mobiles if m["is_primary"])
            primary_address = next(a["text"] for a in addresses if a["is_primary"])
            costume_summary, details_summary = build_legacy_summary_fields(resolved_products)
            now = datetime.utcnow()

            payments = []
            if amount_paid > 0:
                payments.append({
                    "amount": amount_paid,
                    "date": now,
                    "note": "Initial booking payment",
                })

            booking_data = {
                'name': name,
                'mobile': primary_mobile,
                'mobiles': mobiles,
                'address': primary_address,
                'addresses': addresses,
                'school': school,
                'reference': reference,
                'additional_info': additional_info,
                'start_date': req_start.strftime('%Y-%m-%d'),
                'end_date': req_end.strftime('%Y-%m-%d'),
                'costume': costume_summary,
                'details': details_summary,
                'products': resolved_products,
                'pricing_mode': pricing_mode,
                'price': total_price,
                'total_price': total_price,
                'amount_paid': amount_paid,
                'given_price': amount_paid,
                'remaining_balance': remaining_balance,
                'payments': payments,
                'cycle_id': str(selected_cycle['_id']),
                'taken': False,
                'returned': False,
                'timestamp': now,
            }

            cust_id, _ = upsert_fancy_customer_from_booking(
                db,
                name=name,
                mobiles=mobiles,
                addresses=addresses,
                school=school,
                reference=reference,
                additional_info=additional_info,
            )
            booking_data['customer_id'] = str(cust_id)

            if school and school.lower() != 'none':
                try:
                    from website.general.school_manager import upsert_fancy_school_from_booking
                    upsert_fancy_school_from_booking(db, school)
                except Exception:
                    pass
                if school not in get_cached_schools(db):
                    db.School_Master.update_one(
                        {"name": school},
                        {"$setOnInsert": {"name": school}},
                        upsert=True
                    )
                    record_school_in_cache(db, school)

            existing_cats_low = {c.lower() for c in get_cycle_categories(db, selected_cycle)}
            for p in resolved_products:
                cat = p.get("category")
                dress_name = p.get("dress")
                if cat and cat.lower() not in existing_cats_low:
                    db.Costume_Category_Master.update_one(
                        {"name": cat},
                        {"$setOnInsert": {"name": cat}},
                        upsert=True
                    )
                    record_category_in_cache(db, selected_cycle, cat)
                    existing_cats_low.add(cat.lower())
                if cat and dress_name:
                    upsert_product_to_master(db, cat, dress_name)
                    record_product_in_catalog_cache(db, selected_cycle, cat, dress_name)

            insert_res = collection.insert_one(booking_data)
            booking_id = str(insert_res.inserted_id)

            try:
                log_fancy_action(
                    name,
                    primary_mobile,
                    "create_booking",
                    f"Booked {len(resolved_products)} product(s) ({costume_summary}) | Total: ₹{total_price:.2f}, Paid: ₹{amount_paid:.2f}, Balance: ₹{remaining_balance:.2f}"
                )
            except Exception:
                pass

            return jsonify({
                'status': 'success',
                'booking_id': booking_id,
                'customer_id': str(cust_id),
                'cycle_id': str(selected_cycle['_id']),
                'total_price': total_price,
                'amount_paid': amount_paid,
                'remaining_balance': remaining_balance,
                'last_entry_start_date': booking_data['start_date'],
                'last_entry_end_date': booking_data['end_date'],
                'bill_url': url_for('fancy.fancy_bill_page', booking_id=booking_id, cycle_id=str(selected_cycle['_id'])),
                'pdf_url': url_for('fancy.fancy_bill_pdf', booking_id=booking_id, cycle_id=str(selected_cycle['_id'])),
            }), 200

        # Backward-compatible legacy single-product submission path
        mobile = normalize_mobile(data.get('mobile', ''))
        if not mobile or len(mobile) != 10 or not mobile.isdigit():
            return jsonify({"error": "Invalid mobile"}), 400

        costume = str(data.get('costume') or '').strip().title()
        if not costume:
            return jsonify({"error": "Costume category is required"}), 400

        try:
            price_val = round(float(data.get('price', 0) or 0), 2)
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid price"}), 400
        if price_val < 0:
            return jsonify({"error": "Price cannot be negative"}), 400

        address_str = str(data.get('address') or '').strip()
        booking_data = {
            'name': name,
            'mobile': mobile,
            'address': address_str.title() if address_str else '',
            'school': school,
            'start_date': req_start.strftime('%Y-%m-%d'),
            'end_date': req_end.strftime('%Y-%m-%d'),
            'price': price_val,
            'costume': costume,
            'details': str(data.get('details') or '').strip(),
            'cycle_id': str(selected_cycle['_id']),
            'timestamp': datetime.utcnow()
        }

        cust_id, _ = upsert_fancy_customer_from_booking(
            db,
            name=name,
            mobiles=[{"number": mobile, "is_primary": True}],
            addresses=[{"text": address_str or "-", "is_primary": True}],
            school=school,
        )
        booking_data['customer_id'] = str(cust_id)

        if school and school.lower() != 'none':
            try:
                from website.general.school_manager import upsert_fancy_school_from_booking
                upsert_fancy_school_from_booking(db, school)
            except Exception:
                pass
            db.School_Master.update_one(
                {"name": school},
                {"$setOnInsert": {"name": school}},
                upsert=True
            )

        if costume:
            db.Costume_Category_Master.update_one(
                {"name": costume},
                {"$setOnInsert": {"name": costume}},
                upsert=True
            )

        insert_res = collection.insert_one(booking_data)
        return jsonify({
            'status': 'success',
            'booking_id': str(insert_res.inserted_id),
            'total_price': price_val,
            'amount_paid': 0.0,
            'remaining_balance': price_val,
        }), 200

    # GET request
    schools = get_cached_schools(db)
    costumes = get_cycle_categories(db, selected_cycle)
    last_dates = get_last_entry_dates(db, selected_cycle)

    return render_template(
        "fancy/fancy.html",
        schools=schools,
        costumes=costumes,
        selected_cycle=selected_cycle,
        cycle_id=str(selected_cycle["_id"]) if selected_cycle else "",
        cycle_locked=is_selected_cycle_locked(),
        last_entry_start_date=last_dates["start_date"],
        last_entry_end_date=last_dates["end_date"],
    )


@fancy.route('/api/fancy/categories', methods=['GET'])
def api_fancy_categories():
    if not session.get('logged_in'):
        return jsonify({"error": "Unauthorized"}), 401

    selected_cycle = get_selected_cycle()
    if not selected_cycle:
        return jsonify({"error": "No Fancy cycle selected"}), 400

    req_cycle_id = request.args.get('cycle_id', '').strip()
    if req_cycle_id and req_cycle_id != str(selected_cycle["_id"]):
        return jsonify({"error": "Requested cycle does not match selected cycle"}), 400

    return jsonify({
        "cycle_id": str(selected_cycle["_id"]),
        "cycle_name": selected_cycle.get("name", ""),
        "categories": get_cycle_categories(db, selected_cycle),
    })


@fancy.route('/api/fancy/products', methods=['GET', 'POST'])
def api_fancy_products():
    if not session.get('logged_in'):
        return jsonify({"error": "Unauthorized"}), 401

    selected_cycle = get_selected_cycle()
    if not selected_cycle:
        return jsonify({"error": "No Fancy cycle selected"}), 400

    if request.method == 'POST':
        if is_selected_cycle_locked():
            return jsonify({"error": "Selected Fancy booking cycle is locked."}), 403

        data = request.get_json(silent=True) or {}
        req_cycle_id = str(data.get('cycle_id') or '').strip()
        if req_cycle_id and req_cycle_id != str(selected_cycle["_id"]):
            return jsonify({"error": "Requested cycle does not match selected active cycle"}), 400

        raw_cat = str(data.get('category') or '').strip()
        raw_dress = str(data.get('dress') or '').strip()
        if not raw_cat or not raw_dress:
            return jsonify({"error": "Both category and product name are required."}), 400

        valid_cats = get_cycle_categories(db, selected_cycle)
        valid_cat_map = {normalize_category_key(c): c for c in valid_cats}
        cat_key = normalize_category_key(raw_cat)
        if cat_key not in valid_cat_map:
            return jsonify({"error": f"Invalid category '{raw_cat}' for selected cycle."}), 400

        canonical_cat = valid_cat_map[cat_key]
        try:
            saved = upsert_product_to_master(db, canonical_cat, raw_dress)
            record_product_in_catalog_cache(db, selected_cycle, saved["category"], saved["dress"])
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400

        return jsonify({
            "status": "success",
            "cycle_id": str(selected_cycle["_id"]),
            "category": saved["category"],
            "dress": saved["dress"],
            "created": saved["created"],
        }), 200

    req_cycle_id = request.args.get('cycle_id', '').strip()
    if req_cycle_id and req_cycle_id != str(selected_cycle["_id"]):
        return jsonify({"error": "Requested cycle does not match selected active cycle"}), 400

    category = request.args.get('category', '').strip()
    if not category:
        return jsonify({"products": [], "cycle_id": str(selected_cycle["_id"])})

    start_date = request.args.get('start_date', '').strip() or None
    end_date = request.args.get('end_date', '').strip() or None

    products_list = get_cycle_catalog_for_category(
        db, selected_cycle, category, start_date=start_date, end_date=end_date
    )
    return jsonify({
        "cycle_id": str(selected_cycle["_id"]),
        "category": category,
        "products": products_list,
    })


@fancy.route('/api/fancy/products_map', methods=['GET'])
def api_fancy_products_map():
    if not session.get('logged_in'):
        return jsonify({"error": "Unauthorized"}), 401

    selected_cycle = get_selected_cycle()
    if not selected_cycle:
        return jsonify({"error": "No Fancy cycle selected"}), 400

    req_cycle_id = request.args.get('cycle_id', '').strip()
    if req_cycle_id and req_cycle_id != str(selected_cycle["_id"]):
        return jsonify({"error": "Requested cycle does not match selected active cycle"}), 400

    raw_map = get_all_cycle_products_map(db, selected_cycle)
    categories = get_cycle_categories(db, selected_cycle)
    products_by_category = {
        cat: raw_map.get(normalize_category_key(cat), [])
        for cat in categories
    }
    return jsonify({
        "cycle_id": str(selected_cycle["_id"]),
        "products_by_category": products_by_category,
    })

@fancy.route("/fancy_listing", methods=['GET', 'POST'])
def flisting():
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    selected_cycle = get_selected_cycle()
    cycle_id = str(selected_cycle["_id"]) if selected_cycle else ""
    cycle_locked = is_selected_cycle_locked()

    fbookings = []
    categories = []
    if selected_cycle and selected_cycle.get("collection_name"):
        collection = db[selected_cycle["collection_name"]]
        fbookings = list(collection.find().sort([("timestamp", -1), ("_id", -1)]))
        hydrate_bookings_with_customers(db, fbookings)
        categories = get_cycle_categories(db, selected_cycle)

    def _to_iso_date(val):
        d = parse_booking_date_safe(val)
        return d.strftime('%Y-%m-%d') if d else ''

    def _to_display_date(val):
        d = parse_booking_date_safe(val)
        return d.strftime('%d-%m-%Y') if d else str(val or '-')

    total_value = 0.0
    total_items_rented = 0
    upcoming_count = 0
    today_date = datetime.now().date()
    bookings_edit_map = {}

    for fb in fbookings:
        bid = str(fb["_id"])
        fin = compute_booking_financials(fb)
        fb["financials"] = fin
        total_value += fin["total_price"]

        sd_obj = parse_booking_date_safe(fb.get("start_date"))
        ed_obj = parse_booking_date_safe(fb.get("end_date"))
        sd_iso = sd_obj.strftime('%Y-%m-%d') if sd_obj else ''
        ed_iso = ed_obj.strftime('%Y-%m-%d') if ed_obj else ''
        fb["start_date_iso"] = sd_iso
        fb["end_date_iso"] = ed_iso
        fb["start_date_display"] = sd_obj.strftime('%d-%m-%Y') if sd_obj else str(fb.get("start_date") or '-')
        fb["end_date_display"] = ed_obj.strftime('%d-%m-%Y') if ed_obj else str(fb.get("end_date") or '-')

        fb["is_upcoming"] = bool(ed_obj and ed_obj >= today_date)
        if fb["is_upcoming"]:
            upcoming_count += 1

        raw_products = fb.get("products")
        has_products = isinstance(raw_products, list) and len(raw_products) > 0
        fb["has_products"] = has_products

        pricing_mode_raw = str(fb.get("pricing_mode") or "").strip().lower()
        if pricing_mode_raw in ("overall", "total"):
            pricing_mode = "overall"
        elif has_products and sum(float(p.get("line_total", 0) or 0) for p in raw_products if isinstance(p, dict)) == 0 and fin["total_price"] > 0:
            pricing_mode = "overall"
        else:
            pricing_mode = "per_item"
        fb["pricing_mode_resolved"] = pricing_mode

        clean_products = []
        if has_products:
            for p in raw_products:
                if isinstance(p, dict):
                    qty = int(p.get("quantity", 1) or 1)
                    total_items_rented += qty
                    clean_products.append({
                        "category": str(p.get("category") or "").strip(),
                        "dress": str(p.get("dress") or "").strip(),
                        "quantity": qty,
                        "unit_price": round(float(p.get("unit_price", 0) or 0), 2),
                        "line_total": round(float(p.get("line_total", 0) or 0), 2),
                        "details": str(p.get("details") or "").strip(),
                    })
        else:
            total_items_rented += 1

        search_tokens = [
            fb.get("name", ""),
            fb.get("mobile", ""),
            " ".join(m.get("number", "") for m in (fb.get("mobiles") or []) if isinstance(m, dict)),
            fb.get("address", ""),
            fb.get("school", ""),
            fb.get("costume", ""),
            fb.get("details", ""),
            fb.get("additional_info", ""),
            sd_iso,
            ed_iso,
            fb["start_date_display"],
            fb["end_date_display"],
            " ".join(f"{p['category']} {p['dress']} {p['details']}" for p in clean_products),
        ]
        fb["search_blob"] = " ".join(str(t) for t in search_tokens if t).lower()

        bookings_edit_map[bid] = {
            "id": bid,
            "cycle_id": str(fb.get("cycle_id") or cycle_id),
            "customer_id": str(fb.get("customer_id") or ""),
            "customer_name": str(fb.get("name") or ""),
            "customer_mobile": str(fb.get("mobile") or ""),
            "customer_mobiles": [
                {"number": str(m.get("number") or ""), "is_primary": bool(m.get("is_primary"))}
                for m in (fb.get("mobiles") or []) if isinstance(m, dict)
            ],
            "customer_school": str(fb.get("school") or ""),
            "customer_address": str(fb.get("address") or ""),
            "customer_synced": bool(fb.get("customer_synced")),
            "start_date": sd_iso,
            "end_date": ed_iso,
            "costume": str(fb.get("costume") or ""),
            "details": str(fb.get("details") or ""),
            "additional_info": str(fb.get("additional_info") or ""),
            "pricing_mode": pricing_mode,
            "price": round(fin["total_price"], 2),
            "has_products": has_products,
            "products": clean_products,
        }

    listing_stats = {
        "total_bookings": len(fbookings),
        "total_value": round(total_value, 2),
        "avg_order_value": round(total_value / len(fbookings), 2) if fbookings else 0.0,
        "total_items_rented": total_items_rented,
        "upcoming_count": upcoming_count,
    }

    return render_template(
        "fancy/fancy_listing.html",
        fbookings=fbookings,
        bookings_edit_map=bookings_edit_map,
        categories=categories,
        selected_cycle=selected_cycle,
        cycle_id=cycle_id,
        cycle_locked=cycle_locked,
        listing_stats=listing_stats,
    )


@fancy.route('/delete_booking/<id>', methods=['POST'])
def delete_booking(id):
    if not session.get('logged_in'):
        return jsonify(success=False, message="Session expired. Please log in again."), 401

    try:
        oid = ObjectId(id)
    except Exception:
        return jsonify(success=False, message="Invalid booking ID."), 400

    req_json = request.get_json(silent=True) or {}
    req_cycle_id = (
        request.args.get('cycle_id')
        or req_json.get('cycle_id')
        or ''
    ).strip() or None

    target_cycle = None
    if req_cycle_id:
        try:
            target_cycle = get_cycle_by_id(req_cycle_id)
        except Exception:
            return jsonify(success=False, message="Invalid cycle ID."), 400
        if not target_cycle:
            return jsonify(success=False, message="Selected cycle not found."), 404
    else:
        target_cycle = get_selected_cycle()

    if not target_cycle:
        return jsonify(success=False, message="No Fancy cycle selected."), 400

    if target_cycle.get("status") != "active" and not target_cycle.get("edit_override", False):
        return jsonify(success=False, message="Selected cycle is locked."), 403

    col_name = target_cycle.get("collection_name")
    if not col_name:
        return jsonify(success=False, message="Invalid cycle collection."), 400

    collection = db[col_name]
    existing = collection.find_one({'_id': oid})
    if not existing:
        return jsonify(success=False, message="Booking not found in this cycle."), 404

    collection.delete_one({'_id': oid})

    try:
        log_fancy_action(
            existing.get("name", ""),
            existing.get("mobile", ""),
            "delete_booking",
            f"Deleted booking ({existing.get('costume', '')} | ₹{existing.get('price', 0)})",
        )
    except Exception:
        pass

    return jsonify(success=True, message="Booking deleted successfully.")


def _find_fancy_booking_and_cycle(booking_id, cycle_id=None):
    """Finds a Fancy booking by ID within the given cycle_id, selected cycle, or all cycles."""
    try:
        oid = ObjectId(booking_id)
    except Exception:
        return None, None

    if cycle_id:
        cyc = get_cycle_by_id(cycle_id)
        if cyc and cyc.get("collection_name"):
            doc = db[cyc["collection_name"]].find_one({"_id": oid})
            if doc:
                return doc, cyc

    sel = get_selected_cycle()
    if sel and sel.get("collection_name"):
        doc = db[sel["collection_name"]].find_one({"_id": oid})
        if doc:
            return doc, sel

    for cyc in get_all_cycles():
        col_name = cyc.get("collection_name")
        if col_name:
            doc = db[col_name].find_one({"_id": oid})
            if doc:
                return doc, cyc

    return None, None


@fancy.route('/fancy_bill/<booking_id>', methods=['GET'])
def fancy_bill_page(booking_id):
    cycle_id = request.args.get('cycle_id', '').strip() or None
    booking, cycle = _find_fancy_booking_and_cycle(booking_id, cycle_id=cycle_id)
    if not booking:
        return "Booking not found", 404

    hydrate_bookings_with_customers(db, [booking])
    sd_b = parse_booking_date_safe(booking.get("start_date"))
    ed_b = parse_booking_date_safe(booking.get("end_date"))
    if sd_b:
        booking["start_date"] = sd_b.strftime("%d-%m-%Y")
    if ed_b:
        booking["end_date"] = ed_b.strftime("%d-%m-%Y")
    financials = compute_booking_financials(booking)
    mobiles = extract_customer_mobiles(booking)
    addresses = extract_customer_addresses(booking)
    products = booking.get("products") if isinstance(booking.get("products"), list) and booking.get("products") else [
        {
            "category": booking.get("costume") or "General",
            "dress": booking.get("details") or booking.get("costume") or "Costume",
            "quantity": 1,
            "unit_price": financials["total_price"],
            "line_total": financials["total_price"],
            "details": booking.get("details") or "",
        }
    ]
    primary_mobile = next((m["number"] for m in mobiles if m.get("is_primary")), str(booking.get("mobile") or ""))
    cid_str = str(cycle["_id"]) if cycle else ""
    is_overall_pricing = (
        str(booking.get("pricing_mode") or "").strip().lower() in ("overall", "total")
        or (
            len(products) > 0
            and sum(float(p.get("line_total", 0) or 0) for p in products if isinstance(p, dict)) == 0
            and financials["total_price"] > 0
        )
    )

    return render_template(
        "fancy/fancy_bill.html",
        booking=booking,
        booking_id=str(booking["_id"]),
        cycle=cycle,
        cycle_id=cid_str,
        cycle_locked=(not cycle or (cycle.get("status") != "active" and not cycle.get("edit_override", False))),
        mobiles=mobiles,
        primary_mobile=primary_mobile,
        addresses=addresses,
        products=products,
        financials=financials,
        is_overall_pricing=is_overall_pricing,
        payments=booking.get("payments") or [],
        is_admin=bool(session.get("logged_in")),
    )


@fancy.route('/fancy_bill_pdf/<booking_id>', methods=['GET'])
def fancy_bill_pdf(booking_id):
    cycle_id = request.args.get('cycle_id', '').strip() or None
    booking, cycle = _find_fancy_booking_and_cycle(booking_id, cycle_id=cycle_id)
    if not booking:
        return "Booking not found", 404

    hydrate_bookings_with_customers(db, [booking])
    sd_b = parse_booking_date_safe(booking.get("start_date"))
    ed_b = parse_booking_date_safe(booking.get("end_date"))
    if sd_b:
        booking["start_date"] = sd_b.strftime("%d-%m-%Y")
    if ed_b:
        booking["end_date"] = ed_b.strftime("%d-%m-%Y")
    financials = compute_booking_financials(booking)
    mobiles = extract_customer_mobiles(booking)
    addresses = extract_customer_addresses(booking)
    products = booking.get("products") if isinstance(booking.get("products"), list) and booking.get("products") else [
        {
            "category": booking.get("costume") or "General",
            "dress": booking.get("details") or booking.get("costume") or "Costume",
            "quantity": 1,
            "unit_price": financials["total_price"],
            "line_total": financials["total_price"],
            "details": booking.get("details") or "",
        }
    ]

    class FancyPDF(FPDF):
        def header(self):
            self.set_fill_color(10, 17, 32)
            self.rect(0, 0, 210, 40, 'F')
            logo_path = os.path.join(current_app.root_path, "static", "Home_Img", "favicon.png")
            if os.path.exists(logo_path):
                self.image(logo_path, 15, 9, 22)
            self.set_text_color(212, 175, 55)
            self.set_font('helvetica', 'B', 20)
            self.set_xy(42, 9)
            self.cell(0, 9, 'IMAGE TRADITIONAL', ln=1)
            self.set_text_color(241, 245, 249)
            self.set_font('helvetica', '', 8.5)
            self.set_xy(42, 19)
            self.multi_cell(95, 4.2, "Nr. Laxminarayan Bus-stand, Opp Prarabdh Soc.\nManinagar(E), Ahmedabad-08", align='L')
            self.set_text_color(212, 175, 55)
            self.set_font('helvetica', 'B', 9.5)
            self.set_xy(135, 10)
            self.cell(60, 5, "Prakash Mandali: 9428610384", align='R', ln=1)
            self.set_text_color(241, 245, 249)
            self.set_font('helvetica', '', 8.5)
            self.set_xy(135, 16)
            self.cell(60, 5, "Fancy Dress Rental Invoice", align='R', ln=1)
            self.set_xy(135, 22)
            self.cell(60, 5, f"Date: {datetime.now().strftime('%d-%m-%Y')}", align='R', ln=1)
            self.ln(18)

        def footer(self):
            self.set_y(-15)
            self.set_font('helvetica', 'I', 8)
            self.set_text_color(148, 163, 184)
            self.cell(0, 10, f'Page {self.page_no()}/{{nb}} | Image Traditional Fancy Rental Invoice', align='C')

    pdf = FancyPDF('P', 'mm', 'A4')
    pdf.alias_nb_pages()
    pdf.add_page()
    pdf.set_y(44)

    pdf.set_font('helvetica', 'B', 11)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 7, "CUSTOMER & BOOKING DETAILS", ln=1)
    pdf.set_draw_color(212, 175, 55)
    pdf.set_line_width(0.5)
    pdf.line(15, pdf.get_y(), 195, pdf.get_y())
    pdf.ln(3)

    def _kv_line(label, value):
        pdf.set_font('helvetica', 'B', 9)
        pdf.set_text_color(100, 116, 139)
        pdf.set_x(15)
        pdf.cell(34, 5.2, sanitize_latin1(f"{label}:"), border=0)
        pdf.set_font('helvetica', '', 9.5)
        pdf.set_text_color(15, 23, 42)
        pdf.multi_cell(146, 5.2, sanitize_latin1(str(value or "-")), border=0, align='L')

    mobiles_str = ", ".join(
        f"{m['number']} (Primary)" if m.get("is_primary") else m["number"]
        for m in mobiles
    ) or str(booking.get("mobile") or "-")
    addresses_str = " | ".join(
        f"{a['text']} (Primary)" if a.get("is_primary") else a["text"]
        for a in addresses
    ) or str(booking.get("address") or booking.get("Address") or "-")

    _kv_line("Customer Name", booking.get("name", "-"))
    _kv_line("Mobile(s)", mobiles_str)
    _kv_line("Address(es)", addresses_str)
    if booking.get("school"):
        _kv_line("School", booking.get("school"))
    if booking.get("reference"):
        _kv_line("Reference", booking.get("reference"))
    if booking.get("additional_info"):
        _kv_line("Notes", booking.get("additional_info"))
    _kv_line("Rental Period", f"{booking.get('start_date', '-')} to {booking.get('end_date', '-')}")
    if cycle:
        _kv_line("Booking Cycle", cycle.get("name", "-"))

    pdf.ln(4)
    pdf.set_font('helvetica', 'B', 11)
    pdf.set_text_color(15, 23, 42)
    pdf.set_x(15)
    pdf.cell(0, 7, "PRODUCTS SUMMARY", ln=1)
    pdf.line(15, pdf.get_y(), 195, pdf.get_y())
    pdf.ln(3)

    is_overall_pricing = (
        str(booking.get("pricing_mode") or "").strip().lower() in ("overall", "total")
        or (
            len(products) > 0
            and sum(float(p.get("line_total", 0) or 0) for p in products if isinstance(p, dict)) == 0
            and financials["total_price"] > 0
        )
    )

    # Table Header
    pdf.set_fill_color(15, 23, 42)
    pdf.set_text_color(212, 175, 55)
    pdf.set_font('helvetica', 'B', 8.5)
    pdf.set_x(15)
    pdf.cell(10, 7, "#", border=1, align='C', fill=True)
    if is_overall_pricing:
        pdf.cell(40, 7, "Category", border=1, align='L', fill=True)
        pdf.cell(64, 7, "Dress / Product", border=1, align='L', fill=True)
        pdf.cell(54, 7, "Details", border=1, align='L', fill=True)
        pdf.cell(12, 7, "Qty", border=1, align='C', fill=True, ln=1)
    else:
        pdf.cell(32, 7, "Category", border=1, align='L', fill=True)
        pdf.cell(50, 7, "Dress / Product", border=1, align='L', fill=True)
        pdf.cell(44, 7, "Details", border=1, align='L', fill=True)
        pdf.cell(12, 7, "Qty", border=1, align='C', fill=True)
        pdf.cell(20, 7, "Rate", border=1, align='R', fill=True)
        pdf.cell(22, 7, "Total", border=1, align='R', fill=True, ln=1)

    pdf.set_font('helvetica', '', 8.5)
    pdf.set_text_color(15, 23, 42)
    for idx, p in enumerate(products, 1):
        cat = sanitize_latin1(p.get("category", "-"))[:26 if is_overall_pricing else 22]
        dress_lbl = sanitize_latin1(p.get("dress", "-"))[:40 if is_overall_pricing else 34]
        det_txt = sanitize_latin1(p.get("details") or "-")[:36 if is_overall_pricing else 30]
        qty = int(p.get("quantity", 1) or 1)
        rate = float(p.get("unit_price", 0) or 0)
        ltot = float(p.get("line_total", rate * qty) or 0)

        pdf.set_x(15)
        pdf.cell(10, 6.5, str(idx), border=1, align='C')
        if is_overall_pricing:
            pdf.cell(40, 6.5, cat, border=1, align='L')
            pdf.cell(64, 6.5, dress_lbl, border=1, align='L')
            pdf.cell(54, 6.5, det_txt, border=1, align='L')
            pdf.cell(12, 6.5, str(qty), border=1, align='C', ln=1)
        else:
            pdf.cell(32, 6.5, cat, border=1, align='L')
            pdf.cell(50, 6.5, dress_lbl, border=1, align='L')
            pdf.cell(44, 6.5, det_txt, border=1, align='L')
            pdf.cell(12, 6.5, str(qty), border=1, align='C')
            pdf.cell(20, 6.5, f"Rs.{rate:,.0f}", border=1, align='R')
            pdf.cell(22, 6.5, f"Rs.{ltot:,.0f}", border=1, align='R', ln=1)

    pdf.ln(5)
    pdf.set_x(120)
    pdf.set_font('helvetica', 'B', 10.5)
    pdf.set_text_color(180, 83, 9)
    pdf.cell(45, 7, "Total Amount:", border='T', align='R')
    pdf.cell(30, 7, f"Rs.{financials['total_price']:,.2f}", border='T', align='R', ln=1)

    pdf_out = pdf.output(dest="S")
    pdf_bytes = pdf_out.encode("latin1") if isinstance(pdf_out, str) else bytes(pdf_out)
    buf = io.BytesIO(pdf_bytes)
    buf.seek(0)

    safe_name = re.sub(r'[^A-Za-z0-9_]+', '_', str(booking.get('name') or 'Customer')).strip('_') or 'Customer'
    return send_file(
        buf,
        as_attachment=True,
        download_name=f"{safe_name}_Fancy_Invoice.pdf",
        mimetype="application/pdf"
    )


@fancy.route('/fancy/collect_payment/<booking_id>', methods=['POST'])
def fancy_collect_payment(booking_id):
    if not session.get('logged_in'):
        return jsonify({"success": False, "error": "Session expired. Please log in again."}), 401

    try:
        oid = ObjectId(booking_id)
    except Exception:
        return jsonify({"success": False, "error": "Invalid booking ID"}), 400

    data = request.get_json(silent=True) or request.form or {}
    req_cycle_id = str(data.get("cycle_id") or request.args.get("cycle_id") or "").strip() or None

    target_cycle = None
    if req_cycle_id:
        try:
            target_cycle = get_cycle_by_id(req_cycle_id)
        except Exception:
            return jsonify({"success": False, "error": "Invalid cycle ID"}), 400
        if not target_cycle:
            return jsonify({"success": False, "error": "Selected cycle not found"}), 404
    else:
        target_cycle = get_selected_cycle()

    if not target_cycle or not target_cycle.get("collection_name"):
        return jsonify({"success": False, "error": "No Fancy cycle selected"}), 400

    if target_cycle.get("status") != "active" and not target_cycle.get("edit_override", False):
        return jsonify({"success": False, "error": "Selected cycle is locked"}), 403

    collection = db[target_cycle["collection_name"]]
    booking = collection.find_one({"_id": oid})
    if not booking:
        return jsonify({"success": False, "error": "Booking not found in selected cycle"}), 404

    raw_amt = data.get("amount")
    note = str(data.get("note") or "Balance payment").strip()

    try:
        cleaned_amt = re.sub(r'[₹,\s]', '', str(raw_amt or ''))
        collect_amt = round(float(cleaned_amt), 2)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Invalid payment amount"}), 400

    if collect_amt <= 0:
        return jsonify({"success": False, "error": "Payment amount must be greater than zero"}), 400

    financials = compute_booking_financials(booking)
    if collect_amt > financials["remaining_balance"] + 0.009:
        return jsonify({
            "success": False,
            "error": f"Payment (₹{collect_amt:.2f}) exceeds remaining balance (₹{financials['remaining_balance']:.2f})."
        }), 400

    now = datetime.utcnow()
    payments = list(booking.get("payments") or [])
    if not payments and financials["amount_paid"] > 0:
        payments.append({
            "amount": financials["amount_paid"],
            "date": booking.get("timestamp") or now,
            "note": "Previous payment",
        })
    payments.append({"amount": collect_amt, "date": now, "note": note})

    new_paid = round(financials["amount_paid"] + collect_amt, 2)
    new_remaining = round(max(0.0, financials["total_price"] - new_paid), 2)

    collection.update_one(
        {"_id": oid},
        {
            "$set": {
                "payments": payments,
                "amount_paid": new_paid,
                "given_price": new_paid,
                "remaining_balance": new_remaining,
                "updated_at": now,
            }
        }
    )

    try:
        log_fancy_action(
            booking.get("name", ""),
            booking.get("mobile", ""),
            "collect_payment",
            f"Collected ₹{collect_amt:.2f}. Paid: ₹{new_paid:.2f} / ₹{financials['total_price']:.2f}, Remaining: ₹{new_remaining:.2f}"
        )
    except Exception:
        pass

    return jsonify({
        "success": True,
        "status": "success",
        "total_price": financials["total_price"],
        "amount_paid": new_paid,
        "remaining_balance": new_remaining,
    })


@fancy.route('/api/fancy/customer/<customer_id>/update', methods=['POST'])
def api_fancy_customer_update(customer_id):
    """Updates customer master details (multi-mobile, multi-address, school, reference, notes)."""
    if not session.get('logged_in'):
        return jsonify(success=False, message="Session expired. Please log in again."), 401

    try:
        cid = ObjectId(customer_id)
    except Exception:
        return jsonify(success=False, message="Invalid customer ID."), 400

    customer = fcustomers.find_one({"_id": cid})
    if not customer:
        return jsonify(success=False, message="Customer not found."), 404

    data = request.get_json(silent=True) or {}
    name = re.sub(r"\s+", " ", str(data.get("name") or "").strip())
    if not name:
        return jsonify(success=False, message="Customer name is required."), 400

    try:
        mobiles = normalize_and_validate_mobiles(data.get("mobiles"))
        addresses = normalize_and_validate_addresses(data.get("addresses"))
    except ValueError as ve:
        return jsonify(success=False, message=str(ve)), 400

    primary_mobile = next(m["number"] for m in mobiles if m["is_primary"])
    primary_address = next(a["text"] for a in addresses if a["is_primary"])
    school = str(data.get("school") or "").strip()
    reference = str(data.get("reference") or "").strip()
    additional_info = str(data.get("additional_info") or "").strip()

    now = datetime.utcnow()
    fcustomers.update_one(
        {"_id": cid},
        {
            "$set": {
                "name": name,
                "mobile": primary_mobile,
                "mobiles": mobiles,
                "address": primary_address,
                "addresses": addresses,
                "school": school,
                "reference": reference,
                "additional_info": additional_info,
                "updated_at": now,
            }
        },
    )

    if school and school.lower() != 'none':
        try:
            from website.general.school_manager import upsert_fancy_school_from_booking
            upsert_fancy_school_from_booking(db, school)
        except Exception:
            pass
        try:
            if school not in get_cached_schools(db):
                db.School_Master.update_one(
                    {"name": school},
                    {"$setOnInsert": {"name": school}},
                    upsert=True,
                )
                record_school_in_cache(db, school)
        except Exception:
            pass

    try:
        log_fancy_action(
            name,
            primary_mobile,
            "update_customer",
            f"Updated customer profile ({len(mobiles)} mobile(s), {len(addresses)} address(es))",
        )
    except Exception:
        pass

    return jsonify(
        success=True,
        message="Customer profile updated successfully.",
        profile_url=url_for('fancy.fancy_profile', mobile=primary_mobile),
        primary_mobile=primary_mobile,
    )

@fancy.route('/update_booking', methods=['POST'])
def update_booking():
    """
    Updates ORDER details only for an existing Fancy booking.
    Customer profile fields (name, mobile, mobiles, address, addresses, school,
    reference, customer_id) are intentionally immutable here and must be edited
    from Customer Profile / Fancy Customers.
    """
    if not session.get('logged_in'):
        return jsonify(success=False, message="Session expired. Please log in again."), 401

    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict) or not data.get('id'):
            return jsonify(success=False, message="Booking ID is required."), 400

        try:
            oid = ObjectId(str(data['id']).strip())
        except Exception:
            return jsonify(success=False, message="Invalid booking ID."), 400

        req_cycle_id = str(data.get('cycle_id') or '').strip() or None
        target_cycle = None
        if req_cycle_id:
            try:
                target_cycle = get_cycle_by_id(req_cycle_id)
            except Exception:
                return jsonify(success=False, message="Invalid cycle ID."), 400
            if not target_cycle:
                return jsonify(success=False, message="Selected cycle not found."), 404
        else:
            target_cycle = get_selected_cycle()

        if not target_cycle or not target_cycle.get("collection_name"):
            return jsonify(success=False, message="No Fancy cycle selected."), 400

        if target_cycle.get("status") != "active" and not target_cycle.get("edit_override", False):
            return jsonify(success=False, message="Selected cycle is locked. Unlock it from Fancy Admin to edit orders."), 403

        collection = db[target_cycle["collection_name"]]
        existing = collection.find_one({'_id': oid})
        if not existing:
            return jsonify(success=False, message="Booking not found in this cycle."), 404

        raw_start = data.get('start_date') if data.get('start_date') not in (None, '') else existing.get('start_date')
        raw_end = data.get('end_date') if data.get('end_date') not in (None, '') else existing.get('end_date')
        req_start = parse_booking_date_safe(raw_start)
        req_end = parse_booking_date_safe(raw_end)
        if not req_start or not req_end:
            return jsonify(success=False, message="Valid start date and end date are required."), 400
        if req_start > req_end:
            return jsonify(success=False, message="End date must be on or after start date."), 400

        start_str = req_start.strftime('%Y-%m-%d')
        end_str = req_end.strftime('%Y-%m-%d')

        def _parse_money(raw_val, default=0.0):
            if raw_val in (None, ''):
                return round(float(default or 0), 2)
            cleaned = re.sub(r'[₹,\s]', '', str(raw_val))
            if not cleaned:
                return 0.0
            val = round(float(cleaned), 2)
            if val < 0:
                raise ValueError("Price cannot be negative.")
            return val

        additional_info = (
            str(data.get('additional_info') or '').strip()
            if 'additional_info' in data
            else str(existing.get('additional_info') or '').strip()
        )

        fin = compute_booking_financials(existing)
        amount_paid = fin['amount_paid']
        now = datetime.utcnow()

        if isinstance(data.get('products'), list):
            raw_pricing_mode = str(data.get('pricing_mode') or 'per_item').strip().lower()
            pricing_mode = 'overall' if raw_pricing_mode in ('overall', 'total') else 'per_item'
            overall_raw = data.get('overall_amount', data.get('total_price', data.get('price')))
            overall_amount = _parse_money(overall_raw, 0.0) if pricing_mode == 'overall' else None

            resolved_products, total_price = validate_and_resolve_booking_products(
                db,
                target_cycle,
                data.get('products'),
                start_str,
                end_str,
                submitted_cycle_id=str(target_cycle['_id']),
                exclude_booking_id=existing['_id'],
                pricing_mode=pricing_mode,
                overall_amount=overall_amount,
            )

            existing_cats_low = {c.lower() for c in get_cycle_categories(db, target_cycle)}
            for p in resolved_products:
                cat = p.get("category")
                dress_name = p.get("dress")
                if cat and cat.lower() not in existing_cats_low:
                    db.Costume_Category_Master.update_one(
                        {"name": cat},
                        {"$setOnInsert": {"name": cat}},
                        upsert=True
                    )
                    record_category_in_cache(db, target_cycle, cat)
                    existing_cats_low.add(cat.lower())
                if cat and dress_name:
                    upsert_product_to_master(db, cat, dress_name)
                    record_product_in_catalog_cache(db, target_cycle, cat, dress_name)

            remaining_balance = round(max(0.0, total_price - amount_paid), 2)
            costume_summary, details_summary = build_legacy_summary_fields(resolved_products)

            upd = {
                'costume': costume_summary,
                'details': details_summary,
                'products': resolved_products,
                'pricing_mode': pricing_mode,
                'price': total_price,
                'total_price': total_price,
                'amount_paid': amount_paid,
                'given_price': amount_paid,
                'remaining_balance': remaining_balance,
                'start_date': start_str,
                'end_date': end_str,
                'additional_info': additional_info,
                'updated_at': now,
            }
            collection.update_one({'_id': existing['_id']}, {'$set': upd})

            try:
                log_fancy_action(
                    existing.get("name", ""),
                    existing.get("mobile", ""),
                    "update_booking",
                    f"Updated order ({len(resolved_products)} item(s): {costume_summary}) | Total: ₹{total_price:.2f}",
                )
            except Exception:
                pass

            return jsonify(
                success=True,
                message="Order updated successfully.",
                total_price=total_price,
                amount_paid=amount_paid,
                remaining_balance=remaining_balance,
            )

        # Legacy single-product order-only update path
        new_price = _parse_money(data.get('price', existing.get('price', 0)), existing.get('price', 0))
        costume_val = str(data.get('costume') if 'costume' in data else existing.get('costume', '')).strip()
        if not costume_val:
            return jsonify(success=False, message="Costume / category is required."), 400
        details_val = str(data.get('details') if 'details' in data else existing.get('details', '')).strip()
        remaining_balance = round(max(0.0, new_price - amount_paid), 2)

        upd = {
            'costume': costume_val,
            'details': details_val,
            'price': new_price,
            'total_price': new_price,
            'remaining_balance': remaining_balance,
            'start_date': start_str,
            'end_date': end_str,
            'additional_info': additional_info,
            'updated_at': now,
        }
        if isinstance(existing.get('products'), list) and len(existing.get('products')) > 0:
            upd['pricing_mode'] = 'overall'

        collection.update_one({'_id': existing['_id']}, {'$set': upd})

        try:
            log_fancy_action(
                existing.get("name", ""),
                existing.get("mobile", ""),
                "update_booking",
                f"Updated order ({costume_val}) | Total: ₹{new_price:.2f}",
            )
        except Exception:
            pass

        return jsonify(
            success=True,
            message="Order updated successfully.",
            total_price=new_price,
            amount_paid=amount_paid,
            remaining_balance=remaining_balance,
        )

    except ValueError as ve:
        return jsonify(success=False, message=str(ve)), 400
    except Exception as e:
        current_app.logger.error(f"UPDATE BOOKING ERROR: {e}", exc_info=True)
        return jsonify(success=False, message="Failed to save order changes. Please try again."), 500

@fancy.route("/get_customer")
def get_customer():
    mobile = request.args.get("mobile")
    from website.general.customer_manager import lookup_fancy_customer_autocomplete
    from website.general.db import db
    return jsonify(lookup_fancy_customer_autocomplete(mobile, db))

@fancy.route('/fancy_calendar', methods=['GET', 'POST'])
def fancy_calendar():
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    today = datetime.now().date()
    selected_date = request.args.get('date')

    # ---------- HANDLE TAKEN / RETURNED ----------
    if request.method == 'POST':

        actions_raw = request.form.get('actions')

        if not actions_raw:
            return jsonify(success=False)

        actions = json.loads(actions_raw)

        for act in actions:

            bid = act['bookingId']
            field = act['field']
            cycle_id = act.get('cycleId')

            if not cycle_id:
                continue

            cycle = get_cycle_by_id(cycle_id)

            if not cycle:
                continue

            collection = db[
                cycle['collection_name']
            ]

            collection.update_one(
                {'_id': ObjectId(bid)},
                {'$set': {field: True}}
            )

        return jsonify(success=True)

    # ---------- FETCH ALL BOOKINGS ----------
    all_bookings = []

    for cycle in get_all_cycles():

        collection = db[
            cycle['collection_name']
        ]

        for b in collection.find():

            b['season'] = cycle['name']
            b['cycle_id'] = str(cycle['_id'])

            # Normalize dates
            for k in ['start_date', 'end_date']:

                v = b.get(k)

                if isinstance(v, datetime):

                    b[k] = v.strftime('%d-%m-%Y')

                elif isinstance(v, str):

                    formats = [
                        '%Y-%m-%d',
                        '%d-%m-%Y',
                        '%d-%m-%y'
                    ]

                    for fmt in formats:
                        try:
                            b[k] = datetime.strptime(
                                v,
                                fmt
                            ).strftime('%d-%m-%Y')
                            break
                        except:
                            pass

            all_bookings.append(b)

    # ---------- CALENDAR HIGHLIGHT DATES ----------
    booked_dates = set()

    for b in all_bookings:

        try:

            sd = datetime.strptime(
                b['start_date'],
                '%d-%m-%Y'
            ).date()

            ed = datetime.strptime(
                b['end_date'],
                '%d-%m-%Y'
            ).date()

            cur = sd

            while cur <= ed:

                booked_dates.add(
                    cur.strftime('%Y-%m-%d')
                )

                cur += timedelta(days=1)

        except:
            pass

    # ---------- BOOKINGS FOR SELECTED DATE ----------
    day_bookings = []

    if selected_date:

        sel = datetime.strptime(
            selected_date,
            '%Y-%m-%d'
        ).date()

        for b in all_bookings:

            try:

                sd = datetime.strptime(
                    b['start_date'],
                    '%d-%m-%Y'
                ).date()

                ed = datetime.strptime(
                    b['end_date'],
                    '%d-%m-%Y'
                ).date()

                if sd <= sel <= ed:
                    day_bookings.append(b)

            except:
                pass

    # ---------- UPCOMING & NOT RETURNED ----------
    upcoming = []
    not_returned = []

    for b in all_bookings:

        try:

            ed = datetime.strptime(
                b['end_date'],
                '%d-%m-%Y'
            ).date()

            if ed >= today:

                upcoming.append(b)

            elif ed < today and not b.get('returned'):

                not_returned.append(b)

        except:
            pass

    return render_template(
        'fancy/fancy_calendar.html',
        booked_dates=list(booked_dates),
        day_bookings=day_bookings,
        upcoming=upcoming,
        not_returned=not_returned,
        selected_date=selected_date,
        today=today.strftime('%Y-%m-%d')
    )

@fancy.route('/fancy_dashboard')
def fancy_dashboard():

    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    # -----------------------------
    # 1. CYCLE SELECTOR HANDLE
    # -----------------------------
    cycle_id = request.args.get('cycle_id')
    if cycle_id:
        set_selected_cycle(cycle_id)

    # -----------------------------
    # 2. SELECTED CYCLE DATA & BOOKINGS
    # -----------------------------
    collection = get_selected_collection()
    current_bookings = list(collection.find())

    # All bookings across all cycles (for longitudinal festival back-testing)
    all_bookings = []
    for cycle in get_all_cycles():
        c_col = db[cycle["collection_name"]]
        c_bookings = list(c_col.find())
        for b in c_bookings:
            b["season"] = cycle["name"]
        all_bookings.extend(c_bookings)

    # -----------------------------
    # 3. DETERMINISTIC ANALYTICS (Current Cycle)
    # -----------------------------
    metrics = compute_dashboard_metrics(current_bookings, all_bookings)
    primary_kpis = metrics["primary_kpis"]
    best_performers = metrics["best_performers"]
    charts = metrics["charts"]
    spikes = metrics["spikes"]
    top_schools_table = metrics["top_schools_table"]
    top_customers_table = metrics["top_customers_table"]

    # -----------------------------
    # 4. INVENTORY STOCK MAPPING
    # -----------------------------
    inventory_products = list(finventory.find())
    category_stock = {}
    total_stock = 0
    for p in inventory_products:
        cat = p.get("category", "General").strip().title()
        sizes = p.get("sizes", {})
        qty = 0
        if isinstance(sizes, dict):
            qty = sum(int(q) for q in sizes.values() if str(q).isdigit() or isinstance(q, (int, float)))
        category_stock[cat] = category_stock.get(cat, 0) + qty
        total_stock += qty

    # -----------------------------
    # 5. INDIAN FESTIVAL FORECAST CALENDAR
    # -----------------------------
    indian_events = [
        {"id": "republic_day", "name": "Republic Day", "month": 1, "day": 26, "category": "Freedom Fighters / Regional", "description": "National parade & school acts. High demand for Gandhi, Nehru, Bhagat Singh, Subhas Chandra Bose, and army/police uniforms."},
        {"id": "independence_day", "name": "Independence Day", "month": 8, "day": 15, "category": "Freedom Fighters / National Heroes", "description": "Independence Day assemblies. Highest demand for historic freedom fighter attire (Rani Laxmibai, Bhagat Singh, Gandhi, Nehru)."},
        {"id": "gandhi_jayanti", "name": "Gandhi Jayanti", "month": 10, "day": 2, "category": "Freedom Fighters / Khadi Attire", "description": "Birth anniversary of Mahatma Gandhi. High demand for dhotis, bald wigs, spectacles, and Nehru caps."},
        {"id": "teachers_day", "name": "Teachers' Day", "month": 9, "day": 5, "category": "Professional / Formal Costumes", "description": "Teachers' Day plays and roleplays. Demand for formal blazers, sarees, doctor, lawyer, and corporate uniforms."},
        {"id": "childrens_day", "name": "Children's Day", "month": 11, "day": 14, "category": "Cartoon Characters / Animals / Nehru", "description": "Children's Day events. High demand for cartoon characters (Doraemon, Mickey Mouse), animal onesies, and Chacha Nehru jackets."},
        {"id": "christmas", "name": "Christmas Concerts", "month": 12, "day": 25, "category": "Christmas / Angels / Santa Claus", "description": "School Christmas concerts. High demand for Santa Claus outfits, Elf costumes, Angel wings, and Shepherd robes."},
        {"id": "janmashtami", "name": "Krishna Janmashtami", "month": 9, "day": 3, "category": "Mythological (Krishna/Radha)", "description": "Krishna tableaus and dahi handi. Peak demand for Bal Krishna crown, flute, peacock feather, and Radha lehengas."},
        {"id": "navaratri", "name": "Navaratri Festival", "month": 10, "day": 12, "category": "Chaniya Choli / Kediyu", "description": "9 days of Garba. Huge demand for heavily-embroidered Chaniya Cholis, Kediyus, turbans, and oxidized ornaments."}
    ]

    import datetime as dt
    today_dt = datetime.now()
    forecast_calendar = []

    for ev in indian_events:
        year = today_dt.year
        ev_date = dt.datetime(year, ev["month"], ev["day"])
        if ev_date.date() < today_dt.date():
            ev_date = dt.datetime(year + 1, ev["month"], ev["day"])
        countdown = (ev_date.date() - today_dt.date()).days

        matching_bookings = []
        event_categories = Counter()
        event_costumes = Counter()
        for b in all_bookings:
            sd = safe_parse_date(b.get("start_date"))
            if sd:
                try:
                    ev_date_by_year = dt.date(sd.year, ev["month"], ev["day"])
                except ValueError:
                    ev_date_by_year = dt.date(sd.year, ev["month"], ev["day"] - 1)

                diff = (sd - ev_date_by_year).days
                if -3 <= diff <= 3:
                    costume = b.get("details", b.get("costume", "Unknown")).strip().title()
                    cat = b.get("costume", "General").strip().title()
                    event_categories[cat] += 1
                    event_costumes[costume] += 1
                    matching_bookings.append({
                        "name": b.get("name", "Unknown"),
                        "mobile": b.get("mobile", ""),
                        "costume": costume,
                        "date": sd.strftime("%d-%m-%Y"),
                        "price": b.get("price", 0),
                        "season": b.get("season", "Historical")
                    })

        top_cats = [c for c, _ in event_categories.most_common(2)]
        top_dresses = [f"{d} ({count})" for d, count in event_costumes.most_common(5)]
        dynamic_category = ", ".join(top_cats) if top_cats else ev["category"]
        dynamic_desc = f"Top historical costumes: {', '.join(top_dresses)}" if top_dresses else ev["description"]

        total_available_stock = sum(category_stock.get(cat, 0) for cat in top_cats) or category_stock.get("Bhagwan", 20)
        deficit = max(0, len(matching_bookings) - total_available_stock)

        forecast_calendar.append({
            "id": ev["id"],
            "name": ev["name"],
            "date": ev_date.strftime("%d-%m-%Y"),
            "countdown": countdown,
            "category": dynamic_category,
            "description": dynamic_desc,
            "spike_count": len(matching_bookings),
            "bookings": matching_bookings,
            "total_stock": total_available_stock,
            "deficit": deficit,
            "status": "Critical Deficit" if deficit > 10 else "Moderate Shortage" if deficit > 0 else "Stock Adequate"
        })

    forecast_calendar.sort(key=lambda x: x["countdown"])

    # -----------------------------
    # 6. AI ENRICHMENT (Cached & Privacy-Sanitized)
    # -----------------------------
    festival_ai_advice = generate_festival_forecast_insights(forecast_calendar)
    for ev in forecast_calendar:
        if ev["id"] in festival_ai_advice:
            ev["ai_advice"] = festival_ai_advice[ev["id"]].get("actionable_advice", "")
            ev["ai_outlook"] = festival_ai_advice[ev["id"]].get("demand_outlook", "Moderate")
            ev["ai_characters"] = festival_ai_advice[ev["id"]].get("key_characters", [])
        else:
            ev["ai_advice"] = "Monitor historical booking velocity and maintain buffer stock."
            ev["ai_outlook"] = "Steady"
            ev["ai_characters"] = []

    spike_explanations = explain_anomaly_spikes(spikes)
    spike_map = {sp["date"]: sp for sp in spike_explanations}
    for s in spikes:
        if s["date"] in spike_map:
            s["explanation"] = spike_map[s["date"]].get("explanation", "")
            s["operational_tip"] = spike_map[s["date"]].get("operational_tip", "")

    ai_insights = generate_dashboard_ai_insights(
        primary_kpis,
        best_performers,
        charts["best_products_by_revenue"],
        charts["category_revenue_share"],
        top_schools_table,
        best_performers["top_customer"]
    )

    selected_cycle = get_selected_cycle()
    all_cycles = get_all_cycles()

    # Customer & Locality Intelligence (single home inside Dashboard)
    try:
        from website.general.customer_insights import build_insights_with_localities
        insights = build_insights_with_localities(db, "fancy")
    except Exception as _ins_err:
        print(f"[FANCY DASHBOARD INSIGHTS NOTICE] {_ins_err}", flush=True)
        insights = None

    # School Intelligence (unified Fancy_Schools analysis cross-joined with Customer Insights)
    try:
        from website.general.school_insights import build_school_insights_with_localities
        school_insights = build_school_insights_with_localities(db, customer_insights=insights)
    except Exception as _sch_err:
        print(f"[FANCY DASHBOARD SCHOOL INSIGHTS NOTICE] {_sch_err}", flush=True)
        school_insights = None

    return render_template(
        'fancy/fancy_dashboard.html',
        # Strict Primary KPIs (as requested by user)
        primary_kpis=primary_kpis,
        total_bookings=primary_kpis["total_bookings"],
        total_revenue=primary_kpis["total_revenue"],
        avg_revenue_per_booking=primary_kpis["avg_revenue_per_booking"],
        unique_customers=primary_kpis["unique_customers"],
        total_units_rented=primary_kpis["total_units_rented"],
        # Best Performers
        best_performers=best_performers,
        # Charts Datasets
        charts=charts,
        best_products_by_revenue=charts["best_products_by_revenue"],
        category_revenue_share=charts["category_revenue_share"],
        weekly_pickup_pattern=charts["weekly_pickup_pattern"],
        monthly_revenue_data=charts["monthly_revenue"],
        daily_velocity=charts["daily_velocity"],
        # Spikes & Anomalies
        spikes=spikes,
        # Tables
        top_schools_table=top_schools_table,
        top_customers_table=top_customers_table,
        # Forecast Calendar with AI Advisory
        forecast_calendar=forecast_calendar,
        # Dashboard-Wide AI Strategic Insights
        ai_insights=ai_insights,
        # Cycle info
        selected_cycle=selected_cycle,
        all_cycles=all_cycles,
        total_stock=total_stock,
        advanced_stats=metrics.get("advanced_stats", {}),
        insights=insights,
        school_insights=school_insights,
    )


# -------------------------------------------------------------
# DRILL-DOWN REST API ENDPOINT (Category / Product / School / Customer / Month / Day / Date / Cycle)
# -------------------------------------------------------------
import urllib.parse

@fancy.route('/api/fancy/drilldown/<entity_type>', defaults={'entity_id': ''}, strict_slashes=False)
@fancy.route('/api/fancy/drilldown/<entity_type>/<path:entity_id>', strict_slashes=False)
def api_fancy_drilldown(entity_type, entity_id):
    if not session.get('logged_in'):
        return jsonify({"status": "error", "error": "Unauthorized"}), 401

    try:
        # Fallback to query param 'id' if entity_id is not in path
        if not entity_id or not entity_id.strip():
            entity_id = request.args.get('id', '').strip()

        if entity_id:
            entity_id = urllib.parse.unquote(entity_id).strip()

        collection = get_selected_collection()
        bookings = list(collection.find())

        entity_type_clean = entity_type.strip().lower()
        entity_data = None

        # Provide sensible default if entity_id is still empty
        if not entity_id:
            if entity_type_clean == 'cycle':
                entity_id = 'current'
            elif entity_type_clean == 'category':
                items, _ = normalize_cycle_bookings(bookings)
                cats = [it["canonical_category"] for it in items if it.get("canonical_category")]
                if cats:
                    entity_id = Counter(cats).most_common(1)[0][0]
                else:
                    return jsonify({"status": "error", "error": "No categories available in the active cycle"}), 404
            elif entity_type_clean == 'month':
                # Default to latest month
                for b in bookings:
                    d = safe_parse_date(b.get("start_date") or b.get("booking_date"))
                    if d:
                        entity_id = f"{d.year}-{d.month:02d}"
                        break
                if not entity_id:
                    entity_id = datetime.now().strftime("%Y-%m")
            else:
                return jsonify({"status": "error", "error": f"{entity_type.capitalize()} ID parameter is required"}), 400

        if entity_type_clean == 'category':
            entity_data = get_category_drilldown(entity_id, bookings)
        elif entity_type_clean == 'product':
            entity_data = get_product_drilldown(entity_id, bookings)
        elif entity_type_clean == 'school':
            entity_data = get_school_drilldown(entity_id, bookings)
        elif entity_type_clean == 'customer':
            all_bookings = []
            for cycle in get_all_cycles():
                c_col = db[cycle["collection_name"]]
                all_bookings.extend(list(c_col.find()))
            entity_data = get_customer_drilldown(entity_id, bookings, all_bookings)
        elif entity_type_clean == 'month':
            entity_data = get_month_drilldown(entity_id, bookings)
        elif entity_type_clean == 'day':
            entity_data = get_day_drilldown(entity_id, bookings)
        elif entity_type_clean == 'date':
            entity_data = get_date_drilldown(entity_id, bookings)
        elif entity_type_clean == 'cycle':
            entity_data = get_cycle_drilldown(bookings)
        else:
            return jsonify({"status": "error", "error": f"Invalid entity type '{entity_type}'"}), 400

        if not entity_data:
            return jsonify({"status": "error", "error": f"{entity_type.capitalize()} '{entity_id}' not found"}), 404

        # Generate AI insights (Completely disabled for customer)
        if entity_type_clean == 'customer':
            ai_insights = []
        else:
            ai_insights = generate_drilldown_ai_insights(entity_type.capitalize(), entity_data)

        return jsonify({
            "status": "success",
            "data": entity_data,
            "ai_insights": ai_insights
        })

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"status": "error", "error": f"Failed to retrieve {entity_type} drilldown: {str(e)}"}), 500


# -------------------------------------------------------------
# ON-DEMAND AI REFRESH API
# -------------------------------------------------------------
@fancy.route('/api/fancy/refresh_ai', methods=['POST'])
def api_fancy_refresh_ai():
    if not session.get('logged_in'):
        return jsonify({"error": "Unauthorized"}), 401

    # Invalidate AI cache in MongoDB
    db["fancy_ai_cache"].delete_many({})
    return jsonify({"status": "success", "message": "AI cache refreshed successfully"})


from io import BytesIO
from flask import send_file
from openpyxl import Workbook

@fancy.route('/download_dashboard_excel')
def download_dashboard_excel():

    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    collection = get_selected_collection()
    current_bookings = list(collection.find())

    items, summary = normalize_cycle_bookings(current_bookings)

    wb = Workbook()

    # Sheet 1: Normalized Line Items
    ws1 = wb.active
    ws1.title = "Normalized Rentals"
    ws1.append([
        "Booking ID",
        "Date",
        "Customer Name",
        "School",
        "Canonical Product",
        "Category",
        "Units Rented",
        "Allocated Revenue (Rs)"
    ])
    for it in items:
        ws1.append([
            it["booking_id"],
            it["booking_date"],
            it["customer_name"],
            it["school_clean"],
            it["canonical_product"],
            it["canonical_category"],
            it["units"],
            it["allocated_revenue"]
        ])

    # Sheet 2: Category Summary
    ws2 = wb.create_sheet("Category Summary")
    ws2.append(["Category", "Units Rented", "Total Revenue (Rs)"])
    cat_rev = Counter()
    cat_units = Counter()
    for it in items:
        cat_rev[it["canonical_category"]] += it["allocated_revenue"]
        cat_units[it["canonical_category"]] += it["units"]
    for c, rev in cat_rev.most_common():
        ws2.append([c, cat_units[c], round(rev, 2)])

    # Sheet 3: Product Summary
    ws3 = wb.create_sheet("Product Summary")
    ws3.append(["Product Name", "Category", "Units Rented", "Total Revenue (Rs)"])
    prod_rev = Counter()
    prod_units = Counter()
    prod_cat = {}
    for it in items:
        p = it["canonical_product"]
        prod_rev[p] += it["allocated_revenue"]
        prod_units[p] += it["units"]
        prod_cat[p] = it["canonical_category"]
    for p, rev in prod_rev.most_common():
        ws3.append([p, prod_cat.get(p, "General"), prod_units[p], round(rev, 2)])

    # Sheet 4: School Leaderboard (Current Cycle)
    ws4 = wb.create_sheet("School Leaderboard")
    ws4.append(["Rank", "School Name", "Bookings", "Total Revenue (Rs)"])
    school_rev = Counter()
    school_cnt = Counter()
    for it in items:
        if not it["is_walkin"]:
            school_rev[it["school_clean"]] += it["allocated_revenue"]
            school_cnt[it["school_clean"]] += 1
    for rank, (s, rev) in enumerate(school_rev.most_common(), 1):
        ws4.append([rank, s, school_cnt[s], round(rev, 2)])

    output = BytesIO()
    wb.save(output)
    output.seek(0)

    return send_file(
        output,
        as_attachment=True,
        download_name="fancy_dashboard_report.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


@fancy.route("/fancy_inventory", methods=["GET", "POST"])
def fancy_inventory():
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))
    if request.method == "POST":
        name = request.form.get("name")
        color = request.form.get("color")
        category = request.form.get("category")

        size_names = request.form.getlist("size_name[]")
        size_qtys = request.form.getlist("size_qty[]")

        sizes = {}
        for s, q in zip(size_names, size_qtys):
            if s.strip() and q.strip():
                sizes[s.strip()] = int(q)

        finventory.insert_one({
            "name": name,
            "color": color,
            "category": category,
            "sizes": sizes
        })

        return redirect(url_for("fancy.fancy_inventory"))

    products = list(finventory.find())
    return render_template("fancy/fancy_inventory.html", products=products)


@fancy.route("/fancy_inventory/update/<id>", methods=["POST"])
def update_fancy_inventory(id):
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))
    name = request.form.get("name")
    color = request.form.get("color")
    category = request.form.get("category")

    size_names = request.form.getlist("size_name[]")
    size_qtys = request.form.getlist("size_qty[]")

    sizes = {}
    for s, q in zip(size_names, size_qtys):
        if s.strip() and q.strip():
            sizes[s.strip()] = int(q)

    finventory.update_one(
        {"_id": ObjectId(id)},
        {"$set": {
            "name": name,
            "color": color,
            "category": category,
            "sizes": sizes
        }}
    )

    return redirect(url_for("fancy.fancy_inventory"))


@fancy.route("/fancy_inventory/delete/<id>", methods=["POST"])
def delete_fancy_inventory(id):
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))
    finventory.delete_one({"_id": ObjectId(id)})
    return redirect(url_for("fancy.fancy_inventory"))

@fancy.route('/fancy_profile')
def fancy_profile():
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    mobile = (request.args.get('mobile') or '').strip()
    cust_id_param = (request.args.get('id') or '').strip()

    customer = None
    if cust_id_param:
        try:
            customer = fcustomers.find_one({"_id": ObjectId(cust_id_param)})
        except Exception:
            customer = None

    if not customer and mobile:
        customer = fcustomers.find_one(build_fancy_customer_mobile_query(mobile))

    if not customer and not mobile and not cust_id_param:
        return "Mobile number or customer ID missing", 400
    if not customer:
        return "Customer not found", 404

    customer_id_str = str(customer["_id"])
    customer_mobiles = extract_customer_mobiles(customer)
    customer_addresses = extract_customer_addresses(customer)
    primary_mobile = next(
        (m["number"] for m in customer_mobiles if m.get("is_primary")),
        customer_mobiles[0]["number"] if customer_mobiles else str(customer.get("mobile") or ""),
    )

    # Match bookings across all cycles by customer_id OR any primary/secondary mobile
    or_clauses = [{"customer_id": customer_id_str}]
    search_nums = {m["number"] for m in customer_mobiles if m.get("number")}
    if mobile:
        nm = normalize_mobile(mobile)
        if nm:
            search_nums.add(nm)
    for num in search_nums:
        q = build_fancy_customer_mobile_query(num)
        or_clauses.extend(q.get("$or", [q]))
    booking_query = {"$or": or_clauses}

    today_date = datetime.now().date()
    all_bookings = []
    seen_booking_keys = set()
    category_counter = Counter()
    product_counter = Counter()
    season_map = {}
    seasons_seen = []
    all_categories_set = set()
    schools_seen = []
    refs_seen = []
    booking_notes = []
    total_items_rented = 0
    duration_days_list = []
    date_objs = []

    def _add_unique(target_list, val):
        clean = str(val or "").strip()
        if clean and clean.lower() != "none" and not any(x.lower() == clean.lower() for x in target_list):
            target_list.append(clean)

    _add_unique(schools_seen, customer.get("school"))
    _add_unique(refs_seen, customer.get("reference"))

    for cycle in get_all_cycles():
        col_name = cycle.get("collection_name")
        if not col_name:
            continue
        cid_str = str(cycle["_id"])
        cycle_locked = (cycle.get("status") != "active" and not cycle.get("edit_override", False))
        collection = db[col_name]

        for b in collection.find(booking_query):
            bkey = (cid_str, str(b["_id"]))
            if bkey in seen_booking_keys:
                continue
            seen_booking_keys.add(bkey)

            b["season"] = cycle.get("name", "")
            b["cycle_id"] = cid_str
            b["cycle_locked"] = cycle_locked
            b["financials"] = compute_booking_financials(b)

            if b["season"] and b["season"] not in seasons_seen:
                seasons_seen.append(b["season"])

            _add_unique(schools_seen, b.get("school"))
            _add_unique(refs_seen, b.get("reference"))

            sd_obj = parse_booking_date_safe(b.get("start_date"))
            ed_obj = parse_booking_date_safe(b.get("end_date"))
            b["start_date_iso"] = sd_obj.strftime("%Y-%m-%d") if sd_obj else ""
            b["end_date_iso"] = ed_obj.strftime("%Y-%m-%d") if ed_obj else ""
            b["start_date"] = sd_obj.strftime("%d-%m-%Y") if sd_obj else str(b.get("start_date") or "-")
            b["end_date"] = ed_obj.strftime("%d-%m-%Y") if ed_obj else str(b.get("end_date") or "-")

            if sd_obj and ed_obj and ed_obj >= sd_obj:
                dur = (ed_obj - sd_obj).days + 1
                b["duration_days"] = dur
                duration_days_list.append(dur)
            else:
                b["duration_days"] = None

            if sd_obj:
                date_objs.append(sd_obj)

            b["is_upcoming"] = bool(ed_obj and ed_obj >= today_date)

            b_note = str(b.get("additional_info") or "").strip()
            if b_note:
                booking_notes.append({
                    "note": b_note,
                    "date": b["start_date"],
                    "season": b["season"],
                })

            raw_products = b.get("products")
            has_products = isinstance(raw_products, list) and len(raw_products) > 0
            b["has_products"] = has_products

            pricing_mode_raw = str(b.get("pricing_mode") or "").strip().lower()
            if pricing_mode_raw in ("overall", "total"):
                pricing_mode = "overall"
            elif has_products and sum(float(p.get("line_total", 0) or 0) for p in raw_products if isinstance(p, dict)) == 0 and b["financials"]["total_price"] > 0:
                pricing_mode = "overall"
            else:
                pricing_mode = "per_item"
            b["pricing_mode_resolved"] = pricing_mode

            order_items_count = 0
            clean_products = []
            if has_products:
                for p in raw_products:
                    if isinstance(p, dict):
                        qty = int(p.get("quantity", 1) or 1)
                        cat = str(p.get("category") or "").strip()
                        dress = str(p.get("dress") or "").strip()
                        order_items_count += qty
                        total_items_rented += qty
                        if cat:
                            category_counter[cat.title()] += qty
                            all_categories_set.add(cat)
                        if dress:
                            product_counter[dress.title()] += qty
                        clean_products.append({
                            "category": cat,
                            "icon": get_category_icon_filename(cat),
                            "dress": dress,
                            "quantity": qty,
                            "unit_price": round(float(p.get("unit_price", 0) or 0), 2),
                            "line_total": round(float(p.get("line_total", 0) or 0), 2),
                            "details": str(p.get("details") or "").strip(),
                        })
            else:
                order_items_count = 1
                total_items_rented += 1
                raw_cat = str(b.get("costume") or "").strip()
                raw_det = str(b.get("details") or "").strip()
                if raw_cat:
                    for part in [pt.strip() for pt in raw_cat.split(",") if pt.strip()]:
                        category_counter[part.title()] += 1
                        all_categories_set.add(part)
                if raw_det:
                    product_counter[raw_det.title()[:40]] += 1
            b["clean_products"] = clean_products
            b["costume_icon"] = get_category_icon_filename(b.get("costume"))

            s_entry = season_map.setdefault(b["season"], {"season": b["season"], "count": 0, "total": 0.0, "items": 0})
            s_entry["count"] += 1
            s_entry["total"] = round(s_entry["total"] + b["financials"]["total_price"], 2)
            s_entry["items"] += order_items_count

            payments_display = []
            for pm in (b.get("payments") or []):
                if isinstance(pm, dict):
                    p_dt = pm.get("date")
                    p_dt_str = p_dt.strftime("%d-%m-%Y") if isinstance(p_dt, datetime) else str(p_dt or "-")
                    payments_display.append({
                        "amount": round(float(pm.get("amount", 0) or 0), 2),
                        "date": p_dt_str,
                        "note": str(pm.get("note") or "Payment").strip(),
                    })
            b["payments_display"] = payments_display

            b["search_blob"] = " ".join([
                str(b.get("season") or ""),
                str(b.get("costume") or ""),
                str(b.get("details") or ""),
                str(b.get("school") or ""),
                str(b.get("reference") or ""),
                str(b.get("additional_info") or ""),
                b["start_date"],
                b["end_date"],
                b["start_date_iso"],
                b["end_date_iso"],
                " ".join(f"{p['category']} {p['dress']} {p['details']}" for p in clean_products),
            ]).lower()

            all_bookings.append(b)

    # Sort latest first
    all_bookings.sort(
        key=lambda x: (x.get("timestamp") or datetime.min, x.get("start_date_iso") or ""),
        reverse=True,
    )

    total_spent = round(sum(b["financials"]["total_price"] for b in all_bookings), 2)
    upcoming_count = sum(1 for b in all_bookings if b["is_upcoming"])
    avg_order_value = round(total_spent / len(all_bookings), 2) if all_bookings else 0.0
    highest_order = round(max((b["financials"]["total_price"] for b in all_bookings), default=0.0), 2)
    avg_items_per_order = round(total_items_rented / len(all_bookings), 1) if all_bookings else 0.0
    avg_duration_days = round(sum(duration_days_list) / len(duration_days_list), 1) if duration_days_list else 0.0

    last_dt = max(date_objs) if date_objs else None
    last_activity_label = "—"
    if last_dt:
        delta = (today_date - last_dt).days
        if delta < 0:
            last_activity_label = f"in {abs(delta)}d"
        elif delta == 0:
            last_activity_label = "today"
        elif delta == 1:
            last_activity_label = "yesterday"
        elif delta < 30:
            last_activity_label = f"{delta}d ago"
        elif delta < 365:
            last_activity_label = f"{delta // 30}mo ago"
        else:
            last_activity_label = f"{delta // 365}y ago"

    # Resolve customer locality using Fancy localities + Custom_Localities
    locality = str(customer.get("locality") or "").strip()
    if not locality:
        try:
            from website.general.utils import resolve_customer_locality
            from website.general.db import custom_localities
            active_locs = list(KNOWN_LOCALITIES_FANCY)
            for cl in custom_localities.find({}, {"name": 1}):
                cname = cl.get("name")
                if cname and cname not in active_locs:
                    active_locs.insert(0, cname)
            locality = resolve_customer_locality(customer, active_locs) or ""
        except Exception:
            locality = ""

    created_dt = customer.get("created_at")
    updated_dt = customer.get("updated_at")
    created_display = created_dt.strftime("%d-%m-%Y") if isinstance(created_dt, datetime) else (min(date_objs).strftime("%d-%m-%Y") if date_objs else "—")
    updated_display = updated_dt.strftime("%d-%m-%Y") if isinstance(updated_dt, datetime) else "—"

    season_breakdown = [season_map[s] for s in seasons_seen if s in season_map]

    profile_stats = {
        "total_bookings": len(all_bookings),
        "total_spent": total_spent,
        "upcoming_count": upcoming_count,
        "avg_order_value": avg_order_value,
        "highest_order": highest_order,
        "avg_items_per_order": avg_items_per_order,
        "avg_duration_days": avg_duration_days,
        "last_activity_label": last_activity_label,
        "seasons_count": len(seasons_seen),
        "total_items_rented": total_items_rented,
        "first_booking_display": min(date_objs).strftime("%d-%m-%Y") if date_objs else "—",
        "last_booking_display": last_dt.strftime("%d-%m-%Y") if last_dt else "—",
        "created_display": created_display,
        "updated_display": updated_display,
        "locality": locality,
        "all_schools": schools_seen,
        "all_references": refs_seen,
        "booking_notes": booking_notes[:6],
        "top_categories": [
            {"name": cat, "count": cnt, "icon": get_category_icon_filename(cat)}
            for cat, cnt in category_counter.most_common(6)
        ],
        "top_products": [
            {"name": name, "count": cnt}
            for name, cnt in product_counter.most_common(6)
        ],
        "season_breakdown": season_breakdown,
    }

    # Include selected cycle categories + any categories used in this customer's history
    selected_cycle = get_selected_cycle()
    for cat in get_cycle_categories(db, selected_cycle):
        all_categories_set.add(cat)
    categories_list = sorted(all_categories_set, key=lambda s: s.lower())

    # Cross-check Navaratri customer presence (read-only info + link)
    navaratri_mobile = ""
    navaratri_info = None
    try:
        for num in search_nums:
            nc = ncustomers.find_one(build_flexible_mobile_query(num))
            if nc:
                navaratri_mobile = normalize_mobile(nc.get("mobile")) or num
                navaratri_info = {
                    "mobile": navaratri_mobile,
                    "group": str(nc.get("group") or "").strip(),
                    "reference": str(nc.get("reference") or "").strip(),
                }
                break
    except Exception:
        pass
    except Exception:
        pass

    bookings_edit_map = {}
    for b in all_bookings:
        bid = str(b["_id"])
        fin = b["financials"]
        bookings_edit_map[bid] = {
            "id": bid,
            "cycle_id": b["cycle_id"],
            "cycle_locked": b["cycle_locked"],
            "season": b["season"],
            "start_date": b["start_date_iso"],
            "end_date": b["end_date_iso"],
            "costume": str(b.get("costume") or ""),
            "details": str(b.get("details") or ""),
            "additional_info": str(b.get("additional_info") or ""),
            "pricing_mode": b["pricing_mode_resolved"],
            "has_products": b["has_products"],
            "products": b["clean_products"],
            "price": round(fin["total_price"], 2),
        }

    customer_edit_data = {
        "id": customer_id_str,
        "name": str(customer.get("name") or ""),
        "school": str(customer.get("school") or ""),
        "reference": str(customer.get("reference") or ""),
        "additional_info": str(customer.get("additional_info") or ""),
        "mobiles": customer_mobiles or ([{"number": primary_mobile, "is_primary": True}] if primary_mobile else []),
        "addresses": customer_addresses or ([{"text": str(customer.get("address") or ""), "is_primary": True}] if customer.get("address") else []),
    }

    return render_template(
        "fancy/fancy_profile.html",
        customer=customer,
        customer_id=customer_id_str,
        primary_mobile=primary_mobile,
        customer_mobiles=customer_mobiles,
        customer_addresses=customer_addresses,
        customer_edit_data=customer_edit_data,
        bookings=all_bookings,
        bookings_edit_map=bookings_edit_map,
        profile_stats=profile_stats,
        seasons=seasons_seen,
        categories=categories_list,
        schools_list=get_cached_schools(db),
        navaratri_mobile=navaratri_mobile,
        navaratri_info=navaratri_info,
        total_spent=total_spent,
    )

@fancy.route("/fancy_cycles")
def fancy_cycles_page():

    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    return redirect("/fancy_admin")


@fancy.route("/fancy_cycles/start", methods=["POST"])
@fancy.route("/fancy_cycles/create", methods=["POST"])
def create_fancy_cycle_route():

    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    name = (request.form.get("name") or "").strip()
    collection_name = (request.form.get("collection_name") or "").strip()

    if not name or not collection_name:
        flash("❌ Cycle name and collection name are required.", "error")
        return redirect("/fancy_admin")

    try:
        new_cycle_id = create_cycle(
            name,
            collection_name
        )
        set_selected_cycle(new_cycle_id)
        flash(f"✅ Cycle '{name}' started successfully.", "success")
    except Exception as e:
        flash(f"❌ {e}", "error")

    return redirect("/fancy_admin")


@fancy.route("/fancy_cycles/select/<cycle_id>", methods=["GET", "POST"])
def select_fancy_cycle_id(cycle_id):
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    set_selected_cycle(cycle_id)
    return redirect("/fancy_admin")


@fancy.route("/fancy_cycles/select", methods=["GET", "POST"])
def select_fancy_cycle():
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    cycle_id = request.form.get("cycle_id") or request.args.get("cycle_id")
    if cycle_id:
        set_selected_cycle(cycle_id)

    return redirect("/fancy_admin")

@fancy.route("/fancy_cycles/end", methods=["POST"])
@fancy.route("/fancy_cycles/end/<cycle_id>", methods=["GET", "POST"])
def end_fancy_cycle_route(cycle_id=None):
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    if request.method == "POST":
        target_id = request.form.get("cycle_id") or cycle_id
        password = request.form.get("password")

        if password != ADMIN_PASS:
            flash("❌ Authentication failed: Invalid Admin Password!", "error")
            return redirect("/fancy_admin")

        if end_cycle(target_id):
            flash("✅ Active Fancy cycle ended successfully.", "success")
        else:
            flash("❌ Could not end cycle.", "error")
        return redirect("/fancy_admin")

    flash("⚠️ Password confirmation required to end a cycle.", "error")
    return redirect("/fancy_admin")


@fancy.route("/fancy_cycles/reactivate", methods=["POST"])
@fancy.route("/fancy_cycles/reactivate/<cycle_id>", methods=["GET", "POST"])
def reactivate_fancy_cycle_route(cycle_id=None):
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    if request.method == "POST":
        target_id = request.form.get("cycle_id") or cycle_id
        password = request.form.get("password")

        if password != ADMIN_PASS:
            flash("❌ Authentication failed: Invalid Admin Password!", "error")
            return redirect("/fancy_admin")

        success, msg = reactivate_cycle(target_id)
        if success:
            flash(msg, "success")
        else:
            flash(f"❌ {msg}", "error")
        return redirect("/fancy_admin")

    flash("⚠️ Password confirmation required to reactivate a cycle.", "error")
    return redirect("/fancy_admin")


@fancy.route("/fancy_cycles/unlock/<cycle_id>", methods=["POST"])
def unlock_cycle(cycle_id):

    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    entered_id = request.form.get('id')
    entered_pass = request.form.get('password')

    if entered_id != ADMIN_ID or entered_pass != ADMIN_PASS:
        flash("❌ Invalid credentials!", "error")
        return redirect("/fancy_admin")

    fancy_cycles.update_one(
        {"_id": ObjectId(cycle_id)},
        {
            "$set": {
                "edit_override": True
            }
        }
    )

    flash("🔓 Cycle unlocked successfully!", "success")
    return redirect("/fancy_admin")


@fancy.route(
    "/fancy_cycles/lock/<cycle_id>"
)
def lock_cycle(cycle_id):

    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    fancy_cycles.update_one(
        {"_id": ObjectId(cycle_id)},
        {
            "$set": {
                "edit_override": False
            }
        }
    )

    flash("🔒 Cycle locked successfully!", "success")
    return redirect("/fancy_admin")

KNOWN_LOCALITIES_FANCY = [
    "Lambha", "Dehgam", "Patan", "Palanpur", "Unjha", "Visnagar", "Mehsana", "Kalol", "Chhatral", "Kadi", "Himmatnagar", "Gandhinagar",
    "Nadiad", "Anand", "Bakrol", "Vadtal", "Vadodara", "Surat", "Rajkot", "Kheda", "Sanand", "Dholka", "Bavla",
    "Aslali", "Bareja", "Changodar", "Moraiya",
    "Nava Vadaj", "Vadaj", "Jay Hind", "Arbuda Nagar", "Haridarshan", "Hathijan", "Vivekanand Nagar",
    "Saijpur Bogha", "Saijpur", "Jivraj Park", "South Bopal", "Bopal", "Ghatlodiya", "Gordhanwadi", "Maniyasa", "Laxminarayan",
    "Jashodanagar", "Jashoda Nagar", "Bhadwat Nagar", "Prahlad Nagar", "Prahladnagar", "Prerna Tirth", "Satelite",
    "New Maninagar", "New Vatva", "Shahwadi", "Motipura", "Sureliya", "Khodiyar Nagar", "Rajendra Park", "Saheed Circle", "Aman Nagar",
    "Vastral", "Maninagar", "Khokhra", "Isanpur", "Amraiwadi", "Ghodasar",
    "Vatva", "Odhav", "Hatkeshwar", "CTM", "Nikol", "Ramol", "Narol",
    "Bapunagar", "Saraspur", "Asarwa", "Shahibaug", "Naroda", "Rakhial",
    "Sarangpur", "Kalupur", "Astodia", "Raipur", "Lal Darwaja", "Geeta Mandir",
    "Shahpur", "Dani Limda", "Navrangpura", "Satellite", "Vastrapur", "Bodakdev",
    "Thaltej", "Sola", "Gota", "Ghatlodia", "Naranpura", "Paldi", "Vasna",
    "Ranip", "Sabarmati", "Chandkheda"
]

AREA_COORDINATES_FANCY = {
    "Lambha": [22.9238, 72.5843],
    "Dehgam": [23.1670, 72.8120],
    "Patan": [23.8493, 72.1266],
    "Palanpur": [24.1724, 72.4346],
    "Unjha": [23.8043, 72.3942],
    "Visnagar": [23.6961, 72.5484],
    "Mehsana": [23.5880, 72.3693],
    "Kalol": [23.2393, 72.4962],
    "Chhatral": [23.2800, 72.4500],
    "Kadi": [23.3000, 72.3300],
    "Himmatnagar": [23.5979, 72.9698],
    "Gandhinagar": [23.2156, 72.6369],
    "Nadiad": [22.6916, 72.8634],
    "Anand": [22.5645, 72.9289],
    "Bakrol": [22.5480, 72.9350],
    "Vadtal": [22.5920, 72.8880],
    "Vadodara": [22.3072, 73.1812],
    "Surat": [21.1702, 72.8311],
    "Rajkot": [22.3039, 70.8022],
    "Kheda": [22.7500, 72.6800],
    "Sanand": [22.9910, 72.3810],
    "Dholka": [22.7200, 72.4700],
    "Bavla": [22.8300, 72.3600],
    "Aslali": [22.9210, 72.6010],
    "Bareja": [22.8850, 72.6050],
    "Changodar": [22.9230, 72.4410],
    "Moraiya": [22.9150, 72.4350],
    "Nava Vadaj": [23.0640, 72.5690],
    "Vadaj": [23.0640, 72.5690],
    "Jay Hind": [22.9920, 72.5980],
    "Arbuda Nagar": [23.0250, 72.6630],
    "Haridarshan": [23.0450, 72.6680],
    "Hathijan": [22.9280, 72.6390],
    "Vivekanand Nagar": [22.9280, 72.6390],
    "Saijpur Bogha": [23.0640, 72.6280],
    "Saijpur": [23.0640, 72.6280],
    "Jivraj Park": [23.0010, 72.5410],
    "South Bopal": [23.0300, 72.4640],
    "Bopal": [23.0300, 72.4640],
    "Ghatlodiya": [23.0682, 72.5358],
    "Gordhanwadi": [22.9980, 72.5920],
    "Maniyasa": [22.9976, 72.6009],
    "Laxminarayan": [22.9554, 72.6240],
    "Jashodanagar": [22.9850, 72.6250],
    "Jashoda Nagar": [22.9850, 72.6250],
    "Bhadwat Nagar": [22.9910, 72.6080],
    "Prahlad Nagar": [23.0125, 72.5118],
    "Prahladnagar": [23.0125, 72.5118],
    "Prerna Tirth": [23.0300, 72.5176],
    "Satelite": [23.0300, 72.5176],
    "Vastral": [23.0041, 72.6617],
    "Maninagar": [22.9976, 72.6009],
    "New Maninagar": [22.9850, 72.6150],
    "Khokhra": [22.9983, 72.6167],
    "Isanpur": [22.9731, 72.5976],
    "Amraiwadi": [23.0039, 72.6288],
    "Ghodasar": [22.9815, 72.6094],
    "Vatva": [22.9554, 72.6240],
    "New Vatva": [22.9480, 72.6310],
    "Odhav": [23.0232, 72.6698],
    "Hatkeshwar": [23.0012, 72.6225],
    "CTM": [22.9908, 72.6321],
    "Nikol": [23.0483, 72.6717],
    "Ramol": [22.9840, 72.6582],
    "Narol": [22.9634, 72.5891],
    "Shahwadi": [22.9570, 72.5780],
    "Motipura": [22.9610, 72.5820],
    "Sureliya": [23.0010, 72.6510],
    "Khodiyar Nagar": [23.0390, 72.6350],
    "Rajendra Park": [23.0210, 72.6610],
    "Aman Nagar": [23.0240, 72.6650],
    "Saheed Circle": [23.0490, 72.6730],
    "Bapunagar": [23.0371, 72.6231],
    "Saraspur": [23.0298, 72.6080],
    "Asarwa": [23.0494, 72.6033],
    "Shahibaug": [23.0560, 72.5925],
    "Naroda": [23.0725, 72.6656],
    "Rakhial": [23.0180, 72.6210],
    "Sarangpur": [23.0215, 72.5990],
    "Kalupur": [23.0260, 72.5950],
    "Astodia": [23.0170, 72.5910],
    "Raipur": [23.0185, 72.5940],
    "Lal Darwaja": [23.0240, 72.5810],
    "Geeta Mandir": [23.0110, 72.5880],
    "Shahpur": [23.0350, 72.5780],
    "Dani Limda": [22.9950, 72.5810],
    "Navrangpura": [23.0366, 72.5611],
    "Satellite": [23.0300, 72.5176],
    "Vastrapur": [23.0350, 72.5293],
    "Bodakdev": [23.0410, 72.5115],
    "Thaltej": [23.0500, 72.5070],
    "Sola": [23.0680, 72.5180],
    "Gota": [23.0970, 72.5310],
    "Ghatlodia": [23.0682, 72.5358],
    "Naranpura": [23.0520, 72.5530],
    "Paldi": [23.0120, 72.5620],
    "Vasna": [22.9980, 72.5520],
    "Ranip": [23.0800, 72.5710],
    "Sabarmati": [23.0845, 72.5802],
    "Chandkheda": [23.1114, 72.5835]
}


@fancy.route("/fancy-customers")
def fancy_customers():

    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    search = request.args.get("search", "").strip()

    query = {}

    if search:
        query = {
            "$or": [
                {"name": {"$regex": search, "$options": "i"}},
                {"mobile": {"$regex": search, "$options": "i"}},
                {"mobiles.number": {"$regex": search, "$options": "i"}},
                {"school": {"$regex": search, "$options": "i"}},
                {"address": {"$regex": search, "$options": "i"}},
                {"addresses.text": {"$regex": search, "$options": "i"}}
            ]
        }

    all_customers = list(fcustomers.find().sort("updated_at", -1))

    # Dynamic Custom Localities Merge
    from website.general.db import custom_localities
    active_localities = list(KNOWN_LOCALITIES_FANCY)
    active_coords = dict(AREA_COORDINATES_FANCY)
    try:
        for cloc in custom_localities.find():
            cname = cloc.get("name")
            clat = cloc.get("lat")
            clng = cloc.get("lng")
            if cname and clat is not None and clng is not None:
                if cname not in active_localities:
                    active_localities.insert(0, cname)
                active_coords[cname] = [float(clat), float(clng)]
    except Exception:
        pass

    # Area Strength Analytics & Verified Locality Mapping
    from website.general.utils import resolve_customer_locality

    area_counts = {}
    total_with_addr = 0
    unmapped_count = 0

    for c in all_customers:
        matched_loc = resolve_customer_locality(c, active_localities)
        if matched_loc:
            c["mapped_locality"] = matched_loc
            area_counts[matched_loc] = area_counts.get(matched_loc, 0) + 1
            total_with_addr += 1
        else:
            c["mapped_locality"] = ""
            unmapped_count += 1

    sorted_areas = sorted(area_counts.items(), key=lambda x: x[1], reverse=True)
    top_areas = []
    map_localities = []

    for loc, count in sorted_areas:
        pct = round((count / max(total_with_addr, 1)) * 100, 1)
        item = {"area": loc, "count": count, "percentage": pct}
        if len(top_areas) < 5:
            top_areas.append(item)
        if loc in active_coords:
            item_map = dict(item)
            item_map["lat"] = active_coords[loc][0]
            item_map["lng"] = active_coords[loc][1]
            map_localities.append(item_map)

    from website.general.geo_ai import enrich_customers_with_geo
    customer_pins, map_localities, geo_stats = enrich_customers_with_geo(all_customers, active_coords, system="fancy")
    total_with_addr = geo_stats["total_mapped"]
    unmapped_count = geo_stats["unmapped"]
    top_areas = [{"area": m["area"], "count": m["count"], "percentage": m["percentage"]} for m in map_localities[:5]]

    from website.general.customer_insights import compute_fancy_customer_insights
    from website.general.db import db as _main_db
    try:
        insights = compute_fancy_customer_insights(_main_db, all_customers)
    except Exception as _ins_err:
        print(f"[FANCY INSIGHTS NOTICE] {_ins_err}", flush=True)
        insights = None

    id_to_loc = {str(c["_id"]): c.get("mapped_locality", "") for c in all_customers}
    id_to_geo = {str(c["_id"]): c.get("geo") for c in all_customers if c.get("geo")}
    id_to_area_geo = {str(c["_id"]): c.get("area_geo") for c in all_customers if c.get("area_geo")}
    id_to_stats = {str(c["_id"]): c.get("stats") for c in all_customers if c.get("stats")}

    if search:
        customers = list(fcustomers.find(query).sort("updated_at", -1))
        for c in customers:
            cid = str(c["_id"])
            c["mapped_locality"] = id_to_loc.get(cid, "")
            if cid in id_to_geo and not c.get("geo"):
                c["geo"] = id_to_geo[cid]
            elif cid in id_to_area_geo:
                c["area_geo"] = id_to_area_geo[cid]
            if cid in id_to_stats:
                c["stats"] = id_to_stats[cid]
    else:
        customers = all_customers

    return render_template(
        "fancy/fancy_customers.html",
        customers=customers,
        total_count=len(all_customers),
        total_with_addr=total_with_addr,
        unmapped_count=unmapped_count,
        top_areas=top_areas,
        map_localities=map_localities,
        area_map_data=map_localities,
        customer_pins=customer_pins,
        geo_stats=geo_stats,
        insights=insights,
        search=search
    )

@fancy.route(
    "/fancy-customer/<customer_id>",
    methods=["GET", "POST"]
)
def fancy_customer(customer_id):

    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    customer = fcustomers.find_one(
        {"_id": ObjectId(customer_id)}
    )

    if not customer:
        return "Customer Not Found"

    if request.method == "POST":
        raw_name = (request.form.get("name") or "").strip()
        if not raw_name:
            flash("Customer name cannot be empty.", "error")
            return redirect(url_for("fancy.fancy_customers"))

        raw_mobile = request.form.get("mobile", "")
        norm_mob = normalize_mobile(raw_mobile) or raw_mobile.strip()
        raw_addr = (request.form.get("address") or "").strip()

        existing_mobiles = extract_customer_mobiles(customer)
        if norm_mob and not any(m["number"] == norm_mob for m in existing_mobiles):
            for m in existing_mobiles:
                m["is_primary"] = False
            existing_mobiles.insert(0, {"number": norm_mob, "is_primary": True})
        elif norm_mob:
            for m in existing_mobiles:
                m["is_primary"] = (m["number"] == norm_mob)

        existing_addresses = extract_customer_addresses(customer)
        if raw_addr and not any(a["text"].lower() == raw_addr.lower() for a in existing_addresses):
            for a in existing_addresses:
                a["is_primary"] = False
            existing_addresses.insert(0, {"text": raw_addr, "is_primary": True})
        elif raw_addr:
            for a in existing_addresses:
                a["is_primary"] = (a["text"].lower() == raw_addr.lower())

        fcustomers.update_one(
            {"_id": ObjectId(customer_id)},
            {
                "$set": {
                    "name": raw_name,
                    "mobile": norm_mob,
                    "mobiles": existing_mobiles,
                    "school": (request.form.get("school") or "").strip(),
                    "address": raw_addr,
                    "addresses": existing_addresses,
                    "updated_at": datetime.utcnow()
                }
            }
        )

        flash("Customer Updated", "success")

        return redirect(
            url_for("fancy.fancy_customers")
        )

    return redirect(
        url_for("fancy.fancy_customers", search=customer.get("mobile", ""))
    )

@fancy.route(
    "/fancy-customer/delete/<customer_id>",
    methods=["POST"]
)
def delete_fancy_customer(customer_id):

    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    fcustomers.delete_one(
        {"_id": ObjectId(customer_id)}
    )

    flash("Customer Deleted", "success")

    return redirect(
        url_for("fancy.fancy_customers")
    )


# ------------------ FANCY ACTION LOGS ------------------
def log_fancy_action(name, mobile, action, details):
    from website.general.utils import get_ist_now
    selected_cycle = get_selected_cycle()
    if not selected_cycle:
        return

    collection_name = selected_cycle.get("collection_name")
    if not collection_name:
        return

    logs_col = db[f"{collection_name}_logs"]
    now = get_ist_now()

    log_entry = {
        "name": name or "",
        "mobile": mobile or "",
        "action": action,
        "details": details,
        "date_stamp": now.strftime("%d-%m-%Y"),
        "time_stamp": now.strftime("%H:%M:%S"),
        "timestamp": now
    }

    try:
        logs_col.insert_one(log_entry)
    except Exception:
        pass


@fancy.route("/fancy_logs")
def fancy_logs():
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    from website.general.utils import format_log_timestamp
    selected_cycle = get_selected_cycle()
    logs = []
    if selected_cycle:
        collection_name = selected_cycle.get("collection_name")
        if collection_name:
            logs_col = db[f"{collection_name}_logs"]
            raw_logs = list(logs_col.find().sort("timestamp", -1))
            for log in raw_logs:
                d_str, t_str, sort_ts = format_log_timestamp(
                    log.get("timestamp"),
                    log.get("date_stamp", ""),
                    log.get("time_stamp", "")
                )
                log["date_stamp"] = d_str
                log["time_stamp"] = t_str
                log["sort_ts"] = sort_ts
                logs.append(log)

    return render_template(
        "fancy/fancy_logs.html",
        logs=logs,
        selected_cycle=selected_cycle
    )


@fancy.route("/fancy_logs/api")
def fancy_logs_api():
    if not session.get('logged_in'):
        return jsonify({"success": False, "message": "Unauthorized"}), 401

    from website.general.utils import format_log_timestamp
    selected_cycle = get_selected_cycle()
    logs_data = []
    if selected_cycle:
        collection_name = selected_cycle.get("collection_name")
        if collection_name:
            logs_col = db[f"{collection_name}_logs"]
            raw_logs = list(logs_col.find().sort("timestamp", -1))
            for log in raw_logs:
                d_str, t_str, sort_ts = format_log_timestamp(
                    log.get("timestamp"),
                    log.get("date_stamp", ""),
                    log.get("time_stamp", "")
                )
                logs_data.append({
                    "id": str(log.get("_id", "")),
                    "name": log.get("name", "") or "—",
                    "mobile": log.get("mobile", "") or "—",
                    "action": log.get("action", ""),
                    "details": log.get("details", ""),
                    "date_stamp": d_str,
                    "time_stamp": t_str,
                    "sort_ts": sort_ts
                })

    return jsonify({"success": True, "logs": logs_data, "cycle_name": selected_cycle.get("name") if selected_cycle else ""})



@fancy.route("/fancy_logs/clear", methods=["POST"])
def clear_fancy_logs():
    if not session.get('logged_in'):
        return jsonify({"success": False, "message": "Unauthorized"}), 401

    data = request.json or request.form
    password = data.get("password", "").strip()

    if password != ADMIN_PASS:
        return jsonify({"success": False, "message": "❌ Authentication failed: Invalid Admin Password!"}), 400

    selected_cycle = get_selected_cycle()
    if not selected_cycle:
        return jsonify({"success": False, "message": "No Fancy cycle selected."}), 400

    collection_name = selected_cycle.get("collection_name")
    if not collection_name:
        return jsonify({"success": False, "message": "Invalid cycle collection."}), 400

    logs_col = db[f"{collection_name}_logs"]
    logs_col.delete_many({})

    try:
        log_fancy_action("Admin", "", "clear_logs", f"Cleared all action logs for Fancy cycle '{selected_cycle.get('name')}'.")
    except Exception:
        pass

    return jsonify({"success": True, "message": "✅ All Fancy action logs cleared successfully!"})


# ------------------ FANCY SCHOOLS DIRECTORY & INTELLIGENCE ------------------
@fancy.route("/fancy-schools")
def fancy_schools():
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    search = request.args.get("search", "").strip()

    all_schools = list(fschools.find().sort("name", 1))

    # Dynamic Custom Localities Merge
    from website.general.db import custom_localities
    active_localities = list(KNOWN_LOCALITIES_FANCY)
    active_coords = dict(AREA_COORDINATES_FANCY)
    try:
        for cloc in custom_localities.find():
            cname = cloc.get("name")
            clat = cloc.get("lat")
            clng = cloc.get("lng")
            if cname and clat is not None and clng is not None:
                if cname not in active_localities:
                    active_localities.insert(0, cname)
                active_coords[cname] = [float(clat), float(clng)]
    except Exception:
        pass

    # Pre-resolve customer localities so schools inherit majority student locality
    from website.general.utils import resolve_customer_locality
    all_cust_lite = list(fcustomers.find({}, {"mobile": 1, "mobiles": 1, "address": 1, "addresses": 1, "locality": 1}))
    for c in all_cust_lite:
        c["mapped_locality"] = resolve_customer_locality(c, active_localities) or ""

    # Pre-resolve school's own explicit locality from its address/locality field
    for s in all_schools:
        matched_loc = resolve_customer_locality(s, active_localities)
        if matched_loc:
            s["mapped_locality"] = matched_loc
        else:
            s["mapped_locality"] = ""

    # Cross-join customer insights so /fancy-schools shows area demand, walk-in upside & targeting
    from website.general.customer_insights import compute_fancy_customer_insights
    try:
        cust_insights = compute_fancy_customer_insights(db, all_cust_lite)
    except Exception as _ci_err:
        print(f"[FANCY SCHOOLS CUST INSIGHTS NOTICE] {_ci_err}", flush=True)
        cust_insights = None

    # Compute rich school stats, count-integrity area coverage & targeting scores
    from website.general.school_insights import compute_fancy_school_insights
    try:
        school_insights = compute_fancy_school_insights(
            db,
            all_schools,
            customers=all_cust_lite,
            customer_insights=cust_insights,
        )
    except Exception as _sch_err:
        print(f"[FANCY SCHOOLS INSIGHTS NOTICE] {_sch_err}", flush=True)
        school_insights = None

    area_intel_list = (school_insights.get("target_areas") or []) if school_insights else []
    area_intel_map = {a["locality"].lower(): a for a in area_intel_list if a.get("locality")}

    # Geo enrichment (saved exact pins + locality area bubbles)
    from website.general.geo_ai import enrich_schools_with_geo
    school_pins, map_localities, geo_stats = enrich_schools_with_geo(all_schools, active_coords)
    for ml in map_localities:
        ai = area_intel_map.get((ml.get("area") or "").lower())
        if ai:
            ml["primary_schools"] = ai.get("primary_schools", 0)
            ml["primary_active_cycle"] = ai.get("primary_active_cycle", 0)
            ml["primary_dormant"] = ai.get("primary_dormant", 0)
            ml["primary_untouched"] = ai.get("primary_untouched", 0)
            ml["footprint_schools"] = ai.get("footprint_schools", 0)
            ml["target_score"] = ai.get("target_score", 0)
            ml["target_action"] = ai.get("target_action", "")
            ml["cust_total"] = ai.get("cust_total", 0)
            ml["school_capture_pct"] = ai.get("school_capture_pct", 0)
    top_areas = [{"area": m["area"], "count": m["count"], "percentage": m["percentage"]} for m in map_localities[:5]]

    # Sort schools by revenue desc, bookings desc, name asc
    all_schools.sort(
        key=lambda s: (
            -((s.get("stats") or {}).get("spend") or 0),
            -((s.get("stats") or {}).get("bookings") or 0),
            (s.get("name") or "").lower(),
        )
    )

    if search:
        sl = search.lower()
        schools_filtered = [
            s for s in all_schools
            if sl in (s.get("name") or "").lower()
            or sl in (s.get("school_type") or "").lower()
            or sl in (s.get("board") or "").lower()
            or sl in (s.get("contact_name") or "").lower()
            or sl in (s.get("contact_phone") or "").lower()
            or sl in (s.get("address") or "").lower()
            or sl in (s.get("mapped_locality") or s.get("locality") or "").lower()
            or any(sl in str(al).lower() for al in (s.get("aliases") or []))
        ]
    else:
        schools_filtered = all_schools

    return render_template(
        "fancy/fancy_schools.html",
        schools=schools_filtered,
        total_count=len(all_schools),
        total_with_addr=geo_stats["total_mapped"],
        unmapped_count=geo_stats["unmapped"],
        top_areas=top_areas,
        map_localities=map_localities,
        school_pins=school_pins,
        geo_stats=geo_stats,
        school_insights=school_insights,
        area_intel_map=area_intel_map,
        known_localities=sorted(active_localities),
        search=search,
    )


@fancy.route("/fancy-school/add", methods=["POST"])
def add_fancy_school():
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    from website.general.school_manager import normalize_school_display, normalize_school_key, _merge_aliases
    raw_name = (request.form.get("name") or "").strip()
    if not raw_name:
        flash("School name cannot be empty.", "error")
        return redirect(url_for("fancy.fancy_schools"))

    canon, is_valid = normalize_school_display(raw_name)
    display_name = canon if is_valid else raw_name
    key = normalize_school_key(display_name) or re.sub(r"[^a-z0-9]+", "", display_name.lower())

    existing = fschools.find_one({"$or": [{"canonical_key": key}, {"name": {"$regex": f"^{re.escape(display_name)}$", "$options": "i"}}]})
    if existing:
        flash(f"School '{existing.get('name')}' already exists.", "error")
        return redirect(url_for("fancy.fancy_schools", search=existing.get("name", "")))

    raw_aliases = [a.strip() for a in (request.form.get("aliases") or "").split(",") if a.strip()]
    aliases = _merge_aliases([], raw_aliases + ([raw_name] if raw_name != display_name else []), display_name)
    now = datetime.utcnow()

    fschools.insert_one({
        "canonical_key": key,
        "name": display_name,
        "aliases": aliases,
        "school_type": (request.form.get("school_type") or "").strip(),
        "board": (request.form.get("board") or "").strip(),
        "contact_name": (request.form.get("contact_name") or "").strip(),
        "contact_phone": normalize_mobile(request.form.get("contact_phone") or "") or (request.form.get("contact_phone") or "").strip(),
        "email": (request.form.get("email") or "").strip(),
        "address": (request.form.get("address") or "").strip(),
        "locality": (request.form.get("locality") or "").strip(),
        "notes": (request.form.get("notes") or "").strip(),
        "created_at": now,
        "updated_at": now,
    })

    try:
        db.School_Master.update_one({"name": display_name}, {"$setOnInsert": {"name": display_name}}, upsert=True)
        invalidate_schools_cache(db)
    except Exception:
        pass

    flash(f"School '{display_name}' added.", "success")
    return redirect(url_for("fancy.fancy_schools"))


@fancy.route("/fancy-school/<school_id>", methods=["POST"])
def update_fancy_school(school_id):
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    if not ObjectId.is_valid(school_id):
        flash("Invalid school ID.", "error")
        return redirect(url_for("fancy.fancy_schools"))

    school = fschools.find_one({"_id": ObjectId(school_id)})
    if not school:
        flash("School not found.", "error")
        return redirect(url_for("fancy.fancy_schools"))

    raw_name = (request.form.get("name") or "").strip()
    if not raw_name:
        flash("School name cannot be empty.", "error")
        return redirect(url_for("fancy.fancy_schools"))

    from website.general.school_manager import normalize_school_key, _merge_aliases
    old_name = (school.get("name") or "").strip()
    raw_aliases = [a.strip() for a in (request.form.get("aliases") or "").split(",") if a.strip()]
    extra = [old_name] if old_name and old_name.lower() != raw_name.lower() else []
    merged_aliases = _merge_aliases(raw_aliases, extra, raw_name)
    new_key = normalize_school_key(raw_name) or re.sub(r"[^a-z0-9]+", "", raw_name.lower())

    fschools.update_one(
        {"_id": ObjectId(school_id)},
        {
            "$set": {
                "canonical_key": new_key,
                "name": raw_name,
                "aliases": merged_aliases,
                "school_type": (request.form.get("school_type") or "").strip(),
                "board": (request.form.get("board") or "").strip(),
                "contact_name": (request.form.get("contact_name") or "").strip(),
                "contact_phone": normalize_mobile(request.form.get("contact_phone") or "") or (request.form.get("contact_phone") or "").strip(),
                "email": (request.form.get("email") or "").strip(),
                "address": (request.form.get("address") or "").strip(),
                "locality": (request.form.get("locality") or "").strip(),
                "notes": (request.form.get("notes") or "").strip(),
                "updated_at": datetime.utcnow(),
            }
        },
    )

    try:
        db.School_Master.update_one({"name": raw_name}, {"$setOnInsert": {"name": raw_name}}, upsert=True)
        invalidate_schools_cache(db)
    except Exception:
        pass

    flash(f"School '{raw_name}' updated.", "success")
    return redirect(url_for("fancy.fancy_schools"))


@fancy.route("/fancy-school/delete/<school_id>", methods=["POST"])
def delete_fancy_school(school_id):
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))

    if ObjectId.is_valid(school_id):
        fschools.delete_one({"_id": ObjectId(school_id)})
        invalidate_schools_cache(db)
        flash("School Deleted", "success")
    return redirect(url_for("fancy.fancy_schools"))


@fancy.route("/api/schools/<school_id>/bookings", methods=["GET"])
def api_school_bookings(school_id):
    if not session.get('logged_in'):
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    if not ObjectId.is_valid(school_id):
        return jsonify({"success": False, "error": "Invalid school ID"}), 400

    school = fschools.find_one({"_id": ObjectId(school_id)})
    if not school:
        return jsonify({"success": False, "error": "School not found"}), 404

    from website.general.school_insights import _build_school_lookup, _match_school_idx
    from website.general.customer_insights import _to_float, _parse_date, _extract_fancy_items, _fmt_dmy, _extract_customer_mobiles, _extract_booking_mobiles, _pct
    from website.general.utils import resolve_customer_locality
    key_to_sidx, alias_to_sidx = _build_school_lookup([school])

    # Build mobile -> locality lookup so the quick-view shows exact student area spread
    active_locs = list(KNOWN_LOCALITIES_FANCY)
    try:
        for cloc in db["Custom_Localities"].find({}, {"name": 1}):
            cname = cloc.get("name")
            if cname and cname not in active_locs:
                active_locs.insert(0, cname)
    except Exception:
        pass
    mob_to_loc = {}
    for cdoc in fcustomers.find({}, {"mobile": 1, "mobiles": 1, "address": 1, "addresses": 1, "locality": 1}):
        cloc = resolve_customer_locality(cdoc, active_locs) or ""
        if cloc:
            for cm in _extract_customer_mobiles(cdoc):
                mob_to_loc.setdefault(cm, cloc)

    bookings_out = []
    cat_counts = Counter()
    area_counts = Counter()
    area_revs = {}
    cycle_summary = {}
    unique_mobiles = set()
    total_rev = 0.0
    total_items = 0

    for cyc in get_all_cycles():
        cname = cyc.get("name") or cyc.get("collection_name")
        col_name = cyc.get("collection_name")
        if not col_name:
            continue
        cy_b = 0
        cy_rev = 0.0
        for doc in db[col_name].find():
            if _match_school_idx(doc.get("school"), key_to_sidx, alias_to_sidx) != 0:
                continue
            amt = _to_float(doc.get("total_price")) or _to_float(doc.get("price"))
            dt = _parse_date(doc.get("start_date")) or _parse_date(doc.get("timestamp"))
            items_list, qty = _extract_fancy_items(doc)
            for cat, dress, q, _ in items_list:
                cat_counts[cat] += q
            mob = normalize_mobile(doc.get("mobile"))
            st_loc = ""
            for bm in _extract_booking_mobiles(doc):
                if bm in mob_to_loc:
                    st_loc = mob_to_loc[bm]
                    break
            bk_area = st_loc or (school.get("locality") or "").strip() or "Unmapped / Other"
            area_counts[bk_area] += 1
            area_revs[bk_area] = area_revs.get(bk_area, 0.0) + amt
            if mob:
                unique_mobiles.add(mob)
            total_rev += amt
            total_items += qty
            cy_b += 1
            cy_rev += amt
            costume_lbl = ", ".join(
                f"{d or c}" + (f" ×{q}" if q > 1 else "")
                for c, d, q, _ in items_list[:3]
            )
            if len(items_list) > 3:
                costume_lbl += f" +{len(items_list) - 3}"
            bookings_out.append({
                "name": doc.get("name") or "—",
                "mobile": mob or str(doc.get("mobile") or ""),
                "area": bk_area,
                "date": _fmt_dmy(dt),
                "sort_ts": dt.timestamp() if dt else 0,
                "costume": costume_lbl or str(doc.get("costume") or "—"),
                "qty": qty,
                "amount": round(amt, 0),
                "cycle": cname,
            })
        if cy_b > 0:
            cycle_summary[cname] = {"cycle": cname, "bookings": cy_b, "revenue": round(cy_rev, 0)}

    bookings_out.sort(key=lambda x: x["sort_ts"], reverse=True)
    area_breakdown = [
        {
            "area": ar,
            "bookings": cnt,
            "revenue": round(area_revs.get(ar, 0.0), 0),
            "share_pct": _pct(cnt, len(bookings_out)),
        }
        for ar, cnt in area_counts.most_common(12)
    ]
    mapped_areas = [a for a in area_breakdown if a["area"] != "Unmapped / Other"]
    explicit_loc = (school.get("locality") or "").strip()
    loc_status = "verified" if explicit_loc else ("multi_area_ambiguous" if len(mapped_areas) >= 2 else ("inferred_single" if len(mapped_areas) == 1 else "unknown"))

    geo_obj = school.get("geo") if isinstance(school.get("geo"), dict) else None
    safe_geo = None
    if geo_obj and geo_obj.get("lat") is not None and geo_obj.get("lng") is not None:
        safe_geo = {
            "lat": float(geo_obj["lat"]),
            "lng": float(geo_obj["lng"]),
            "precision": geo_obj.get("precision") or "area",
            "source": geo_obj.get("source") or "",
            "pincode": geo_obj.get("pincode") or "",
        }

    return jsonify({
        "success": True,
        "school": {
            "id": str(school["_id"]),
            "name": school.get("name") or "",
            "school_type": school.get("school_type") or "",
            "board": school.get("board") or "",
            "contact_name": school.get("contact_name") or "",
            "contact_phone": school.get("contact_phone") or "",
            "email": school.get("email") or "",
            "locality": explicit_loc,
            "address": school.get("address") or "",
            "aliases": list(school.get("aliases") or []),
            "notes": school.get("notes") or "",
            "sources": list(school.get("sources") or []),
            "is_csv_prospect": bool(school.get("is_csv_prospect")),
            "outside_ahmedabad": bool(school.get("outside_ahmedabad")),
            "geo": safe_geo,
            "location_status": loc_status,
            "mapped_areas_count": len(mapped_areas),
        },
        "stats": {
            "bookings": len(bookings_out),
            "students": len(unique_mobiles),
            "items": total_items,
            "revenue": round(total_rev, 0),
            "avg_spend": round(total_rev / max(len(bookings_out), 1), 0) if bookings_out else 0,
        },
        "area_breakdown": area_breakdown,
        "top_categories": [{"name": k, "qty": v} for k, v in cat_counts.most_common(6)],
        "cycles": list(cycle_summary.values()),
        "bookings": bookings_out[:50],
    })


@fancy.route("/api/schools/import-csv", methods=["POST"])
def api_import_schools_csv():
    if not session.get('logged_in'):
        return jsonify({"success": False, "error": "Unauthorized"}), 401

    import csv
    import io
    from website.general.school_manager import import_schools_from_csv_rows, import_preschools_csv_file

    active_localities = list(KNOWN_LOCALITIES_FANCY)
    try:
        for cloc in db["Custom_Localities"].find({}, {"name": 1}):
            cname = cloc.get("name")
            if cname and cname not in active_localities:
                active_localities.insert(0, cname)
    except Exception:
        pass

    uploaded = request.files.get("file")
    if uploaded and uploaded.filename:
        try:
            raw_bytes = uploaded.read()
            text = raw_bytes.decode("utf-8-sig", errors="replace")
            rows = list(csv.DictReader(io.StringIO(text)))
            if not rows:
                return jsonify({"success": False, "empty_file": True, "error": "The uploaded CSV has headers only and 0 school rows."}), 400
            stats = import_schools_from_csv_rows(
                db,
                rows,
                source_label=uploaded.filename[:60],
                active_localities=active_localities,
            )
            stats["file_found"] = True
            stats["empty_file"] = False
            invalidate_schools_cache(db)
            return jsonify({"success": True, "stats": stats})
        except Exception as e:
            return jsonify({"success": False, "error": f"Failed to parse CSV: {e}"}), 400

    # Fallback: read root preschools.csv
    root_csv = os.path.join(os.path.dirname(current_app.root_path), "preschools.csv")
    stats = import_preschools_csv_file(db, csv_path=root_csv, active_localities=active_localities)
    if not stats.get("file_found"):
        return jsonify({"success": False, "empty_file": True, "error": "preschools.csv was not found in the project root folder."}), 404
    if stats.get("empty_file"):
        return jsonify({"success": False, "empty_file": True, "error": "preschools.csv currently has only the header row ('Name,Address') and 0 school rows."}), 400
    invalidate_schools_cache(db)
    return jsonify({"success": True, "stats": stats})


@fancy.route("/api/schools/csv-template", methods=["GET"])
def api_schools_csv_template():
    if not session.get('logged_in'):
        return redirect(url_for('auth.login'))
    from flask import Response
    header = "Name,Address,Locality,Type,Board,Contact Person,Phone,Email,Notes\n"
    sample = "Example Kids Preschool,Near Maninagar Cross Road Ahmedabad,Maninagar,Preschool,CBSE,Mrs. Patel,9876543210,info@examplekids.com,New outreach lead\n"
    return Response(
        header + sample,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=preschools_template.csv"},
    )