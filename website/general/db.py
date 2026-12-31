import os
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv()

# ==============================================================================
# 🛡️ ENVIRONMENT-BASED DATABASE ISOLATION SYSTEM
# ==============================================================================
# The server environment MUST be determined strictly from server-side environment
# variables. Never trust client requests, parameters, headers, or cookies.

raw_app_env = os.environ.get("APP_ENV")
if not raw_app_env or not raw_app_env.strip():
    raise RuntimeError(
        "CRITICAL SERVER CONFIGURATION ERROR: 'APP_ENV' environment variable is missing or empty. "
        "It must be explicitly set to 'production' or 'testing'. "
        "Silent fallback to production is strictly forbidden to prevent test data pollution."
    )

APP_ENV = raw_app_env.strip().lower()
if APP_ENV not in ("production", "testing"):
    raise RuntimeError(
        f"CRITICAL SERVER CONFIGURATION ERROR: Unsupported APP_ENV='{raw_app_env}'. "
        "Allowed values are strictly 'production' or 'testing'. "
        "Silent fallback to production is strictly forbidden."
    )

MONGO_DB_PRODUCTION = (os.environ.get("MONGO_DB_PRODUCTION") or "Image_Traditional").strip()
MONGO_DB_TESTING = (os.environ.get("MONGO_DB_TESTING") or "Image_Traditional_Test").strip()

if APP_ENV == "production":
    SELECTED_DB_NAME = MONGO_DB_PRODUCTION
elif APP_ENV == "testing":
    SELECTED_DB_NAME = MONGO_DB_TESTING
else:
    raise RuntimeError(f"CRITICAL SERVER CONFIGURATION ERROR: Unknown APP_ENV='{APP_ENV}'")

# Centralized MongoDB connection
mongo_url = os.environ.get("MONGO_URI") or os.environ.get("client")
if not mongo_url:
    raise RuntimeError(
        "CRITICAL SERVER CONFIGURATION ERROR: Neither 'MONGO_URI' nor 'client' MongoDB connection string is set."
    )

# Centralized MongoDB connection with strict TLS CA certificate verification
import certifi


def _build_standard_uri(parsed, userinfo_prefix, srv_host, hosts, txt_params):
    """Assemble a standard mongodb:// URI from resolved SRV hosts and TXT options."""
    from urllib.parse import parse_qsl, urlencode, urlunsplit

    merged_params = dict(txt_params)
    for k, v in parse_qsl(parsed.query, keep_blank_values=True):
        merged_params[k] = v
    merged_params.setdefault("tls", "true")
    if srv_host.endswith(".mongodb.net"):
        merged_params.setdefault("authSource", "admin")

    new_netloc = f"{userinfo_prefix}{','.join(f'{h}:{p}' for h, p in hosts)}"
    new_query = urlencode(merged_params)
    return urlunsplit(("mongodb", new_netloc, parsed.path, new_query, ""))


