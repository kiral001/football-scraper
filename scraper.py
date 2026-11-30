try:
    # Use the OS certificate store (fixes SSL errors behind Avast/antivirus HTTPS scanning)
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

import pandas as pd
import os
import json
import time
import re
import logging
from datetime import timedelta, timezone, datetime
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, StaleElementReferenceException
import gspread
from google.oauth2.service_account import Credentials

# ==============================
# PATHS
# ==============================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CREDENTIALS_PATH = os.path.join(BASE_DIR, "credentials.json")
LOG_PATH = os.path.join(BASE_DIR, "scraper.log")

FIXTURES_SHEET_URL = "https://docs.google.com/spreadsheets/d/1BhPU_hskjdgmuSHBcmoPhGxtUscpRLCRed_DITIIOq4/"
LOGO_SHEET_CSV = (
    "https://docs.google.com/spreadsheets/d/"
    "1BLZ-YDZJqwk1LcSQ79bDOGcdue1OwdG4jrrXjSh6vKs"
    "/gviz/tq?tqx=out:csv"
)

COMPETITIONS = {
    "UCL":     "https://onefootball.com/en/competition/uefa-champions-league-5/fixtures",
    "UECL":    "https://onefootball.com/en/competition/uefa-conference-league-2762/fixtures",
    "EPL":     "https://onefootball.com/en/competition/premier-league-9/fixtures",
    "Laliga":  "https://onefootball.com/en/competition/laliga-10/fixtures",
    "Fa Cup":  "https://onefootball.com/en/competition/fa-cup-17/fixtures",
    "Serie A": "https://onefootball.com/en/competition/serie-a-13/fixtures",
    "UEL":     "https://onefootball.com/en/competition/uefa-europa-league-7/fixtures",
}

# ==============================
# TIMEZONE
# ==============================
WIB = timezone(timedelta(hours=7))  # Asia/Jakarta


def today_wib():
    """Today in WIB. date.today() would use the GitHub runner's UTC date."""
    return datetime.now(WIB).date()


