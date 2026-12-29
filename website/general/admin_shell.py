"""
Unified Admin Panel state, navigation registry, and Cycle Control context.

Persists the administrator's last used panel ('fancy' or 'navaratri') in both
Flask session (fast per-request lookup) and MongoDB `admin_preferences` (survives
logout, browser restarts, and device switches).
"""

from datetime import datetime
from flask import session, request

from website.general.db import db

PREFS_COL = db["admin_preferences"]
PREF_DOC_ID = "panel_state"
VALID_PANELS = ("fancy", "navaratri")

# Primary working page for each panel (no separate hub/directory page).
PANEL_HOME_URLS = {
    "fancy": "/fancy",
    "navaratri": "/navaratri_booking",
}

# Crisp Lucide-style inline SVG inner paths (viewBox="0 0 24 24", 1.75px stroke).
SVG_ICONS = {
    "plus_square": '<rect x="3" y="3" width="18" height="18" rx="2.5"/><path d="M12 8v8M8 12h8"/>',
    "list": '<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/>',
    "users": '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/>',
    "calendar": '<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>',
    "box": '<path d="m7.5 4.27 9 5.15M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/><path d="m3.3 7 8.7 5 8.7-5M12 22V12"/>',
    "chart": '<path d="M3 3v18h18"/><path d="m19 9-5 5-4-4-3 3"/>',
    "activity": '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
    "map_pin": '<path d="M20 10c0 6-8 12-8 12s-8-6-8-12a8 8 0 0 1 16 0Z"/><circle cx="12" cy="10" r="3"/>',
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"/><path d="m9 12 2 2 4-4"/>',
    "globe": '<circle cx="12" cy="12" r="10"/><path d="M2 12h20M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10Z"/>',
    "tag": '<path d="M12 2H2v10l9.29 9.29a2.42 2.42 0 0 0 3.42 0l6.58-6.58a2.42 2.42 0 0 0 0-3.42Z"/><circle cx="7" cy="7" r="1"/>',
    "rupee": '<path d="M6 3h12M6 8h12M6 13l8.5 8M6 13h3a4.5 4.5 0 0 0 0-9"/>',
    "layers": '<path d="m12 2 10 5-10 5L2 7Z"/><path d="m2 17 10 5 10-5M2 12l10 5 10-5"/>',
    "sparkles": '<path d="M12 3 14.2 8.8 20 11l-5.8 2.2L12 19l-2.2-5.8L4 11l5.8-2.2Z"/><path d="M19 3v4M17 5h4"/>',
    "flame": '<path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.07-2.14-.22-4.05 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.15.43-2.29 1-3a2.5 2.5 0 0 0 2.5 2.5Z"/>',
    "upload": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M17 8l-5-5-5 5M12 3v12"/>',
    "download": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3"/>',
    "logout": '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/>',
    "switch": '<path d="m16 3 4 4-4 4M20 7H4M8 21l-4-4 4-4M4 17h16"/>',
    "clipboard": '<rect width="8" height="4" x="8" y="2" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/>',
    "sliders": '<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="2" y1="14" x2="6" y2="14"/><line x1="10" y1="8" x2="14" y2="8"/><line x1="18" y1="16" x2="22" y2="16"/>',
    "x": '<path d="M18 6 6 18M6 6l12 12"/>',
}

FANCY_PATHS = (
    "/fancy_admin",
    "/fancy_listing",
    "/fancy-customers",
    "/fancy_customers",
    "/fancy-schools",
    "/fancy_schools",
    "/fancy-school",
    "/fancy_profile",
    "/fancy_calendar",
    "/fancy_inventory",
    "/fancy_dashboard",
    "/fancy_logs",
    "/fancy_customer",
    "/fancy_cycles",
)

