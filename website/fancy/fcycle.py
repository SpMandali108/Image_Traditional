from datetime import datetime
from flask import session, g, has_request_context
from bson import ObjectId

from website.general.db import db

fancy_cycles = db["fancy_cycles"]


def _clear_cycle_request_cache():
    if has_request_context():
        for key in ("_fancy_active_cycle", "_fancy_selected_cycle", "_fancy_all_cycles", "_fancy_cycles_by_id"):
            g.pop(key, None)


def format_cycle_date(date_value):
    """
    Convert any supported date format to DD-MM-YYYY
    """

    if date_value is None:
        return "-"

    if isinstance(date_value, datetime):
        return date_value.strftime("%d-%m-%Y")

    formats = [
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%d-%m-%y",
        "%d/%m/%Y",
        "%d-%m-%Y"
    ]

    for fmt in formats:
        try:
            return datetime.strptime(
                str(date_value),
                fmt
            ).strftime("%d-%m-%Y")
        except:
            continue

    return str(date_value)


def get_active_cycle():
    """
    Returns active cycle (cached per request via flask.g).
    """
    if has_request_context() and hasattr(g, "_fancy_active_cycle"):
        return g._fancy_active_cycle

    cycle = fancy_cycles.find_one(
        {"status": "active"}
    )
    if has_request_context():
        g._fancy_active_cycle = cycle
    return cycle


def get_cycle_by_id(cycle_id):
    """
    Returns cycle by ObjectId (cached per request via flask.g).
    """
    cid = str(cycle_id)
    if has_request_context():
        cache = getattr(g, "_fancy_cycles_by_id", None)
        if cache is None:
            cache = {}
            g._fancy_cycles_by_id = cache
        if cid in cache:
            return cache[cid]

    cycle = fancy_cycles.find_one(
        {"_id": ObjectId(cycle_id)}
    )
    if has_request_context():
        g._fancy_cycles_by_id[cid] = cycle
    return cycle


def create_cycle(name, collection_name):
    """
    Creates new cycle
    """

    active_cycle = get_active_cycle()

    if active_cycle:
        raise Exception(
            f"Active cycle already exists: {active_cycle['name']}"
        )

    cycle = {
        "name": name,
        "collection_name": collection_name,
        "start_date": datetime.now().strftime("%d-%m-%y"),
        "end_date": None,
        "status": "active",
        "created_at": datetime.utcnow()
    }

    result = fancy_cycles.insert_one(cycle)
    _clear_cycle_request_cache()

    try:
        from website.general.customer_manager import sync_all_fancy_customers
        sync_all_fancy_customers(db)
    except Exception:
        pass

    return result.inserted_id


def end_cycle(cycle_id=None):
    """
    Ends cycle
    """

    cycle = (
        get_cycle_by_id(cycle_id)
        if cycle_id
        else get_active_cycle()
    )

    if not cycle:
        return False

    fancy_cycles.update_one(
        {"_id": cycle["_id"]},
        {
            "$set": {
                "status": "closed",
                "end_date": datetime.now().strftime("%d-%m-%y"),
                "closed_at": datetime.utcnow()
            }
        }
    )
    _clear_cycle_request_cache()

    return True


def reactivate_cycle(cycle_id):
    """
    Reactivates a closed cycle IF AND ONLY IF no other cycle is currently active.
    Returns (success: bool, message: str)
    """
    active_cycle = get_active_cycle()
    target_cycle = get_cycle_by_id(cycle_id)

    if not target_cycle:
        return False, "Cycle not found."

    if target_cycle.get("status") == "active":
        return False, "This cycle is already active."

    if active_cycle and str(active_cycle.get("_id")) != str(target_cycle.get("_id")):
        return False, f"Cannot reactivate: Cycle '{active_cycle.get('name')}' is currently active. Please end the active cycle first."

    fancy_cycles.update_one(
        {"_id": target_cycle["_id"]},
        {
            "$set": {"status": "active"},
            "$unset": {"end_date": "", "closed_at": ""}
        }
    )
    _clear_cycle_request_cache()
    return True, f"Cycle '{target_cycle.get('name')}' successfully reactivated!"



def get_all_cycles():
    """
    Returns all cycles (cached per request via flask.g).
    """
    if has_request_context() and hasattr(g, "_fancy_all_cycles"):
        return g._fancy_all_cycles

    cycles = list(
        fancy_cycles.find().sort(
            "created_at",
            -1
        )
    )
    if has_request_context():
        g._fancy_all_cycles = cycles
    return cycles


def set_selected_cycle(cycle_id):
    """
    Stores selected cycle
    """

    session["fancy_cycle_id"] = str(cycle_id)
    _clear_cycle_request_cache()


def get_selected_cycle():
    """
    Returns selected cycle (cached per request via flask.g).
    """
    if has_request_context() and hasattr(g, "_fancy_selected_cycle"):
        return g._fancy_selected_cycle

    cycle_id = session.get(
        "fancy_cycle_id"
    )

    cycle = None
    if cycle_id:
        cycle = get_cycle_by_id(
            cycle_id
        )

    if not cycle:
        cycle = get_active_cycle()

    if has_request_context():
        g._fancy_selected_cycle = cycle
    return cycle


def get_selected_cycle_id():
    """
    Returns selected cycle id
    """

    cycle = get_selected_cycle()

    if not cycle:
        return None

    return str(cycle["_id"])


def get_active_collection():
    """
    Returns Mongo collection
    for active cycle
    """

    cycle = get_active_cycle()

    if not cycle:
        raise Exception(
            "No active cycle found"
        )

    return db[
        cycle["collection_name"]
    ]


def get_selected_collection():
    """
    Returns Mongo collection
    for selected cycle
    """

    cycle = get_selected_cycle()

    if not cycle:
        raise Exception(
            "No cycle selected"
        )

    return db[
        cycle["collection_name"]
    ]

def is_selected_cycle_locked():

    cycle = get_selected_cycle()

    if not cycle:
        return True

    if cycle.get("status") == "active":
        return False

    if cycle.get("edit_override", False):
        return False

    return True