# ==============================
# LOGGING
# ==============================
logging.basicConfig(
    filename=LOG_PATH,
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
console = logging.StreamHandler()
console.setLevel(logging.INFO)
logging.getLogger().addHandler(console)


# ==============================
# DRIVER — with forced timezone
# ==============================
def get_driver():
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--lang=en-US")
    prefs = {"profile.managed_default_content_settings.images": 2}
    options.add_experimental_option("prefs", prefs)
    # Selenium 4.6+ finds/downloads the matching chromedriver itself (Selenium Manager)
    driver = webdriver.Chrome(options=options)
    driver.execute_cdp_cmd(
        "Emulation.setTimezoneOverride",
        {"timezoneId": "Asia/Jakarta"}
    )
    return driver


# ==============================
# ISO DATETIME PARSER
# ==============================
def _iso_to_wib(iso_str):
    if not iso_str:
        return None
    try:
        return datetime.fromisoformat(iso_str.strip().replace("Z", "+00:00")).astimezone(WIB)
    except Exception:
        return None


def iso_to_wib_time(iso_str):
    """ISO 8601 UTC string -> HH:MM in WIB."""
    dt = _iso_to_wib(iso_str)
    return dt.strftime("%H:%M") if dt else None


def iso_to_wib_date(iso_str):
    """ISO 8601 UTC string -> DD/MM/YYYY in WIB."""
    dt = _iso_to_wib(iso_str)
    return dt.strftime("%d/%m/%Y") if dt else None


# ==============================
# TIME VALIDATOR
# ==============================
def is_valid_match_time(text):
    """True only for HH:MM within valid clock range."""
    text = str(text).strip()
    if not re.fullmatch(r"\d{2}:\d{2}", text):
        return False
    hh, mm = int(text[:2]), int(text[3:])
    return 0 <= hh <= 23 and 0 <= mm <= 59


# ==============================
# TIME EXTRACTION — all strategies in order
# ==============================
def extract_time_from_card(match_element):
    # Strategy 1: <time datetime="..."> ISO attribute
    try:
        for el in match_element.find_elements(By.XPATH, ".//time[@datetime]"):
            dt_attr = el.get_attribute("datetime") or ""
            if "T" in dt_attr:
                result = iso_to_wib_time(dt_attr)
                if result:
                    logging.info(f"TIME via <time datetime> ISO: {dt_attr} → {result} WIB")
                    return result
    except StaleElementReferenceException:
        pass
    except Exception as e:
        logging.debug(f"Strategy 1 error: {e}")
    # Strategy 2: data-testid attributes
    try:
        for testid in ["match-kickoff-time", "kickoff-time", "match-time", "fixture-time"]:
            for el in match_element.find_elements(By.XPATH, f".//*[@data-testid='{testid}']"):
                t = el.text.strip()
                if is_valid_match_time(t):
                    logging.info(f"TIME via data-testid={testid}: {t}")
                    return t
    except Exception as e:
        logging.debug(f"Strategy 2 error: {e}")
    # Strategy 3: aria-label on the card
    try:
        label = match_element.get_attribute("aria-label") or ""
        t = re.search(r"\b(\d{2}:\d{2})\b", label)
        if t and is_valid_match_time(t.group(1)):
            logging.info(f"TIME via card aria-label: {t.group(1)}")
            return t.group(1)
    except Exception as e:
        logging.debug(f"Strategy 3 error: {e}")
    # Strategy 4: leaf text nodes, strict HH:MM only
    try:
        leaf_nodes = match_element.find_elements(
            By.XPATH,
            ".//*[not(*) and string-length(normalize-space(text()))=5 and contains(text(),':')]"
        )
        for el in leaf_nodes:
            t = el.text.strip()
            if is_valid_match_time(t):
                logging.info(f"TIME via leaf text: {t}")
                return t
    except Exception as e:
        logging.debug(f"Strategy 4 error: {e}")
    logging.warning("TIME not found in card")
    return "Unknown"


# ==============================
# DATE EXTRACTION from card
# ==============================
def extract_date_from_card(match_element, text_lines):
    # Strategy 1: ISO datetime attribute
    try:
        for el in match_element.find_elements(By.XPATH, ".//time[@datetime]"):
            dt_attr = el.get_attribute("datetime") or ""
            if "T" in dt_attr:
                result = iso_to_wib_date(dt_attr)
                if result:
                    return result
    except Exception:
        pass
    # Strategy 2: text line DD/MM/YYYY
    for l in text_lines:
        if re.match(r"^\d{2}/\d{2}/\d{4}$", l):
            return l
    # Strategy 3: relative date words
    today = today_wib()
    for l in text_lines:
        low = l.lower()
        if low == "today":
            return today.strftime("%d/%m/%Y")
        elif low == "tomorrow":
            return (today + timedelta(days=1)).strftime("%d/%m/%Y")
    return "Unknown"


# ==============================
# PARSER
# ==============================
def parse_match_card(match):
    try:
        lines = [l.strip() for l in match.text.strip().split("\n") if l.strip()]
        if len(lines) < 2:
            return None
        home, away = lines[0], lines[1]
        skip_keywords = ["advertisement", "sign in", "follow", "subscribe", "download"]
        if any(kw in home.lower() for kw in skip_keywords):
            return None
        if len(home) < 2 or len(away) < 2:
            return None
        return {
            "Home Team": home,
            "Away Team": away,
            "Date": extract_date_from_card(match, lines),
            "Time": extract_time_from_card(match),
        }
    except StaleElementReferenceException:
        logging.warning("Stale element skipped")
        return None
    except Exception as e:
        logging.error(f"Parse error: {e}")
        return None


# ==============================
# SCRAPE — with lazy-load wait
# ==============================
def scrape_competition(driver, name, url):
    logging.info(f"Scraping {name} → {url}")
    driver.get(url)
    try:
        WebDriverWait(driver, 30).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "a[href*='/match/']"))
        )
    except TimeoutException:
        logging.error(f"Timeout waiting for match cards on {name}")
        return []
    time.sleep(3)
    last_count, stale_rounds = 0, 0
    for scroll_round in range(20):
        driver.execute_script("window.scrollBy(0, 800)")
        time.sleep(2.0)
        current_count = len(driver.find_elements(By.CSS_SELECTOR, "a[href*='/match/']"))
        logging.info(f"Scroll {scroll_round+1}: {current_count} cards found")
        if current_count == last_count:
            stale_rounds += 1
            if stale_rounds >= 3:
                break
        else:
            stale_rounds, last_count = 0, current_count
    driver.execute_script("window.scrollTo(0, 0)")
    time.sleep(1)
    matches = driver.find_elements(By.CSS_SELECTOR, "a[href*='/match/']")
    logging.info(f"Total match elements collected for {name}: {len(matches)}")
    results, seen_keys = [], set()
    for m in matches:
        try:
            parsed = parse_match_card(m)
        except Exception as e:
            logging.warning(f"Card parse failed: {e}")
            continue
        if not parsed:
            continue
        dedup_key = (parsed["Home Team"], parsed["Away Team"], parsed["Date"])
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        parsed["Competition"] = name
        results.append(parsed)
    logging.info(f"{name}: {len(results)} unique fixtures parsed")
    return results


# ==============================
# DATE NORMALIZATION (fallback for text dates)
# ==============================
def normalize_date(d):
    today = today_wib()
    d = str(d).lower().strip()
    if d == "today":
        return today.strftime("%d/%m/%Y")
    elif d == "tomorrow":
        return (today + timedelta(days=1)).strftime("%d/%m/%Y")
    elif d == "yesterday":
        return (today - timedelta(days=1)).strftime("%d/%m/%Y")
    return d


# ==============================
# GET DATA
# ==============================
def get_data():
    driver = get_driver()
    all_data = []
    try:
        for name, url in COMPETITIONS.items():
            try:
                all_data.extend(scrape_competition(driver, name, url))
            except Exception as e:
                logging.error(f"{name} scrape error: {e}")
    finally:
        driver.quit()
    if not all_data:
        logging.warning("No data collected from any competition.")
        return pd.DataFrame()
    df = pd.DataFrame(all_data)
    df["VS"] = "VS"
    df["Date"] = df["Date"].apply(normalize_date)
    before = len(df)
    df = df[df["Time"].apply(is_valid_match_time)]
    logging.info(f"Time filter: kept {len(df)} of {before} rows")
    return df