NAVARATRI_PATHS = (
    "/navaratri_admin",
    "/navaratri_booking",
    "/navaratri-booking",
    "/navaratri_products",
    "/navaratri/admin/products",
    "/navaratri_admin/products",
    "/navaratri_sell",
    "/navaratri-customers",
    "/navaratri_customers",
    "/navaratri_dashboard",
    "/navaratri_logs",
    "/navaratri_cycles",
    "/calendar",
    "/Storage",
    "/storage",
    "/book",
    "/listing",
    "/modify",
    "/delete",
    "/profile",
    "/profile_admin",
    "/check",
    "/available",
    "/pay_remaining",
    "/total",
    "/dashboard_listing",
)

SHARED_ADMIN_PATHS = (
    "/admin",
    "/address_manager",
    "/admin/data-review",
    "/admin/home",
    "/admin/switch-panel",
)

EXCLUDED_SIDEBAR_PREFIXES = (
    "/api/",
    "/static/",
    "/login",
    "/logout",
    "/catalogue",
    "/fancy_bill",
    "/fancy_pdf",
    "/download_bill",
    "/generate_bill",
    "/bill",
    "/export",
    "/print",
    "/robots.txt",
    "/sitemap",
    "/download_apk",
    "/QR",
    "/qr",
    "/fancy_logs/api",
    "/navaratri_logs/api",
)


def _normalize_panel(value):
    if not value:
        return None
    v = str(value).strip().lower()
    return v if v in VALID_PANELS else None


def get_panel_home_url(panel):
    norm = _normalize_panel(panel) or "fancy"
    return PANEL_HOME_URLS[norm]


def get_last_panel(default="fancy"):
    """Return the last used admin panel ('fancy' or 'navaratri')."""
    sess_val = _normalize_panel(session.get("last_panel"))
    if sess_val:
        return sess_val

    try:
        doc = PREFS_COL.find_one({"_id": PREF_DOC_ID}, {"last_panel": 1})
        db_val = _normalize_panel(doc.get("last_panel") if doc else None)
        if db_val:
            session["last_panel"] = db_val
            return db_val
    except Exception:
        pass

    return default if default in VALID_PANELS else "fancy"


def set_last_panel(panel):
    """Persist the active admin panel to both Flask session and MongoDB."""
    norm = _normalize_panel(panel)
    if not norm:
        return get_last_panel()

    prev = _normalize_panel(session.get("last_panel"))
    session["last_panel"] = norm

    if prev != norm:
        try:
            PREFS_COL.update_one(
                {"_id": PREF_DOC_ID},
                {"$set": {"last_panel": norm, "updated_at": datetime.utcnow()}},
                upsert=True,
            )
        except Exception:
            pass
    else:
        try:
            doc = PREFS_COL.find_one({"_id": PREF_DOC_ID}, {"last_panel": 1})
            if not doc or _normalize_panel(doc.get("last_panel")) != norm:
                PREFS_COL.update_one(
                    {"_id": PREF_DOC_ID},
                    {"$set": {"last_panel": norm, "updated_at": datetime.utcnow()}},
                    upsert=True,
                )
        except Exception:
            pass

    return norm


def detect_panel_from_path(path):
    if not path:
        return None
    p = path.split("?")[0]
    if p in ("/fancy", "/fancy/"):
        return "fancy"
    for prefix in FANCY_PATHS:
        if p == prefix or p.startswith(prefix + "/"):
            return "fancy"
    for prefix in NAVARATRI_PATHS:
        if p == prefix or p.startswith(prefix + "/"):
            return "navaratri"
    return None


def is_admin_shell_path(path):
    if not path:
        return False
    p = path.split("?")[0]
    if p in ("/", ""):
        return False
    for excl in EXCLUDED_SIDEBAR_PREFIXES:
        if p == excl or p.startswith(excl):
            return False
    if detect_panel_from_path(p) is not None:
        return True
    for shared in SHARED_ADMIN_PATHS:
        if p == shared or p.startswith(shared + "/"):
            return True
    return False


def _is_active(item_href, current_path):
    if not current_path:
        return False
    p = current_path.rstrip("/") or "/"
    h = item_href.rstrip("/") or "/"
    if h == "/fancy":
        return p == "/fancy"
    return p == h or p.startswith(h + "/")


