"""
send_alerts.py
==============
Reads scraped fixtures + subscribers from Google Sheets and sends Gmail +
Telegram alerts ~15 minutes before kickoff (WIB), ONLY to fans of the two
teams playing.

Triggered by GitHub Actions (.github/workflows/alerts.yml).

GitHub Secrets:
  GOOGLE_CREDS        -> full contents of the service account credentials.json
  GMAIL_ADDRESS       -> Gmail address alerts are sent FROM   (optional)
  GMAIL_APP_PASSWORD  -> Gmail App Password                    (optional)
  TELEGRAM_BOT_TOKEN  -> token from @BotFather                 (optional)

Subscribers sheet tabs:
  info_email:    Timestamp, Nama, Email, Which club are you supporting?
  info_telegram: Timestamp, Nama, ID Telegram, Which club are you supporting?
  sent_log:      auto-created, do not edit
"""

import os
import re
import json
import logging
import smtplib
import unicodedata
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta, timezone

try:
    # Use the OS certificate store (fixes SSL errors behind Avast/antivirus HTTPS scanning)
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

import gspread
import requests
from google.oauth2.service_account import Credentials

import push_store

# ==============================
# CONFIG
# ==============================
WIB = timezone(timedelta(hours=7))  # Asia/Jakarta

FIXTURES_SHEET_URL = "https://docs.google.com/spreadsheets/d/1BhPU_hskjdgmuSHBcmoPhGxtUscpRLCRed_DITIIOq4/"
SUBSCRIBERS_SHEET_URL = "https://docs.google.com/spreadsheets/d/1e_cR5X9HCfszFVEbyq0VriX-KFjI0Wr6a9VIdHDV8Mo/"

EMAIL_TAB = "info_email"
TELEGRAM_TAB = "info_telegram"
SENT_LOG_TAB = "sent_log"

# Send when kickoff is between -5 and 20 minutes away. No tight lower bound:
# GitHub Actions cron often runs late, and a late alert beats no alert.
ALERT_WINDOW_MIN_MINUTES = -5
ALERT_WINDOW_MAX_MINUTES = 20

# True = "Big Match" (both Big Clubs) alerts go to EVERY subscriber.
BIG_MATCH_ALERT_ALL = False

CLUB_COLUMNS = ("Which club are you supporting?", "Club", "Favourite Club", "Favorite Club")
EMAIL_COLUMNS = ("Email", "email", "Email Address")
TELEGRAM_COLUMNS = ("ID Telegram", "Chat ID", "Telegram Chat ID")

# Different spellings of the same club -> one name. Add more as readers type them.
CLUB_ALIASES = {
    "manchester united": ["man utd", "man united", "manchester utd", "mu", "mufc"],
    "manchester city": ["man city", "mcfc"],
    "tottenham": ["tottenham hotspur", "spurs"],
    "liverpool": ["lfc"],
    "real madrid": ["rm", "real"],
    "barcelona": ["barca", "fc barcelona"],
    "atletico madrid": ["atletico", "atleti", "atletico de madrid"],
    "inter milan": ["inter", "internazionale", "inter milano"],
    "ac milan": ["milan", "a c milan"],
    "juventus": ["juve"],
    "bayern munich": ["bayern", "bayern munchen", "fc bayern"],
    "paris saint germain": ["psg", "paris sg", "paris"],
    "napoli": ["ssc napoli"],
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

EMAIL_ADDRESS = os.environ.get("GMAIL_ADDRESS", "")
EMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")


def _vapid_private_key():
    """Web-app push key: GitHub secret VAPID_PRIVATE_KEY, or vapid_keys.json locally."""
    if os.environ.get("VAPID_PRIVATE_KEY"):
        return os.environ["VAPID_PRIVATE_KEY"].strip()
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vapid_keys.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("private_key", "")
    return ""


VAPID_PRIVATE_KEY = _vapid_private_key()
# Contact the push services (Google/Apple/Mozilla) may use; set to your mailto: or site URL.
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "mailto:admin@example.com").strip()
# The push library only accepts mailto:... or a bare https://host (no path).
if VAPID_SUBJECT.startswith("https://"):
    VAPID_SUBJECT = "https://" + VAPID_SUBJECT[len("https://"):].split("/")[0]


