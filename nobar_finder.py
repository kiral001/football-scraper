"""
nobar_finder.py: twice a week, find Jabodetabek nobar on Instagram and queue them for approval.

  1. FETCH  Apify's Instagram hashtag scraper (logged out, never your account) for
            Jabodetabek nobar hashtags + the clubs playing in the next days.
  2. READ   a free LLM (GitHub Models, Gemini as backup) turns each caption into
            match / venue / city / price, matched against our own fixtures.
  3. FILTER Jabodetabek only; no mall / warkop / police venues; upcoming matches only.
  4. QUEUE  new rows go to the `nobar` tab of the (public) fixtures sheet with an
            unticked "Approved" box, and the owner gets an email.
  The app shows a nobar as soon as its box is ticked (it reads the tab directly).

Env: APIFY_TOKEN, GITHUB_TOKEN (models: read), GEMINI_API_KEY (optional), GOOGLE_CREDS,
     GMAIL_ADDRESS + GMAIL_APP_PASSWORD (optional, for the email), FORCE=1 to ignore the
     "already ran today" guard, DRY_RUN=1 to print instead of writing.
"""
import json
import logging
import os
import re
import smtplib
import time
from datetime import datetime, timedelta
from email.mime.text import MIMEText

import requests

import send_alerts as s
from build_nobar import EXCLUDE, in_jabodetabek

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

APIFY_ACTOR = "apify~instagram-hashtag-scraper"
MAX_ITEMS = int(os.environ.get("NOBAR_MAX_ITEMS") or 180)   # hard cap per run (cost: ~$0.4)
POST_MAX_AGE_DAYS = 6
LOOKAHEAD_DAYS = 6
BATCH = 8
GH_MODEL = os.environ.get("GITHUB_MODEL", "openai/gpt-4o-mini")
GEMINI_MODELS = ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"]

NOBAR_TAB, META_TAB = "nobar", "nobar_meta"
HEADER = ["Approved", "Home", "Away", "Competition", "Date", "Kickoff WIB", "Open Gate WIB", "City",
          "Venue", "Venue Type", "Address", "Organiser", "Price", "Instagram Post", "Caption", "Found At", "Status"]
# Fully automatic: clear-cut rows are published straight away; unclear ones wait for a human.
AUTO_APPROVE = os.environ.get("NOBAR_AUTO_APPROVE", "1") != "0"
AUTO_OK_TYPES = {"cafe", "bar", "restaurant", "hotel", "stadium", "gor", "community"}

REGION_TAGS = ["nobarjakarta", "nobarjaksel", "nobarbekasi", "nobartangerang", "nobardepok",
               "nobarbogor", "nobarbintaro", "nobarbola"]
CLUB_TAGS = {
    "arsenal": "nobararsenal", "chelsea": "nobarchelsea", "liverpool": "nobarliverpool",
    "manchester city": "nobarmancity", "manchester united": "nobarmu", "tottenham": "nobarspurs",
    "real madrid": "nobarrealmadrid", "barcelona": "nobarbarca", "atletico madrid": "nobaratletico",
    "inter milan": "nobarinter", "ac milan": "nobarmilan", "juventus": "nobarjuve", "napoli": "nobarnapoli",
    "bayern munich": "nobarbayern", "paris saint germain": "nobarpsg",
}
NOBAR_WORDS = re.compile(r"nobar|nonbar|nonton bareng|screening|watch party|nobareng", re.I)
PHONE = re.compile(r"(\+?62|0)[\s\-.]?8[\d\s\-.]{7,13}\d")

SYSTEM = (
    "You read Indonesian Instagram captions that announce football watch parties (nobar). "
    "Answer with JSON only. Never guess: leave a field empty if the caption does not say it."
)


# ---------------------------------------------------------------- fixtures
def upcoming_fixtures(client, now):
    """Fixtures with at least one Big Club in the next LOOKAHEAD_DAYS -> list of dicts with an id."""
    out = []
    for r in s.load_fixtures(client):
        ko = s.parse_kickoff(r.get("Date", ""), r.get("Time", ""))
        if not ko or not (now <= ko <= now + timedelta(days=LOOKAHEAD_DAYS)):
            continue
        if r.get("Competition") == "TEST":
            continue
        if "Big Club" not in (r.get("Home Club Type"), r.get("Away Club Type")):
            continue
        out.append({"id": f"F{len(out) + 1}", "home": r["Home Team"], "away": r["Away Team"],
                    "comp": r.get("Competition", ""), "date": r["Date"], "time": r["Time"], "ko": ko})
    return out


def hashtags_for(fixtures, limit=14):
    tags = list(REGION_TAGS)
    for f in fixtures:
        for team in (f["home"], f["away"]):
            t = CLUB_TAGS.get(s.canonical(team))
            if t and t not in tags:
                tags.append(t)
    return tags[:limit]


