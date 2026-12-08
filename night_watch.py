"""
night_watch.py: plan tonight's alerts, sleep until each one, send, and hand over.

1. PLAN   read fixtures + every subscriber (email, Telegram, app push) and keep only
          matches someone wants: their club plays, or it's a Big Match and they asked
          for all Big Matches. Each gets an alert time 15 min before kickoff.
2. WAIT   sleep until the next alert time, then run send_alerts.main() (which sends
          everything due, and records it in sent_log so nothing is sent twice).
3. HAND OVER  GitHub ends a job after 6 h. If alerts remain after this run's time
          budget, exit with code 3: the workflow then starts a fresh run (GitHub
          reliably starts requested runs; only its own cron is unreliable).

Exit codes: 0 = done for this plan, 3 = more alerts later (start another run).
"""
import logging
import os
import sys
import time
from datetime import datetime, timedelta

import push_store
import send_alerts as s

LEAD_MIN = 15            # alert this many minutes before kickoff
PLAN_AHEAD_H = 26        # look this far ahead when planning
MAX_RUNTIME_MIN = int(os.environ.get("MAX_RUNTIME_MIN") or 330)  # GitHub kills jobs at 360; lower only to test handover
HANDOVER_WITHIN_H = 26   # keep chaining for any planned alert (GitHub's cron can be hours late)
HANDOVER_EXIT = 3


def wanted_matches(fixtures, emails, telegrams, pushes, sent_keys, now):
    """-> [(alert_time, kickoff, key, home, away, n_recipients)] sorted, not yet sent."""
    subs = ([{"clubs": s.subscriber_clubs(r), "big": s.BIG_MATCH_ALERT_ALL} for r in emails + telegrams]
            + [{"clubs": s.subscriber_clubs({"Club": p["clubs"]}),
                "big": bool(p["prefs"].get("big")) or s.BIG_MATCH_ALERT_ALL} for p in pushes])
    plan = []
    for row in fixtures:
        ko = s.parse_kickoff(row.get("Date", ""), row.get("Time", ""))
        if not ko or ko < now - timedelta(minutes=5) or ko > now + timedelta(hours=PLAN_AHEAD_H):
            continue
        key = s.match_key(row)
        if key in sent_keys:
            continue
        teams = {s.canonical(row.get("Home Team", "")), s.canonical(row.get("Away Team", ""))}
        big = row.get("Match Type") == "Big Match"
        n = sum(1 for u in subs if (u["clubs"] & teams) or (big and u["big"]))
        if n:
            plan.append((ko - timedelta(minutes=LEAD_MIN), ko, key, row.get("Home Team"), row.get("Away Team"), n))
    return sorted(plan)


def make_plan(now):
    client = s.get_gspread_client()
    fixtures = s.load_fixtures(client)
    sheet = client.open_by_url(s.SUBSCRIBERS_SHEET_URL)
    emails, telegrams = s.load_subscribers(sheet)
    pushes = push_store.load(sheet) if s.VAPID_PRIVATE_KEY else []
    sent = s.load_sent_keys(s.get_or_create_log_ws(sheet))
    return wanted_matches(fixtures, emails, telegrams, pushes, sent, now)


def send_due(retries=5):
    """send_alerts.main() with retries: a network blip must not lose an alert."""
    for attempt in range(1, retries + 1):
        try:
            s.main()
            return
        except SystemExit:
            raise
        except Exception as e:
            logging.error(f"send attempt {attempt}/{retries} failed: {type(e).__name__}: {e}")
            if attempt == retries:
                raise
            time.sleep(60)


def main():
    start = datetime.now(s.WIB)
    budget_end = start + timedelta(minutes=MAX_RUNTIME_MIN)
    while True:
        now = datetime.now(s.WIB)
        plan = make_plan(now)
        if not plan:
            logging.info("Nothing anyone wants in the next %d h. Done.", PLAN_AHEAD_H)
            return 0
        for at, ko, key, home, away, n in plan[:8]:
            logging.info(f"  plan: alert {at:%d/%m %H:%M} -> {home} vs {away} (KO {ko:%H:%M}, {n} subscriber(s))")
        at = plan[0][0]
        if at > budget_end:
            # Next alert is beyond this job's life (GitHub stops jobs at 6 h).
            if at - now > timedelta(hours=HANDOVER_WITHIN_H):
                logging.info(f"Next alert {at:%d/%m %H:%M} is far away; a later scheduled run will handle it.")
                return 0
            # Use up this run's time, then hand over. Never hand over straight away,
            # or runs would start one after another every minute.
            rest = (budget_end - datetime.now(s.WIB)).total_seconds()
            logging.info(f"Next alert {at:%H:%M} is after this run ends; waiting {rest / 60:.0f} min, then handing over.")
            time.sleep(max(0, rest))
            return HANDOVER_EXIT
        wait = (at - now).total_seconds()
        if wait > 0:
            logging.info(f"Sleeping {wait / 60:.0f} min until {at:%H:%M}")
            time.sleep(wait)
        send_due()
        time.sleep(30)  # let sent_log settle before re-planning


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    sys.exit(main())