def get_saved_sidebar_order(panel):
    """Return saved per-section href order dict for the given panel."""
    norm = _normalize_panel(panel)
    if not norm:
        return {}
    try:
        doc = PREFS_COL.find_one({"_id": PREF_DOC_ID}, {f"sidebar_order.{norm}": 1})
        raw = ((doc or {}).get("sidebar_order") or {}).get(norm)
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_sidebar_order(panel, order_map):
    """Persist per-section sidebar link order for the given panel in MongoDB."""
    norm = _normalize_panel(panel)
    if not norm or not isinstance(order_map, dict):
        return False
    clean = {}
    for sec_key, hrefs in order_map.items():
        if not isinstance(sec_key, str) or not isinstance(hrefs, list):
            continue
        k = sec_key.strip()[:40]
        clean_hrefs = [str(h).strip() for h in hrefs if isinstance(h, str) and str(h).startswith("/")]
        if k and clean_hrefs:
            clean[k] = clean_hrefs
    PREFS_COL.update_one(
        {"_id": PREF_DOC_ID},
        {"$set": {f"sidebar_order.{norm}": clean, "updated_at": datetime.utcnow()}},
        upsert=True,
    )
    return True


def reset_sidebar_order(panel):
    """Clear custom sidebar link order for the given panel."""
    norm = _normalize_panel(panel)
    if not norm:
        return False
    PREFS_COL.update_one(
        {"_id": PREF_DOC_ID},
        {"$unset": {f"sidebar_order.{norm}": ""}, "$set": {"updated_at": datetime.utcnow()}},
        upsert=True,
    )
    return True


def _apply_section_order(links, saved_hrefs):
    if not isinstance(saved_hrefs, list) or not saved_hrefs:
        return links
    rank = {h: idx for idx, h in enumerate(saved_hrefs)}
    return sorted(links, key=lambda item: (rank.get(item["href"], len(rank) + 100),))


