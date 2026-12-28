"""
Resumable batch geocoder powered solely by GEMINI_API_KEY with native
Google Maps + Google Search grounding (ZERO ungrounded LLM guesses).

Usage:
  1. Ensure billing / grounding quota is enabled on your GEMINI_API_KEY in Google AI Studio.
  2. Run:
       python scripts/geocode_with_gemini.py --limit 10   (test 10 records first!)
       python scripts/geocode_with_gemini.py              (run all remaining records)

Saves a full rollback backup to data/backups/ before any write.
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from website.general.db import SELECTED_DB_NAME, fcustomers, ncustomers, custom_localities
from website.general.geo_ai import has_gemini_key, resolve_customer_coordinates
from website.general.utils import EXTERNAL_CITY_NAMES


def main():
    parser = argparse.ArgumentParser(description="Geocode customers via Gemini native Google Maps/Search grounding")
    parser.add_argument("--system", choices=("fancy", "navaratri", "both"), default="both")
    parser.add_argument("--limit", type=int, default=0, help="Max records per collection (0 = all)")
    parser.add_argument("--force", action="store_true", help="Re-geocode already grounded records")
    args = parser.parse_args()

    if not has_gemini_key():
        print("[ERROR] GEMINI_API_KEY is missing in .env.")
        sys.exit(1)

    targets = []
    if args.system in ("fancy", "both"):
        targets.append(("fancy", fcustomers))
    if args.system in ("navaratri", "both"):
        targets.append(("navaratri", ncustomers))

    print(f"[DB] {SELECTED_DB_NAME}")
    os.makedirs("data/backups", exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = f"data/backups/pre_gemini_grounded_{ts}.json"
    backup = []
    for sname, col in targets:
        for d in col.find({}, {"locality": 1, "geo": 1}):
            backup.append({"system": sname, "id": str(d["_id"]), "locality": d.get("locality"), "geo": d.get("geo")})
    with open(backup_path, "w", encoding="utf-8") as f:
        json.dump(backup, f, default=str)
    print(f"[BACKUP] Saved {len(backup)} docs -> {backup_path}")

    for sname, col in targets:
        print(f"\n=== Gemini Grounded Geocoding: {sname} ===")
        docs = list(col.find({"address": {"$nin": ["", "-", None]}}).sort("updated_at", -1))
        if not args.force:
            docs = [
                d for d in docs
                if not (isinstance(d.get("geo"), dict) and "grounded" in str(d["geo"].get("source", "")) and d["geo"].get("precision") == "exact")
            ]
        if args.limit > 0:
            docs = docs[:args.limit]

        print(f"Records to process: {len(docs)}")
        counts = {"exact": 0, "area": 0, "city": 0, "failed": 0}
        for i, d in enumerate(docs, 1):
            geo, err = resolve_customer_coordinates(d, force_ai=True, use_cache=True)
            if not geo:
                counts["failed"] += 1
                print(f"  [{i}/{len(docs)}] SKIP: {err}")
                if err and ("429" in err or "RESOURCE_EXHAUSTED" in err):
                    print("\n[STOPPED] Grounding quota exhausted (429 RESOURCE_EXHAUSTED).")
                    print("Enable billing / grounding quota on GEMINI_API_KEY in Google AI Studio and re-run — script is resumable!")
                    sys.exit(2)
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
            print(f"  [{i}/{len(docs)}] {p.upper():<5} ({geo['lat']:.5f},{geo['lng']:.5f}) {geo.get('locality') or geo.get('city')} | {geo.get('source')}")
            time.sleep(0.25)

        print(f"[DONE {sname}] {counts}")


if __name__ == "__main__":
    main()