# ---------------------------------------------------------------- fetch
def fetch_posts(tags):
    token = os.environ["APIFY_TOKEN"]
    per_tag = max(6, MAX_ITEMS // max(1, len(tags)))
    url = f"https://api.apify.com/v2/acts/{APIFY_ACTOR}/run-sync-get-dataset-items"
    try:
        r = requests.post(url, params={"maxItems": MAX_ITEMS, "timeout": 280},
                          headers={"Authorization": f"Bearer {token}"},
                          json={"hashtags": tags, "resultsLimit": per_tag}, timeout=320)
    except requests.RequestException as e:
        raise RuntimeError(f"Apify connection error ({type(e).__name__})") from None
    if r.status_code >= 400:
        raise RuntimeError(f"Apify HTTP {r.status_code}: {r.text[:300]}")
    items = r.json()
    return items if isinstance(items, list) else []


def recent_nobar_posts(items, now):
    posts, seen = [], set()
    for it in items:
        cap = str(it.get("caption") or "")
        url = it.get("url") or (f"https://www.instagram.com/p/{it['shortCode']}/" if it.get("shortCode") else "")
        if not url or url in seen or not NOBAR_WORDS.search(cap):
            continue
        ts = str(it.get("timestamp") or "")
        try:
            posted = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(s.WIB)
        except ValueError:
            posted = None
        if posted and posted < now - timedelta(days=POST_MAX_AGE_DAYS):
            continue
        seen.add(url)
        posts.append({"url": url, "caption": PHONE.sub("[nomor]", cap)[:1500],
                      "owner": it.get("ownerUsername") or "", "location": it.get("locationName") or "",
                      "posted": posted.strftime("%d/%m/%Y") if posted else ""})
    return posts


# ---------------------------------------------------------------- read (LLM)
def _json_from(text):
    """Parse the model's answer even if it is wrapped in ```json fences or has text around it."""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.I).strip()
    try:
        return json.loads(t)
    except ValueError:
        m = re.search(r"\{.*\}", t, re.S)
        if m:
            return json.loads(m.group(0))
        raise ValueError(f"no JSON in answer: {t[:160]!r}")


def _response_json(r, who):
    if r.status_code >= 400:
        raise RuntimeError(f"{who} HTTP {r.status_code}: {r.text[:200]}")
    try:
        return r.json()
    except ValueError:
        raise RuntimeError(f"{who} HTTP {r.status_code}, not JSON: {r.text[:200]!r}") from None


def _github_llm(prompt):
    r = requests.post("https://models.github.ai/inference/chat/completions",
                      headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                               "Accept": "application/vnd.github+json", "Content-Type": "application/json"},
                      json={"model": GH_MODEL, "temperature": 0, "response_format": {"type": "json_object"},
                            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]},
                      timeout=120)
    return _response_json(r, "GitHub Models")["choices"][0]["message"]["content"]


_GEMINI_MODEL = None


def _gemini_model(key):
    """Ask Google which models this key can use; prefer the newest 'flash' text model."""
    global _GEMINI_MODEL
    if _GEMINI_MODEL:
        return _GEMINI_MODEL
    r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                     headers={"x-goog-api-key": key}, params={"pageSize": 200}, timeout=60)
    names = [m["name"].split("/", 1)[-1] for m in _response_json(r, "Gemini list").get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    flash = [n for n in names if "flash" in n and not re.search(r"image|tts|audio|live|thinking|exp|preview|lite", n)]
    pick = next((m for m in GEMINI_MODELS if m in names), None) or (sorted(flash, reverse=True) or names or [None])[0]
    if not pick:
        raise RuntimeError("Gemini: no usable model for this key")
    _GEMINI_MODEL = pick
    logging.info(f"Gemini model: {pick}")
    return pick


def _gemini_llm(prompt):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("no GEMINI_API_KEY")
    model = _gemini_model(key)
    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                      headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                      json={"contents": [{"parts": [{"text": SYSTEM + "\n\n" + prompt}]}],
                            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}},
                      timeout=120)
    return _response_json(r, f"Gemini {model}")["candidates"][0]["content"]["parts"][0]["text"]


def ask_llm(prompt):
    errors = []
    for name, fn in (("github", _github_llm), ("gemini", _gemini_llm)):
        for attempt in range(2):
            try:
                return _json_from(fn(prompt)), name
            except Exception as e:
                errors.append(f"{name}: {e}")
                time.sleep(5)
    raise RuntimeError(" | ".join(errors)[:600])