def _resolve_srv_txt_via_windows_dns(srv_host):
    """Use Windows Resolve-DnsName when direct UDP port 53 queries time out."""
    import json
    import subprocess
    from urllib.parse import parse_qsl

    ps_script = (
        f"$srv = @(Resolve-DnsName -Name '_mongodb._tcp.{srv_host}' -Type SRV -ErrorAction Stop | "
        "Where-Object { $_.NameTarget } | Select-Object NameTarget, Port); "
        f"$txt = @(Resolve-DnsName -Name '{srv_host}' -Type TXT -ErrorAction SilentlyContinue | "
        "ForEach-Object { $_.Strings }); "
        "@{ srv = $srv; txt = $txt } | ConvertTo-Json -Compress -Depth 4"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return [], []

    payload = json.loads(proc.stdout.strip())
    srv_items = payload.get("srv") or []
    if isinstance(srv_items, dict):
        srv_items = [srv_items]
    hosts = [
        (str(item["NameTarget"]).rstrip("."), int(item.get("Port") or 27017))
        for item in srv_items
        if item.get("NameTarget")
    ]

    txt_items = payload.get("txt") or []
    if isinstance(txt_items, str):
        txt_items = [txt_items]
    txt_str = "&".join(str(t) for t in txt_items if t)
    txt_params = parse_qsl(txt_str, keep_blank_values=True) if txt_str else []
    return hosts, txt_params


def _resolve_srv_to_standard_uri(uri):
    """Expand a mongodb+srv:// URI via public DNS or OS-native DNS fallback when local Do53 fails."""
    from urllib.parse import parse_qsl, urlsplit
    import dns.resolver

    parsed = urlsplit(uri)
    userinfo_prefix = parsed.netloc.rsplit("@", 1)[0] + "@" if "@" in parsed.netloc else ""
    srv_host = parsed.netloc.rsplit("@", 1)[-1].split(":")[0]

    fallback_servers = ["8.8.8.8", "8.8.4.4", "1.1.1.1", "9.9.9.9"]
    for _ in range(1):
        res = dns.resolver.Resolver(configure=False)
        res.nameservers = fallback_servers
        res.timeout = 1.5
        res.lifetime = 4.0
        try:
            srv_ans = res.resolve(f"_mongodb._tcp.{srv_host}", "SRV")
            hosts = [
                (str(r.target).rstrip("."), int(r.port))
                for r in srv_ans
            ]
            if not hosts:
                continue

            txt_params = []
            try:
                txt_res = dns.resolver.Resolver(configure=False)
                txt_res.nameservers = fallback_servers
                txt_res.timeout = 1.5
                txt_res.lifetime = 4.0
                txt_ans = txt_res.resolve(srv_host, "TXT")
                txt_str = "&".join(b"".join(r.strings).decode("utf-8") for r in txt_ans)
                txt_params = parse_qsl(txt_str, keep_blank_values=True)
            except Exception:
                pass

            print("[DB DNS] System DNS timed out for SRV lookup; resolved cluster hosts via fallback DNS.", flush=True)
            return _build_standard_uri(parsed, userinfo_prefix, srv_host, hosts, txt_params)
        except Exception:
            continue

    if os.name == "nt":
        try:
            hosts, txt_params = _resolve_srv_txt_via_windows_dns(srv_host)
            if hosts:
                print("[DB DNS] Direct Do53 timed out; resolved cluster hosts via Windows DNS client.", flush=True)
                return _build_standard_uri(parsed, userinfo_prefix, srv_host, hosts, txt_params)
        except Exception:
            pass

    return uri


def _init_mongo_client(uri):
    """Initialize MongoClient with strict TLS CA verification and DNS fallback for SRV URIs."""
    target_uri = uri
    if str(uri).startswith("mongodb+srv://"):
        try:
            import dns.resolver
            srv_host = uri.split("@")[-1].split("/")[0].split("?")[0]
            try:
                res = dns.resolver.Resolver(configure=True)
                res.timeout = 1.5
                res.lifetime = 3.0
                res.resolve(f"_mongodb._tcp.{srv_host}", "SRV")
                res.resolve(srv_host, "TXT")
            except Exception:
                target_uri = _resolve_srv_to_standard_uri(uri)
        except Exception:
            pass

    return MongoClient(target_uri, tls=True, tlsCAFile=certifi.where())


try:
    client = _init_mongo_client(mongo_url)
except Exception as e:
    raise RuntimeError(
        f"CRITICAL SERVER CONFIGURATION ERROR: Failed to initialize secure TLS MongoDB client with CA verification: {e}"
    )

db = client[SELECTED_DB_NAME]

# Server-side startup/configuration check logging
print(f"[APP ENV] {APP_ENV}", flush=True)
print(f"[DB] {SELECTED_DB_NAME}", flush=True)


def ensure_testing_db_ready(database):
    """
    Ensures that the isolated testing database has the required baseline configuration
    (e.g., active Navaratri cycle and Fancy cycle, seeded categories) so that automated
    testing flows (creating bookings, selling, editing, payment tests) can function seamlessly
    without needing manual administrative cycle creation.
    GUARANTEE: Only invoked when APP_ENV == 'testing'. Never touches production.
    """
    from datetime import datetime

    # 1. Ensure Navaratri cycle exists and is active
    try:
        n_cycles = database["navaratri_cycles"]
        if n_cycles.count_documents({"status": "active"}) == 0:
            n_cycles.insert_one({
                "name": "Navaratri 2026 Test",
                "collection_name": "Navaratri_2026",
                "start_date": datetime.now().strftime("%d-%m-%y"),
                "end_date": None,
                "status": "active",
                "created_at": datetime.utcnow(),
                "edit_override": True
            })
    except Exception as e:
        print(f"[TEST DB INIT NOTICE] navaratri_cycles: {e}", flush=True)

    # 2. Ensure Fancy cycle exists and is active
    try:
        f_cycles = database["fancy_cycles"]
        if f_cycles.count_documents({"status": "active"}) == 0:
            f_cycles.insert_one({
                "name": "Summer 2026 to Diwali 2026 Test",
                "collection_name": "Fancy_2026_2026",
                "start_date": datetime.now().strftime("%d-%m-%y"),
                "end_date": None,
                "status": "active",
                "created_at": datetime.utcnow()
            })
    except Exception as e:
        print(f"[TEST DB INIT NOTICE] fancy_cycles: {e}", flush=True)

    # 3. Ensure test custom localities
    try:
        locs = database["Custom_Localities"]
        if locs.count_documents({}) == 0:
            locs.insert_many([
                {"name": "Ahmedabad", "city": "Ahmedabad"},
                {"name": "Vadodara", "city": "Vadodara"},
                {"name": "Surat", "city": "Surat"}
            ])
    except Exception as e:
        pass


if APP_ENV == "testing":
    ensure_testing_db_ready(db)


# ==============================================================================
# CENTRALIZED COLLECTION EXPORTS (All routes and services bind to these)
# ==============================================================================
collection = db["Form"]
fancy_2024_2025 = db["Fancy"]
fancy_collection = db["Fancy_2025_2026"]
products_collection = db["products"]
bags = db["bags"]
products = db["Storage"]
fcustomers = db["Fancy_Customers"]
fschools = db["Fancy_Schools"]
finventory = db["Fancy_Inventory"]
ncustomers = db["Navaratri_Customers"]
custom_localities = db["Custom_Localities"]
navaratri_products = db["navaratri_products"]
costume_groups = db["costume_groups"]
costumes = db["navaratri_products"]
navaratri_cycles = db["navaratri_cycles"]
fancy_cycles = db["fancy_cycles"]


raw_id = os.environ.get("ADMIN_ID")
raw_pass = os.environ.get("ADMIN_PASS")

ADMIN_ID = raw_id.strip().strip('"\'') if raw_id else ""
ADMIN_PASS = raw_pass.strip().strip('"\'') if raw_pass else ""

# Guarantee customer & school databases are united irrespective of cycles on startup
try:
    from website.general.customer_manager import sync_all_customers
    sync_all_customers(db)
except Exception as e:
    print(f"[DB INIT NOTICE] Customer unification: {e}", flush=True)

try:
    from website.general.school_manager import sync_all_fancy_schools
    sync_all_fancy_schools(db)
except Exception as e:
    print(f"[DB INIT NOTICE] School unification: {e}", flush=True)


def _ensure_performance_indexes(database):
    """Creates non-blocking MongoDB indexes in the background for fast lookups."""
    try:
        database["Fancy_Customers"].create_index("mobile")
        database["Fancy_Customers"].create_index("mobiles.number")
        database["Navaratri_Customers"].create_index("mobile")
        database["Costume_Product_Master"].create_index([("category_key", 1), ("dress_key", 1)])
        database["Costume_Category_Master"].create_index("name")
        database["School_Master"].create_index("name")
        database["Fancy_Schools"].create_index("canonical_key")
        database["Fancy_Schools"].create_index("name")
        database["fancy_cycles"].create_index("status")
        database["fancy_catalogue_categories"].create_index("icon_filename")
        database["fancy_catalogue_categories"].create_index("pipeline_status")
        database["fancy_catalogue_photos"].create_index("folder")
        database["fancy_catalogue_photos"].create_index("pipeline_status")
        for cyc in database["fancy_cycles"].find({}, {"collection_name": 1}):
            col_name = cyc.get("collection_name")
            if col_name:
                database[col_name].create_index([("timestamp", -1), ("_id", -1)])
                database[col_name].create_index("mobile")
                database[col_name].create_index("mobiles.number")
                database[col_name].create_index("start_date")
    except Exception as e:
        print(f"[DB INDEX NOTICE] {e}", flush=True)


import threading as _threading
_threading.Thread(target=_ensure_performance_indexes, args=(db,), daemon=True).start()
