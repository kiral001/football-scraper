"""
sanity_check.py: send a DUMMY kickoff alert to the newest app subscriber only.

    python sanity_check.py                  # dummy match: <your first club> vs Chelsea, in 15 min
    python sanity_check.py --away "Dummy FC"
    python sanity_check.py --club "Liverpool FC"   # pretend this club plays (negative test)

Runs the real send_alerts.main() decision + message code, but with:
  - one fake fixture (15 minutes from now)        -> real fixtures sheet untouched
  - only the newest push subscriber               -> no other reader gets anything
  - Telegram / email off, sent_log not written    -> real alerts unaffected
  - 2 fake nobar in the subscriber's city
"""
import argparse
from datetime import datetime, timedelta

import send_alerts as s
import push_store


class _NoLog:
    def get_all_records(self): return []
    def append_rows(self, rows): pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--club", help="club that 'plays' (default: subscriber's first club)")
    ap.add_argument("--away", default="Chelsea")
    ap.add_argument("--minutes", type=int, default=15)
    a = ap.parse_args()

    sheet = s.get_gspread_client().open_by_url(s.SUBSCRIBERS_SHEET_URL)
    ws = push_store.get_ws(sheet, create=False)
    rows = ws.get_all_records() if ws else []
    if not rows:
        raise SystemExit("No app subscribers yet: open BallHead on your phone and turn notifications on first.")
    newest = max(rows, key=lambda r: datetime.strptime(r["Updated At"], "%d/%m/%Y %H:%M:%S"))
    me = next(p for p in push_store.load(sheet) if p["endpoint"] == newest["Endpoint"])
    clubs = [c.strip() for c in me["clubs"].split(",") if c.strip()]
    print(f"Subscriber: {s.mask_endpoint(me['endpoint'])} (updated {newest['Updated At']})")
    print(f"  follows: {clubs or 'no clubs'} | prefs: {me['prefs']}")

    home = a.club or (clubs[0] if clubs else "Arsenal")
    ko = (datetime.now(s.WIB) + timedelta(minutes=a.minutes + 1)).replace(second=0, microsecond=0)
    big = "Big Match" if s.canonical(home) in {s.canonical(c) for c in
                                                ["arsenal", "chelsea", "liverpool", "manchester city", "manchester united",
                                                 "tottenham", "real madrid", "barcelona", "atletico madrid", "inter milan",
                                                 "ac milan", "juventus", "napoli", "bayern munich", "paris saint germain"]} \
        and s.canonical(a.away) in {s.canonical("chelsea")} else "Non Big Match"
    fixture = {"Home Team": home, "Away Team": a.away, "Date": ko.strftime("%d/%m/%Y"),
               "Time": ko.strftime("%H:%M"), "Competition": "EPL", "Match Type": big}
    city = me["prefs"].get("city") or "Jakarta Selatan"
    print(f"Dummy match: {home} vs {a.away}, {fixture['Date']} {fixture['Time']} WIB ({big})")

    # --- sandbox the real alert run ---
    s.load_fixtures = lambda client: [fixture]
    s.load_subscribers = lambda sheet: ([], [])
    s.push_store.load = lambda sheet: [me]
    s.get_or_create_log_ws = lambda sheet: _NoLog()
    s.nobar_for = lambda h, aw, d: [{"City": city}, {"City": city}]
    s.EMAIL_ADDRESS = s.EMAIL_APP_PASSWORD = s.TELEGRAM_BOT_TOKEN = ""
    s.main()


if __name__ == "__main__":
    main()
