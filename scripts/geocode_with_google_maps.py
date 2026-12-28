"""
Resumable batch geocoder using the official Google Maps Geocoding API.

Usage:
  1. Add GOOGLE_MAPS_API_KEY=AIza... to your .env file.
     (Enable "Geocoding API" in Google Cloud Console; free tier gives $200/mo ~ 40,000 requests.)
  2. Run:
       python scripts/geocode_with_google_maps.py
     Optional flags:
       --system fancy|navaratri|both   (default: both)
       --limit 50                      (default: all un-geocoded records)
       --force                         (re-geocode even records that already have Google exact pins)

Every record is backed up to data/backups/ before any write.
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from website.general.db import SELECTED_DB_NAME, fcustomers, ncustomers, custom_localities
from website.general.geo_ai import has_google_maps_key, resolve_customer_coordinates
from website.general.utils import EXTERNAL_CITY_NAMES


def main():
    parser = argparse.ArgumentParser(description="Geocode customer addresses with Google Maps Geocoding API")
    parser.add_argument("--system", choices=("fancy", "navaratri", "both"), default="both")
    parser.add_argument("--limit", type=int, default=0, help="Max records per collection (0 = all)")
    parser.add_argument("--force", action="store_true", help="Re-geocode already-verified records")
    args = parser.parse_args()

    if not has_google_maps_key():
        print("[ERROR] GOOGLE_MAPS_API_KEY is not set in .env.")
        print("Add: GOOGLE_MAPS_API_KEY=your_api_key_here")
        print("Then enable 'Geocoding API' in Google Cloud Console and re-run.")
        sys.exit(1)

    targets = []
    if args.system in ("fancy", "both"):
        targets.append(("fancy", fcustomers))
    if args.system in ("navaratri", "both"):
        targets.append(("navaratri", ncustomers))

    print(f"[DB] {SELECTED_DB_NAME}")
    os.makedirs("data/backups", exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = f"data/backups/pre_gmaps_{ts}.json"
    backup = []
    for sname, col in targets:
        for d in col.find({}, {"locality": 1, "geo": 1}):
            backup.append({"system": sname, "id": str(d["_id"]), "locality": d.get("locality"), "geo": d.get("geo")})
    with open(backup_path, "w", encoding="utf-8") as f:
        json.dump(backup, f, default=str)
    print(f"[BACKUP] Saved {len(backup)} docs -> {backup_path}")

    for sname, col in targets:
        print(f"\n=== Geocoding {sname} ===")
        query = {"address": {"$nin": ["", "-", None]}}
        docs = list(col.find(query).sort("updated_at", -1))
        if not args.force:
            docs = [
                d for d in docs
                if not (isinstance(d.get("geo"), dict) and d["geo"].get("precision") == "exact" and str(d["geo"].get("source", "")).startswith("google_"))
            ]
        if args.limit > 0:
            docs = docs[:args.limit]

        print(f"Records to process: {len(docs)}")
        counts = {"exact": 0, "area": 0, "city": 0, "failed": 0}
        for i, d in enumerate(docs, 1):
            geo, err = resolve_customer_coordinates(d, force_ai=True, use_cache=True)
            if not geo:
                counts["failed"] += 1
                if err and "OVER_QUERY_LIMIT" in err:
                    print(f"[STOP] {err}")
                    break
                continue
            upd = {"geo": geo}
            existing_loc = (d.get("locality") or "").strip()
            if geo.get("locality") and (not existing_loc or existing_loc.lower() in EXTERNAL_CITY_NAMES):
                upd["locality"] = geo["locality"]
            col.update_one({"_id": d["_id"]}, {"$set": upd})
            if geo.get("locality") and geo.get("precision") in ("exact", "area"):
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
            p = geo.get("precision", "area")
            counts[p] = counts.get(p, 0) + 1
            if i % 25 == 0 or i == len(docs):
                print(f"  [{i}/{len(docs)}] exact={counts['exact']} area={counts['area']} city={counts['city']} failed={counts['failed']}")
            time.sleep(0.05)

        print(f"[DONE {sname}] {counts}")


if __name__ == "__main__":
    main()