def build_prompt(fixtures, posts):
    fx = "\n".join(f"{f['id']}: {f['home']} vs {f['away']}, {f['date']} {f['time']} WIB ({f['comp']})" for f in fixtures)
    caps = "\n\n".join(f"C{i + 1} (by @{p['owner']}, posted {p['posted']}, location tag: {p['location'] or '-'}):\n{p['caption']}"
                       for i, p in enumerate(posts))
    return f"""Upcoming fixtures (times in WIB):
{fx}

Captions:
{caps}

For every caption that announces an UPCOMING nobar for one of the fixtures above, return one item per
fixture it covers (a venue showing two matches = two items). Skip recaps, past matches, matches not in
the list, and posts that are not a nobar announcement.

Return JSON: {{"items": [{{"caption": "C1", "fixture": "F2", "venue": "", "city": "", "address": "",
"venue_type": "cafe|bar|restaurant|hotel|stadium|gor|community|mall|warkop|other", "price": "",
"open_gate": "HH:MM or empty", "organiser": "@handle of the organiser or poster", "confident": true}}]}}
- confident: true ONLY if the caption clearly names the venue, clearly announces an upcoming nobar of
  that exact fixture, and the location is clearly stated. Otherwise false.
- city: the Indonesian city or district written in the caption or location tag (e.g. Jakarta Selatan,
  Bekasi, Tangerang, Depok, Bogor, Bintaro). Empty if not stated.
- price: as written (e.g. "35K incl. minum", "Free", "Min. spend 50K"). Empty if not stated."""


# ---------------------------------------------------------------- sheet
def get_tabs(client):
    sh = client.open_by_url(s.FIXTURES_SHEET_URL)
    try:
        ws = sh.worksheet(NOBAR_TAB)
    except Exception:
        ws = sh.add_worksheet(title=NOBAR_TAB, rows=2, cols=len(HEADER))
        ws.update(values=[HEADER], range_name="A1")
    try:
        meta = sh.worksheet(META_TAB)
    except Exception:
        meta = sh.add_worksheet(title=META_TAB, rows=10, cols=2)
        meta.update(values=[["Last run", ""], ["Report", ""]], range_name="A1")
    return ws, meta


def ran_recently(meta, now, hours=20):
    try:
        last = datetime.strptime(meta.acell("B1").value or "", "%d/%m/%Y %H:%M").replace(tzinfo=s.WIB)
        return now - last < timedelta(hours=hours)
    except ValueError:
        return False


def to_rows(items, fixtures, posts, existing, now):
    fx = {f["id"]: f for f in fixtures}
    rows, dropped = [], {"no match": 0, "outside Jabodetabek": 0, "mall/warkop/police": 0, "duplicate": 0, "no venue": 0}
    for it in items:
        f = fx.get(str(it.get("fixture") or ""))
        try:
            p = posts[int(str(it.get("caption", "C0"))[1:]) - 1]
        except (ValueError, IndexError):
            p = None
        if not f or not p:
            dropped["no match"] += 1
            continue
        venue = str(it.get("venue") or "").strip()
        if not venue:
            dropped["no venue"] += 1
            continue
        city, addr = str(it.get("city") or "").strip(), str(it.get("address") or "").strip()
        vtype = str(it.get("venue_type") or "").strip()
        region_text = f"{city} {addr} {p['location']} {' '.join(re.findall(r'#(\w+)', p['caption']))}"
        if not in_jabodetabek(re.sub(r"(?i)nobar", " ", region_text)):
            dropped["outside Jabodetabek"] += 1
            continue
        if EXCLUDE.search(f"{venue} {vtype} {p['location']}") or vtype.lower() in ("mall", "warkop"):
            dropped["mall/warkop/police"] += 1
            continue
        key = f"{p['url']}|{f['home']}|{f['away']}"
        if key in existing:
            dropped["duplicate"] += 1
            continue
        existing.add(key)
        explicit_place = in_jabodetabek(f"{city} {addr} {p['location']}")
        auto = (AUTO_APPROVE and it.get("confident") is True and explicit_place
                and vtype.lower() in AUTO_OK_TYPES)
        rows.append([auto, f["home"], f["away"], f["comp"], f["date"], f["time"],
                     str(it.get("open_gate") or "")[:5], city or "Jabodetabek", venue[:80], vtype[:30], addr[:120],
                     str(it.get("organiser") or ("@" + p["owner"]))[:60], PHONE.sub("", str(it.get("price") or ""))[:80],
                     p["url"], p["caption"][:400], now.strftime("%d/%m/%Y %H:%M"),
                     "auto-approved" if auto else "perlu dicek"])
    return rows, dropped