# ==============================
# CLUB NAME MATCHING
# ==============================
def _norm(name):
    s = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9 ]", " ", s.lower())
    s = re.sub(r"\b(fc|cf|afc)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


_ALIAS_TO_CLUB = {}
for _club, _aliases in CLUB_ALIASES.items():
    for _a in [_club] + _aliases:
        _ALIAS_TO_CLUB[_norm(_a)] = _norm(_club)


def canonical(name):
    n = _norm(name)
    return _ALIAS_TO_CLUB.get(n, n)


def subscriber_clubs(sub):
    """'Arsenal, Real Madrid' (Form checkboxes) -> {'arsenal', 'real madrid'}
    Only split on , and ; so 'Brighton & Hove Albion' and 'Bodø/Glimt' stay whole."""
    raw = get_field(sub, *CLUB_COLUMNS) or ""
    return {canonical(p) for p in re.split(r"[,;]", str(raw)) if _norm(p)}


# ==============================
# PRIVACY: never print full contact details (Actions logs can be public)
# ==============================
def mask_email(e):
    user, _, domain = str(e).partition("@")
    return f"{user[:2]}***@{domain}" if domain else "***"


def mask_id(i):
    s = str(i)
    return f"***{s[-3:]}" if len(s) > 3 else "***"


# ==============================
# GOOGLE AUTH / DATA
# ==============================
def get_gspread_client():
    scope = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    if os.environ.get("GOOGLE_CREDS"):  # GitHub Actions
        creds = Credentials.from_service_account_info(json.loads(os.environ["GOOGLE_CREDS"]), scopes=scope)
    else:  # local run: credentials.json next to this file
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "credentials.json")
        creds = Credentials.from_service_account_file(path, scopes=scope)
    return gspread.authorize(creds)


def load_fixtures(client):
    return client.open_by_url(FIXTURES_SHEET_URL).sheet1.get_all_records()


def load_subscribers(sheet):
    def tab(name):
        try:
            return sheet.worksheet(name).get_all_records()
        except gspread.exceptions.WorksheetNotFound:
            logging.warning(f"Tab '{name}' not found, skipping.")
            return []
    emails, telegrams = tab(EMAIL_TAB), tab(TELEGRAM_TAB)
    logging.info(f"Subscribers: {len(emails)} email, {len(telegrams)} telegram")
    return emails, telegrams


def get_or_create_log_ws(sheet):
    try:
        return sheet.worksheet(SENT_LOG_TAB)
    except gspread.exceptions.WorksheetNotFound:
        ws = sheet.add_worksheet(title=SENT_LOG_TAB, rows=2000, cols=6)
        ws.append_row(["Match Key", "Home Team", "Away Team", "Competition", "Kickoff WIB", "Sent At"])
        return ws


def load_sent_keys(log_ws):
    return {r.get("Match Key") for r in log_ws.get_all_records() if r.get("Match Key")}


# ==============================
# HELPERS
# ==============================
def parse_kickoff(date_str, time_str):
    """Date/Time columns are already WIB (written by scraper.py)."""
    try:
        return datetime.strptime(f"{date_str} {time_str}", "%d/%m/%Y %H:%M").replace(tzinfo=WIB)
    except Exception:
        return None


def match_key(row):
    return f"{row.get('Home Team')}|{row.get('Away Team')}|{row.get('Date')}|{row.get('Time')}"


def get_field(row, *candidates):
    for c in candidates:
        if row.get(c):
            return row.get(c)
    return None


# ==============================
# SENDERS
# ==============================
class Mailer:
    """One SMTP login per run instead of one per email."""
    def __init__(self):
        self.server = None

    def send(self, to_email, subject, body):
        if self.server is None:
            self.server = smtplib.SMTP("smtp.gmail.com", 587, timeout=30)
            self.server.starttls()
            self.server.login(EMAIL_ADDRESS, EMAIL_APP_PASSWORD)
        msg = MIMEMultipart()
        msg["From"] = EMAIL_ADDRESS
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain"))
        self.server.send_message(msg)

    def close(self):
        if self.server:
            try:
                self.server.quit()
            except Exception:
                pass


def send_telegram(chat_id, text):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(url, data={"chat_id": str(chat_id).strip(), "text": text}, timeout=15)
    except requests.RequestException as e:
        # Connection errors include the URL, i.e. the bot token: never log them raw.
        raise RuntimeError(f"connection error ({type(e).__name__})") from None
    if resp.status_code != 200:
        try:
            desc = resp.json().get("description", "")
        except ValueError:
            desc = ""
        raise RuntimeError(f"HTTP {resp.status_code}: {desc}")


