"""
build_nobar.py: data/nobar.csv -> webapp/nobar.json (what the app's Nobar tab reads).

    python build_nobar.py

Rules applied here so the app never shows them:
  - venue types we don't list: mall, warkop / warung kopi, police HQ
  - events that already finished (kickoff more than 3 hours ago)
"""
import csv
import json
import os
import re
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(BASE, "data", "nobar.csv")
OUT = os.path.join(BASE, "webapp", "nobar.json")
WIB = timezone(timedelta(hours=7))
EXCLUDE = re.compile(r"\b(mall|plaza|warkop|warung kopi|mabes|polda|polres|polsek)\b", re.I)
# Coverage area: Jabodetabek only (Jakarta, Bogor, Depok, Tangerang, Bekasi + well-known districts).
JABODETABEK = re.compile(
    r"\b(jakarta|jaksel|jakbar|jaktim|jakut|jakpus|bogor|depok|tangerang|tangsel|bekasi|"
    r"bintaro|bsd|serpong|karawaci|cibubur|cikarang|ciputat|pamulang|cileungsi|cibinong|sentul|"
    r"kemang|tebet|blok m|senopati|kuningan|sudirman|pik|kelapa gading|pondok indah)\b", re.I)


def in_jabodetabek(city, address=""):
    return bool(JABODETABEK.search(f"{city} {address}"))


def main():
    now = datetime.now(WIB)
    events, skipped, outside = [], 0, 0
    with open(SRC, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if r.get("Status", "").lower() != "confirmed" or not r.get("Venue"):
                continue
            if EXCLUDE.search(f"{r.get('Venue', '')} {r.get('Venue Type', '')}"):
                skipped += 1
                continue
            if not in_jabodetabek(r.get("City", ""), r.get("Address", "")):
                outside += 1
                continue
            try:
                ko = datetime.strptime(f"{r['Date']} {r['Kickoff WIB']}", "%d/%m/%Y %H:%M").replace(tzinfo=WIB)
            except ValueError:
                continue
            if ko < now - timedelta(hours=3):
                continue
            events.append({
                "home": r["Home"].strip(), "away": r["Away"].strip(),
                "date": r["Date"], "kickoff": r["Kickoff WIB"], "open": r.get("Open Gate WIB", ""),
                "city": r["City"].strip(), "venue": r["Venue"].strip(), "type": r.get("Venue Type", ""),
                "address": r.get("Address", ""), "organiser": r.get("Organiser", ""),
                "price": r.get("Price", ""), "post": r.get("Instagram Post", ""),
            })
    events.sort(key=lambda e: (datetime.strptime(e["date"], "%d/%m/%Y"), e["kickoff"], e["city"]))
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"updated": now.strftime("%d/%m/%Y %H:%M"), "events": events}, f, ensure_ascii=False, indent=1)
    print(f"{len(events)} nobar written to webapp/nobar.json "
          f"({skipped} skipped: mall/warkop/police, {outside} outside Jabodetabek)")


if __name__ == "__main__":
    main()