def get_sidebar_context(current_path=None):
    if current_path is None:
        try:
            current_path = request.path
        except RuntimeError:
            current_path = "/fancy_listing"

    detected = detect_panel_from_path(current_path)
    if detected and session.get("logged_in"):
        active_panel = set_last_panel(detected)
    else:
        active_panel = get_last_panel()

    other_panel = "navaratri" if active_panel == "fancy" else "fancy"
    other_label = "Navaratri" if other_panel == "navaratri" else "Fancy Dress"

    cycles = []
    selected_cycle = None
    active_cycle = None
    selected_cycle_name = ""
    selected_cycle_status = ""
    try:
        if active_panel == "fancy":
            from website.fancy.fcycle import get_all_cycles, get_selected_cycle, get_active_cycle
            cycles = get_all_cycles() or []
            selected_cycle = get_selected_cycle()
            active_cycle = get_active_cycle()
        else:
            from website.navaratri.ncycle import get_all_cycles as get_all_nav_cycles
            from website.navaratri.ncycle import get_selected_cycle as get_selected_nav_cycle
            from website.navaratri.ncycle import get_active_cycle as get_active_nav_cycle
            cycles = get_all_nav_cycles() or []
            selected_cycle = get_selected_nav_cycle()
            active_cycle = get_active_nav_cycle()

        if selected_cycle:
            selected_cycle_name = selected_cycle.get("name") or ""
            if selected_cycle.get("status") == "active":
                selected_cycle_status = "active"
            elif selected_cycle.get("edit_override"):
                selected_cycle_status = "override"
            else:
                selected_cycle_status = "locked"
    except Exception:
        pass

    if active_panel == "fancy":
        nav_sections = [
            {
                "label": "Operations",
                "links": [
                    {"label": "New Booking", "href": "/fancy", "icon": "Icons/admin/mod_fancy.png"},
                    {"label": "Bookings", "href": "/fancy_listing", "icon": "Icons/profile/sec_history.png"},
                    {"label": "Customers", "href": "/fancy-customers", "icon": "Icons/admin/mod_customers.png"},
                    {"label": "Schools", "href": "/fancy-schools", "icon": "Icons/profile/sec_info.png"},
                    {"label": "Calendar", "href": "/fancy_calendar", "icon": "Icons/profile/kpi_bookings.png"},
                    {"label": "Inventory", "href": "/fancy_inventory", "icon": "Icons/admin/mod_inventory.png"},
                ],
            },
            {
                "label": "Analytics",
                "links": [
                    {"label": "BI Dashboard", "href": "/fancy_dashboard", "icon": "Icons/profile/kpi_avg.png"},
                    {"label": "Action Logs", "href": "/fancy_logs", "icon": "Icons/profile/sec_info.png"},
                ],
            },
        ]
    else:
        nav_sections = [
            {
                "label": "Operations",
                "links": [
                    {"label": "Bookings", "href": "/navaratri_booking", "icon": "Icons/profile/sec_info.png"},
                    {"label": "Costumes", "href": "/navaratri_products", "icon": "Icons/profile/kpi_items.png"},
                    {"label": "Add Products", "href": "/navaratri/admin/products", "icon": "Icons/admin/mod_inventory.png"},
                    {"label": "Sell POS", "href": "/navaratri_sell", "icon": "Icons/profile/kpi_spent.png"},
                    {"label": "Calendar", "href": "/calendar", "icon": "Icons/profile/kpi_bookings.png"},
                    {"label": "Customers", "href": "/navaratri-customers", "icon": "Icons/admin/mod_customers.png"},
                    {"label": "Storage", "href": "/Storage", "icon": "Icons/profile/sec_preferences.png"},
                ],
            },
            {
                "label": "Analytics",
                "links": [
                    {"label": "BI Dashboard", "href": "/navaratri_dashboard", "icon": "Icons/profile/kpi_avg.png"},
                    {"label": "Action Logs", "href": "/navaratri_logs", "icon": "Icons/profile/sec_history.png"},
                ],
            },
        ]

    nav_sections.append({
        "label": "System",
        "links": [
            {"label": "Address Resolver", "href": "/address_manager", "icon": "Icons/profile/sec_contacts.png"},
            {"label": "Data Audit", "href": "/admin/data-review", "icon": "Icons/profile/sec_preferences.png"},
            {"label": "Live Storefront", "href": "/", "icon": "Icons/profile/kpi_activity.png", "external": True},
        ],
    })

    saved_order = get_saved_sidebar_order(active_panel)
    for sec in nav_sections:
        sec_key = sec["label"]
        sec["key"] = sec_key
        if sec_key in saved_order:
            sec["links"] = _apply_section_order(sec["links"], saved_order[sec_key])
        for item in sec["links"]:
            item["active"] = (not item.get("external")) and _is_active(item["href"], current_path)

    return {
        "active_panel": active_panel,
        "panel_title": "Fancy Dress" if active_panel == "fancy" else "Navaratri",
        "panel_icon": "Icons/admin/mod_fancy.png" if active_panel == "fancy" else "Icons/admin/mod_navaratri.png",
        "panel_svg": SVG_ICONS["sparkles"] if active_panel == "fancy" else SVG_ICONS["flame"],
        "other_panel": other_panel,
        "other_label": other_label,
        "other_icon": "Icons/admin/mod_navaratri.png" if other_panel == "navaratri" else "Icons/admin/mod_fancy.png",
        "switch_url": f"/admin/switch-panel/{other_panel}",
        "switch_svg": SVG_ICONS["switch"],
        "home_url": get_panel_home_url(active_panel),
        "primary_cta_label": "New Booking" if active_panel == "fancy" else "Bookings",
        "primary_cta_url": "/fancy" if active_panel == "fancy" else "/navaratri_booking",
        "cycle_action_prefix": "/fancy_cycles" if active_panel == "fancy" else "/navaratri_cycles",
        "cycles": cycles,
        "selected_cycle": selected_cycle,
        "active_cycle": active_cycle,
        "selected_cycle_name": selected_cycle_name,
        "selected_cycle_status": selected_cycle_status,
        "nav_sections": nav_sections,
        "has_custom_order": bool(saved_order),
        "svg": SVG_ICONS,
        "show_shell": is_admin_shell_path(current_path),
    }