def email_owner(rows, report):
    addr, pw = os.environ.get("GMAIL_ADDRESS"), os.environ.get("GMAIL_APP_PASSWORD")
    if not (addr and pw and rows):
        return
    line = lambda r: f"- {r[1]} vs {r[2]} ({r[4]} {r[5]}): {r[8]}, {r[7]}  {r[13]}"
    auto = [r for r in rows if r[0] is True]
    review = [r for r in rows if r[0] is not True]
    body = (f"Sudah tayang otomatis di BallHead ({len(auto)}):\n" + ("\n".join(map(line, auto)) or "-") +
            f"\n\nPerlu dicek ({len(review)}): centang 'Approved' kalau benar:\n" + ("\n".join(map(line, review)) or "-") +
            f"\n\nSalah? Hapus centang di tab '{NOBAR_TAB}':\n{s.FIXTURES_SHEET_URL}\n\n{report}")
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = (f"⚽ BallHead: {len(auto)} nobar tayang, {len(review)} perlu dicek", addr, addr)
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as srv:
            srv.starttls(); srv.login(addr, pw); srv.send_message(msg)
    except Exception as e:
        logging.error(f"email failed: {type(e).__name__}")


# ---------------------------------------------------------------- main
def main():
    now = datetime.now(s.WIB)
    dry = bool(os.environ.get("DRY_RUN"))
    client = s.get_gspread_client()
    ws, meta = get_tabs(client)
    if not os.environ.get("FORCE") and ran_recently(meta, now):
        logging.info("Already ran in the last 20 h; skipping (set FORCE=1 to run anyway).")
        return
    fixtures = upcoming_fixtures(client, now)
    if not fixtures:
        logging.info("No Big Club match in the next days; nothing to look for.")
        meta.update(values=[[now.strftime("%d/%m/%Y %H:%M")], ["no Big Club match ahead"]], range_name="B1:B2")
        return
    tags = hashtags_for(fixtures)
    logging.info(f"{len(fixtures)} fixtures; hashtags: {', '.join(tags)}")
    items = fetch_posts(tags)
    posts = recent_nobar_posts(items, now)
    logging.info(f"Apify returned {len(items)} posts; {len(posts)} recent nobar-like captions")

    extracted, engines, llm_errors = [], set(), []
    for i in range(0, len(posts), BATCH):
        chunk = posts[i:i + BATCH]
        try:
            data, engine = ask_llm(build_prompt(fixtures, chunk))
            engines.add(engine)
        except RuntimeError as e:
            logging.error(f"LLM batch {i // BATCH + 1} failed: {e}")
            llm_errors.append(str(e))
            continue
        for it in data.get("items", []):
            try:
                n = int(str(it.get("caption", "C0"))[1:])
                it["caption"] = f"C{i + n}"   # re-number to the global post index
            except ValueError:
                continue
            extracted.append(it)
        time.sleep(2)

    existing = {f"{r.get('Instagram Post')}|{r.get('Home')}|{r.get('Away')}" for r in ws.get_all_records()}
    rows, dropped = to_rows(extracted, fixtures, posts, existing, now)
    report = (f"{now:%d/%m %H:%M} WIB: {len(items)} posts, {len(posts)} nobar-like, {len(extracted)} read as nobar "
              f"({'/'.join(sorted(engines)) or 'no LLM'}), {len(rows)} new "
              f"({sum(r[0] is True for r in rows)} auto-approved). Dropped: "
              + ", ".join(f"{k} {v}" for k, v in dropped.items() if v)
              + (f" | LLM errors ({len(llm_errors)} batches): {llm_errors[0][:500]}" if llm_errors else ""))
    logging.info(report)
    for r in rows:
        logging.info(f"  + {r[1]} vs {r[2]} | {r[7]} | {r[8]} | {r[13]}")
    if dry:
        return
    if rows:
        first = len(ws.col_values(2)) + 1          # first empty row (column B = Home is always filled)
        ws.append_rows(rows, value_input_option="RAW")
        # Checkboxes only on the rows we just added (blank pre-made checkboxes count as rows).
        ws.spreadsheet.batch_update({"requests": [{"setDataValidation": {
            "range": {"sheetId": ws.id, "startRowIndex": first - 1, "endRowIndex": first - 1 + len(rows),
                      "startColumnIndex": 0, "endColumnIndex": 1},
            "rule": {"condition": {"type": "BOOLEAN"}, "showCustomUi": True}}}]})
    meta.update(values=[[now.strftime("%d/%m/%Y %H:%M")], [report[:900]]], range_name="B1:B2")
    email_owner(rows, report)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Logs need a GitHub login to read; leave the reason in the sheet so it is always visible.
        msg = f"FAILED {datetime.now(s.WIB):%d/%m %H:%M} WIB: {type(e).__name__}: {e}"
        logging.error(msg)
        try:
            _, meta = get_tabs(s.get_gspread_client())
            meta.update(values=[[msg[:900]]], range_name="B2")   # not B1: a failed run must not block retries
        except Exception:
            pass
        raise
