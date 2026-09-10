"""
send_alerts.py
==============
Reads scraped fixtures + your subscriber list from Google Sheets and sends
Gmail + Telegram alerts ~15 minutes before kickoff (WIB time).

Meant to be triggered by GitHub Actions every 15 minutes, 19:00-03:00 WIB.

Required GitHub Secrets:
  GOOGLE_CREDS   -> full contents of your service account credentials.json
  GMAIL_ADDRESS             -> the Gmail address alerts are sent FROM
  GMAIL_APP_PASSWORD        -> Gmail App Password (NOT your normal password)
  TELEGRAM_BOT_TOKEN        -> token from @BotFather

Sheet expectations:
  Fixtures sheet (sheet1): Home Team, Away Team, Date (DD/MM/YYYY), Time (HH:MM), Competition, ...
  Subscribers sheet:
    - info_email tab:    Timestamp, Nama, Email, Which club are you supporting?
    - info_telegram tab: Timestamp, Nama, ID Telegram, Which club are you supporting?
    - sent_log tab:      auto-created by this script, do not edit manually
"""

import os
import json
import logging
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta, timezone

import gspread
import requests
from google.oauth2.service_account import Credentials

# ==============================
# CONFIG
# ==============================
WIB = timezone(timedelta(hours=7))  # Asia/Jakarta

FIXTURES_SHEET_URL = "https://docs.google.com/spreadsheets/d/1BhPU_hskjdgmuSHBcmoPhGxtUscpRLCRed_DITIIOq4/"
SUBSCRIBERS_SHEET_URL = "https://docs.google.com/spreadsheets/d/1e_cR5X9HCfszFVEbyq0VriX-KFjI0Wr6a9VIdHDV8Mo/"

EMAIL_TAB = "info_email"
TELEGRAM_TAB = "info_telegram"
SENT_LOG_TAB = "sent_log"

# Alert if kickoff is this many minutes away (window absorbs GitHub Actions
# scheduling jitter, which can be several minutes on a busy queue)
ALERT_WINDOW_MIN_MINUTES = 10
ALERT_WINDOW_MAX_MINUTES = 20

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

EMAIL_ADDRESS = os.environ["GMAIL_ADDRESS"]
EMAIL_APP_PASSWORD = os.environ["GMAIL_APP_PASSWORD"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]


# ==============================
# GOOGLE AUTH
# ==============================
def get_gspread_client():
    scope = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds_dict = json.loads(os.environ["GOOGLE_CREDS"])
    creds = Credentials.from_service_account_info(creds_dict, scopes=scope)
    return gspread.authorize(creds)


# ==============================
# LOAD DATA
# ==============================
def load_fixtures(client):
    sheet = client.open_by_url(FIXTURES_SHEET_URL)
    return sheet.sheet1.get_all_records()


def load_subscribers(client):
    sheet = client.open_by_url(SUBSCRIBERS_SHEET_URL)
    emails = sheet.worksheet(EMAIL_TAB).get_all_records()
    telegrams = sheet.worksheet(TELEGRAM_TAB).get_all_records()
    print("Telegram subscribers:")
    print(telegrams)
    print("Count:", len(telegrams))
    return emails, telegrams


def get_or_create_log_ws(client):
    sheet = client.open_by_url(SUBSCRIBERS_SHEET_URL)
    try:
        ws = sheet.worksheet(SENT_LOG_TAB)
    except gspread.exceptions.WorksheetNotFound:
        ws = sheet.add_worksheet(title=SENT_LOG_TAB, rows=2000, cols=6)
        ws.append_row(["Match Key", "Home Team", "Away Team", "Competition", "Kickoff WIB", "Sent At"])
    return ws


def load_sent_keys(log_ws):
    records = log_ws.get_all_records()
    return {r.get("Match Key") for r in records if r.get("Match Key")}


# ==============================
# HELPERS
# ==============================
def parse_kickoff(date_str, time_str):
    """Date/Time columns are already in WIB, written by the scraper."""
    try:
        dt = datetime.strptime(f"{date_str} {time_str}", "%d/%m/%Y %H:%M")
        return dt.replace(tzinfo=WIB)
    except Exception:
        return None


def match_key(row):
    return f"{row.get('Home Team')}|{row.get('Away Team')}|{row.get('Date')}|{row.get('Time')}"


def get_field(row, *candidates):
    """Try several possible column name spellings."""
    for c in candidates:
        if row.get(c):
            return row.get(c)
    return None


# ==============================
# SENDERS
# ==============================
def send_email(to_email, subject, body):
    msg = MIMEMultipart()
    msg["From"] = EMAIL_ADDRESS
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))
    with smtplib.SMTP("smtp.gmail.com", 587) as server:
        server.starttls()
        server.login(EMAIL_ADDRESS, EMAIL_APP_PASSWORD)
        server.send_message(msg)


def send_telegram(ID Telegram, text):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(url, data={"ID Telegram": ID Telegram, "text": text}, timeout=15)
    if resp.status_code != 200:
        logging.error(f"Telegram send failed for {ID Telegram}: {resp.text}")


# ==============================
# MAIN
# ==============================
def main():
    client = get_gspread_client()
    fixtures = load_fixtures(client)
    emails, telegrams = load_subscribers(client)
    log_ws = get_or_create_log_ws(client)
    sent_keys = load_sent_keys(log_ws)

    now = datetime.now(WIB)
    logging.info(f"Current WIB time: {now.strftime('%d/%m/%Y %H:%M')}")

    rows_to_log = []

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
        kickoff_str = kickoff.strftime("%d/%m/%Y %H:%M WIB")

        subject = f"\u26bd Kickoff Alert: {home} vs {away}"
        body = (
            f"{home} vs {away} ({comp})\n"
            f"Kicks off at {kickoff_str} - starting in about {int(minutes_until)} minutes!"
        )

        logging.info(f"Alerting for {key} ({int(minutes_until)} min out)")

        for sub in emails:
            email_addr = get_field(sub, "Email", "email")
            if not email_addr:
                continue
            try:
                send_email(email_addr, subject, body)
                logging.info(f"  email -> {email_addr}")
            except Exception as e:
                logging.error(f"  email FAILED -> {email_addr}: {e}")

        for sub in telegrams:
            ID Telegram = get_field(sub, "Chat ID", "ID Telegram", "Telegram Chat ID")
            if not ID Telegram:
                continue
            try:
                send_telegram(ID Telegram, body)
                logging.info(f"  telegram -> {ID Telegram}")
            except Exception as e:
                logging.error(f"  telegram FAILED -> {ID Telegram}: {e}")

        rows_to_log.append([key, home, away, comp, kickoff_str, now.strftime("%d/%m/%Y %H:%M:%S")])

    if rows_to_log:
        log_ws.append_rows(rows_to_log)
        logging.info(f"Logged {len(rows_to_log)} alerted match(es) to sent_log.")
    else:
        logging.info("No matches fall inside the alert window this run.")


if __name__ == "__main__":
    main()