class PushExpired(Exception):
    """The phone unsubscribed or the subscription expired: remove it."""


def send_push(subscription, title, body, tag="", url="./"):
    from pywebpush import webpush, WebPushException
    try:
        webpush(
            subscription_info=subscription,
            data=json.dumps({"title": title, "body": body, "tag": tag, "url": url}),
            vapid_private_key=VAPID_PRIVATE_KEY,
            vapid_claims={"sub": VAPID_SUBJECT},
            ttl=1800,          # drop it if the phone stays offline past kickoff
            headers={"Urgency": "high"},
            timeout=15,
        )
    except WebPushException as e:
        status = getattr(e.response, "status_code", None)
        if status in (404, 410):
            raise PushExpired() from None
        raise RuntimeError(f"push HTTP {status}") from None
    except requests.RequestException as e:
        raise RuntimeError(f"push connection error ({type(e).__name__})") from None


_SHEET_NOBAR = None


def _approved_sheet_nobar():
    """Approved rows from the finder's `nobar` tab (cached per run; [] if unavailable)."""
    global _SHEET_NOBAR
    if _SHEET_NOBAR is None:
        try:
            ws = get_gspread_client().open_by_url(FIXTURES_SHEET_URL).worksheet("nobar")
            _SHEET_NOBAR = [r for r in ws.get_all_records() if r.get("Approved") in (True, "TRUE", "true")]
        except Exception:
            _SHEET_NOBAR = []
    return _SHEET_NOBAR


def nobar_for(home, away, date):
    """Nobar for this match: curated data/nobar.csv + approved finder rows, Jabodetabek only."""
    import csv
    from build_nobar import in_jabodetabek
    rows = []
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "nobar.csv")
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            rows += [r for r in csv.DictReader(f) if r.get("Status", "").lower() == "confirmed"]
    rows += _approved_sheet_nobar()
    seen, out = set(), []
    for r in rows:
        if (r.get("Date") == date and in_jabodetabek(str(r.get("City", "")), str(r.get("Address", "")))
                and canonical(r.get("Home", "")) == canonical(home) and canonical(r.get("Away", "")) == canonical(away)):
            k = str(r.get("Venue", "")).lower()
            if k not in seen:
                seen.add(k)
                out.append(r)
    return out


def mask_endpoint(ep):
    return f"{str(ep)[:30]}…"