# ==============================
# MERGE LOGOS
# ==============================
def merge_logos(df):
    try:
        logos = pd.read_csv(LOGO_SHEET_CSV)
        team_col = [c for c in logos.columns if "team" in c.lower()][0]
        logo_col = [c for c in logos.columns if "logo" in c.lower()][0]
        logos = logos[[team_col, logo_col]].rename(columns={team_col: "Team", logo_col: "Logo"})
        df = df.merge(logos, left_on="Home Team", right_on="Team", how="left")
        df.rename(columns={"Logo": "Home Team Logo"}, inplace=True)
        df.drop(columns=["Team"], inplace=True)
        df = df.merge(logos, left_on="Away Team", right_on="Team", how="left")
        df.rename(columns={"Logo": "Away Team Logo"}, inplace=True)
        df.drop(columns=["Team"], inplace=True)
        logging.info("Logos merged.")
    except Exception as e:
        logging.warning(f"Logo merge failed: {e}")
        df["Home Team Logo"] = ""
        df["Away Team Logo"] = ""
    return df


# ==============================
# CLASSIFY CLUB SIZE / MATCH TYPE
# ==============================
# Names go through the same alias matching as send_alerts.py, so
# "Liverpool FC", "Inter", "Atlético de Madrid", "Tottenham Hotspur" all count.
from send_alerts import canonical

BIG_CLUBS = {canonical(c) for c in [
    "real madrid", "barcelona", "atletico madrid",
    "arsenal", "chelsea", "tottenham", "manchester united",
    "manchester city", "liverpool",
    "inter milan", "ac milan", "napoli", "juventus",
    "bayern munich", "paris saint germain",
]}


def classify_club(team_name: str) -> str:
    return "Big Club" if canonical(team_name) in BIG_CLUBS else "Small Club"


def add_club_classification(df: pd.DataFrame) -> pd.DataFrame:
    df["Home Club Type"] = df["Home Team"].apply(classify_club)
    df["Away Club Type"] = df["Away Team"].apply(classify_club)
    logging.info("Club classification columns added.")
    return df


def add_match_type(df: pd.DataFrame) -> pd.DataFrame:
    """'Big Match' when both clubs are Big Clubs, else 'Non Big Match'."""
    df["Match Type"] = df.apply(
        lambda row: "Big Match"
        if row["Home Club Type"] == "Big Club" and row["Away Club Type"] == "Big Club"
        else "Non Big Match",
        axis=1
    )
    logging.info("Match type column added.")
    return df


# ==============================
# GOOGLE SHEETS
# ==============================
def _credentials(scope):
    """GitHub Actions: GOOGLE_CREDS secret. Locally: credentials.json."""
    if os.environ.get("GOOGLE_CREDS"):
        return Credentials.from_service_account_info(json.loads(os.environ["GOOGLE_CREDS"]), scopes=scope)
    return Credentials.from_service_account_file(CREDENTIALS_PATH, scopes=scope)


def upload_to_sheets(df):
    scope = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    client = gspread.authorize(_credentials(scope))
    ws = client.open_by_url(FIXTURES_SHEET_URL).sheet1
    df = df.fillna("").astype(str)
    values = [df.columns.tolist()] + df.values.tolist()
    # Overwrite first, then clear leftover rows, so the sheet is never empty
    # while send_alerts.py might be reading it.
    ws.update(values=values, range_name="A1")
    if ws.row_count > len(values) + 1:
        # Drop leftover rows (also keeps the grid from growing to 100k+ empty rows).
        ws.resize(rows=len(values) + 1)
    logging.info(f"Uploaded {len(df)} rows to Google Sheets.")


# ==============================
# SAFE RUN
# ==============================
def safe_run(max_retries=3, dry_run=False):
    for attempt in range(1, max_retries + 1):
        try:
            df = get_data()
            if not df.empty:
                df = merge_logos(df)
                df = add_club_classification(df)
                df = add_match_type(df)
                if dry_run:
                    out = os.path.join(BASE_DIR, "fixtures_preview.csv")
                    df.to_csv(out, index=False, encoding="utf-8-sig")
                    logging.info(f"DRY RUN: saved {len(df)} rows to {out} (Google Sheets not touched)")
                else:
                    upload_to_sheets(df)
                logging.info(f"✅ SUCCESS on attempt {attempt}")
                return
            logging.warning(f"Attempt {attempt}: empty dataframe.")
        except Exception as e:
            logging.error(f"Attempt {attempt} failed: {e}")
        if attempt < max_retries:
            logging.info("Retrying in 15s...")
            time.sleep(15)
    logging.error("❌ ALL RETRIES FAILED")
    raise SystemExit(1)  # mark the GitHub Actions run as failed


if __name__ == "__main__":
    import sys
    # python scraper.py --dry-run  -> save fixtures_preview.csv, no Google credentials needed
    safe_run(dry_run="--dry-run" in sys.argv)