# ==============================
# MAIN
# ==============================
def main():
    client = get_gspread_client()
    fixtures = load_fixtures(client)
    subs_sheet = client.open_by_url(SUBSCRIBERS_SHEET_URL)
    emails, telegrams = load_subscribers(subs_sheet)
    log_ws = get_or_create_log_ws(subs_sheet)
    sent_keys = load_sent_keys(log_ws)

    email_on = bool(EMAIL_ADDRESS and EMAIL_APP_PASSWORD)
    telegram_on = bool(TELEGRAM_BOT_TOKEN)
    push_on = bool(VAPID_PRIVATE_KEY)
    if not (email_on or telegram_on or push_on):
        # Otherwise matches would be written to sent_log without anyone being alerted.
        logging.error("No channel configured: set VAPID_PRIVATE_KEY, TELEGRAM_BOT_TOKEN "
                      "and/or GMAIL_ADDRESS + GMAIL_APP_PASSWORD.")
        raise SystemExit(1)
    push_subs = push_store.load(subs_sheet) if push_on else []
    logging.info(f"Web-app push subscribers: {len(push_subs)}")
    expired = set()

    now = datetime.now(WIB)
    logging.info(f"Current WIB time: {now.strftime('%d/%m/%Y %H:%M')}")

    mailer = Mailer()
    rows_to_log = []

    try:
        for row in fixtures:
            kickoff = parse_kickoff(row.get("Date", ""), row.get("Time", ""))
            if not kickoff:
                continue
            minutes_until = (kickoff - now).total_seconds() / 60
            if not (ALERT_WINDOW_MIN_MINUTES <= minutes_until <= ALERT_WINDOW_MAX_MINUTES):
                continue
            key = match_key(row)
            if key in sent_keys:
                continue

            home = row.get("Home Team", "")
            away = row.get("Away Team", "")
            comp = row.get("Competition", "")
            teams = {canonical(home), canonical(away)}
            everyone = BIG_MATCH_ALERT_ALL and row.get("Match Type") == "Big Match"

            def wants(sub):
                return everyone or bool(subscriber_clubs(sub) & teams)

            kickoff_str = kickoff.strftime("%d/%m/%Y %H:%M WIB")
            when = (f"starting in about {int(minutes_until)} minutes!"
                    if minutes_until > 0 else "kicking off now!")
            subject = f"⚽ BallHead: {home} vs {away}"
            body = f"{home} vs {away} ({comp})\nKicks off at {kickoff_str} - {when}"

            logging.info(f"Alerting for {key} ({int(minutes_until)} min out)")
            n_mail = n_tg = 0

            if email_on:
                for sub in emails:
                    addr = get_field(sub, *EMAIL_COLUMNS)
                    if not addr or not wants(sub):
                        continue
                    try:
                        mailer.send(addr, subject, body)
                        n_mail += 1
                    except Exception as e:
                        logging.error(f"  email FAILED -> {mask_email(addr)}: {type(e).__name__}")

            if telegram_on:
                for sub in telegrams:
                    chat_id = get_field(sub, *TELEGRAM_COLUMNS)
                    if not chat_id or not wants(sub):
                        continue
                    try:
                        send_telegram(chat_id, body)
                        n_tg += 1
                    except Exception as e:
                        logging.error(f"  telegram FAILED -> {mask_id(chat_id)}: {e}")

            n_push = 0
            is_big = row.get("Match Type") == "Big Match"
            push_title = f"⚽ {home} vs {away} · {'kick-off sekarang' if minutes_until <= 0 else f'{max(1, int(minutes_until))} menit lagi'}"
            match_nobar = nobar_for(home, away, row.get("Date", ""))
            for p in push_subs:
                prefs = p.get("prefs") or {}
                if p["endpoint"] in expired:
                    continue
                if not (wants({"Club": p["clubs"]}) or (prefs.get("big") and is_big)):
                    continue
                parts = [f"Kick-off {kickoff.strftime('%H:%M')} WIB", comp]
                if prefs.get("nobar", True) and match_nobar:
                    in_city = [e for e in match_nobar if prefs.get("city") and e["City"] == prefs["city"]]
                    parts.append(f"📍 {len(in_city)} nobar di {prefs['city']}" if in_city
                                 else f"📍 {len(match_nobar)} nobar")
                try:
                    send_push(p["subscription"], push_title, " · ".join(parts), tag=key)
                    n_push += 1
                except PushExpired:
                    expired.add(p["endpoint"])
                except Exception as e:
                    logging.error(f"  push FAILED -> {mask_endpoint(p['endpoint'])}: {e}")

            logging.info(f"  sent: {n_mail} email, {n_tg} telegram, {n_push} push")
            rows_to_log.append([key, home, away, comp, kickoff_str, now.strftime("%d/%m/%Y %H:%M:%S")])
    finally:
        mailer.close()

    if rows_to_log:
        log_ws.append_rows(rows_to_log)
        logging.info(f"Logged {len(rows_to_log)} alerted match(es) to sent_log.")
    else:
        logging.info("No matches fall inside the alert window this run.")
    if expired:
        logging.info(f"Removed {push_store.delete(subs_sheet, expired)} expired push subscription(s).")


def test_push():
    """python send_alerts.py --test-push : one test notification to the most
    recently subscribed device only (i.e. the phone/PC you just set up)."""
    sheet = get_gspread_client().open_by_url(SUBSCRIBERS_SHEET_URL)
    ws = push_store.get_ws(sheet, create=False)
    rows = ws.get_all_records() if ws else []
    if not rows:
        raise SystemExit("No push subscribers yet: open the web app and turn notifications on first.")
    latest = max(rows, key=lambda r: datetime.strptime(r["Updated At"], "%d/%m/%Y %H:%M:%S"))
    sub = json.loads(latest["Subscription"])
    send_push(sub, "⚽ BallHead (test)",
              f"Push works! You follow: {latest.get('Clubs') or 'no clubs yet'}", tag="test")
    logging.info(f"Test push sent to {mask_endpoint(sub['endpoint'])}")


if __name__ == "__main__":
    import sys
    test_push() if "--test-push" in sys.argv else main()
