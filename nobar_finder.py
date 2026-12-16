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
from build_nobar import EXCLUDE, JABODETABEK as JAB_WORD, in_jabodetabek

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

APIFY_ACTOR = "apify~instagram-hashtag-scraper"
MAX_ITEMS = int(os.environ.get("NOBAR_MAX_ITEMS") or 180)   # hard cap per run (cost: ~$0.4)
POST_MAX_AGE_DAYS = 6
LOOKAHEAD_DAYS = 6
BATCH = 15                     # compact JSON per post, so more posts fit in one request
GH_MODEL = os.environ.get("GITHUB_MODEL", "openai/gpt-4o-mini")
GEMINI_MODELS = ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"]

NOBAR_TAB, META_TAB = "nobar", "nobar_meta"
HEADER = ["Approved", "Home", "Away", "Competition", "Date", "Kickoff WIB", "Open Gate WIB", "City",
          "Venue", "Venue Type", "Address", "Organiser", "Price", "Instagram Post", "Caption", "Found At", "Status",
          "Lat", "Lng", "Geo"]   # Geo = how precise Lat/Lng is: venue / street / area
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
    body = {"model": GH_MODEL, "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]}
    last = None
    # The 2026 API reference sends a newer version header; try it first, then the classic one.
    for version in ("2026-03-10", "2022-11-28"):
        r = requests.post("https://models.github.ai/inference/chat/completions",
                          headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                                   "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": version,
                                   "Content-Type": "application/json"},
                          json=body, timeout=120)
        try:
            return _response_json(r, f"GitHub Models (api {version})")["choices"][0]["message"]["content"]
        except (RuntimeError, KeyError, IndexError, TypeError) as e:
            last = e
    raise RuntimeError(str(last))


_GEMINI_OK = None   # model that worked in this run


def _gemini_candidates(key):
    """Stable free-tier text models first: gemini-X-flash-lite, then gemini-X-flash, newest version
    first. Preview / experimental / special models (no free quota) only as a last resort."""
    r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                     headers={"x-goog-api-key": key}, params={"pageSize": 200}, timeout=60)
    names = [m["name"].split("/", 1)[-1] for m in _response_json(r, "Gemini list").get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    stable = []
    for n in names:
        m = re.fullmatch(r"gemini-(\d+(?:\.\d+)?)-flash(-lite)?", n)
        if m:
            stable.append((float(m.group(1)), 1 if m.group(2) else 0, n))
    stable = [n for _, _, n in sorted(stable, reverse=True)]
    rest = [n for n in names if n not in stable and "flash" in n
            and not re.search(r"image|tts|audio|live|exp|preview|omni|thinking", n)]
    return stable + rest


def _gemini_call(key, model, prompt):
    return requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                         headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                         json={"contents": [{"parts": [{"text": SYSTEM + "\n\n" + prompt}]}],
                               "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}},
                         timeout=120)


def _gemini_llm(prompt):
    """Try the model that worked before, else each available flash model; follow Google's
    'please use models/X' hint when a model is retired for new users."""
    global _GEMINI_OK
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("no GEMINI_API_KEY")
    queue = [_GEMINI_OK] if _GEMINI_OK else _gemini_candidates(key)
    tried, last = set(), ""
    while queue:
        model = queue.pop(0)
        if not model or model in tried:
            continue
        tried.add(model)
        r = _gemini_call(key, model, prompt)
        if r.status_code in (400, 403, 404, 429):   # 429 = this model's quota; others have their own
            last = f"{model} HTTP {r.status_code}: {r.text[:160]}"
            hint = re.search(r"use models/([\w.\-]+)", r.text)
            if hint:
                queue.insert(0, hint.group(1))
            continue
        text = _response_json(r, f"Gemini {model}")["candidates"][0]["content"]["parts"][0]["text"]
        if _GEMINI_OK != model:
            logging.info(f"Gemini model: {model}")
        _GEMINI_OK = model
        return text
    raise RuntimeError(f"Gemini: no model worked ({len(tried)} tried); last: {last}")


def ask_llm(prompt):
    errors = {}
    for name, fn in (("gemini", _gemini_llm), ("github", _github_llm)):
        for attempt in range(2):
            try:
                return _json_from(fn(prompt)), name
            except Exception as e:
                errors[name] = re.sub(r"\s+", " ", str(e))
                time.sleep(5)
    # one short line per engine, so both reasons fit in the sheet report
    raise RuntimeError(" || ".join(f"{k}: {v[:260]}" for k, v in errors.items()))


# ---------------------------------------------------------------- pre-extract (plain code, no AI)
# Do the easy work in code so the AI gets a small JSON instead of long captions:
# fewer posts, fewer tokens, fewer requests -> far below any free quota.
_VENUE = re.compile(r"(?:📍|📌|🏠|🏟️?|(?:venue|lokasi|tempat|location|place)\s*[:：-])\s*([^\n#]{3,90})", re.I)
_PRICE = re.compile(r"((?:htm|harga|tiket|ticket|min\.?\s*spend|presale|ots)[^\n]{0,45}|\b\d{2,3}\s?k\b[^\n]{0,30}|\bgratis\b|\bfree\b)", re.I)
_KO = re.compile(r"(?:k\.?o\.?|kick[\s-]?off)\s*[:：]?\s*(\d{1,2}[.:]\d{2})", re.I)
_OG = re.compile(r"(?:o\.?g\.?|open\s*gate|start)\s*[:：]?\s*(\d{1,2}[.:]\d{2})", re.I)


def _team_variants(team):
    c = s.canonical(team)
    v = {s._norm(team), c}
    v |= {a for a, club in s._ALIAS_TO_CLUB.items() if club == c and len(a) >= 3}
    v |= {w for w in c.split() if len(w) >= 5 and w not in ("united", "madrid", "milan", "city")}
    return {x for x in v if x}


def pre_extract(post, fixtures):
    """-> compact dict with the fixture ids this caption can be about + code-found hints."""
    cap = post["caption"]
    norm = " " + s._norm(cap) + " "
    hits = []
    # Long names also match inside glued words ("FCBarcelona"); short ones need whole words.
    has = lambda v: (v in norm) if len(v) >= 7 else (f" {v} " in norm)
    for f in fixtures:
        h = any(has(v) for v in _team_variants(f["home"]))
        a = any(has(v) for v in _team_variants(f["away"]))
        if h or a:
            hits.append((h and a, f["id"]))
    both = [fid for ok, fid in hits if ok]
    fids = both or [fid for _, fid in hits]
    city = JAB_WORD.search(f"{cap} {post['location']}")
    venue = _VENUE.search(cap)
    price = _PRICE.search(cap)
    ko, og = _KO.search(cap), _OG.search(cap)
    text = re.sub(r"#\w+", " ", cap)
    text = re.sub(r"\s+", " ", text).strip()
    return {"fixtures": fids,
            "venue": venue.group(1).strip(" :-·|") if venue else "",
            "city": city.group(0) if city else "",
            "price": price.group(1).strip() if price else "",
            "kickoff": ko.group(1).replace(".", ":") if ko else "",
            "open_gate": og.group(1).replace(".", ":") if og else "",
            # code already found venue + city -> the AI only needs a short check text
            "text": text[:240] if (venue and city) else text[:420]}


def rule_items(posts, offset=0):
    """No-AI fallback: clear posts (one fixture, venue + Jabodetabek city found) -> review queue."""
    out = []
    for i, p in enumerate(posts):
        h = p["hints"]
        if len(h["fixtures"]) == 1 and h["venue"] and h["city"]:
            out.append({"caption": f"C{offset + i + 1}", "fixture": h["fixtures"][0], "venue": h["venue"],
                        "city": h["city"], "address": "", "venue_type": "other", "price": h["price"],
                        "open_gate": h["open_gate"], "organiser": "@" + p["owner"], "confident": False})
    return out


def build_prompt(fixtures, posts):
    wanted = {fid for p in posts for fid in p.get("hints", {}).get("fixtures", [])} or {f["id"] for f in fixtures}
    fx = {f["id"]: f"{f['home']} vs {f['away']}, {f['date']} {f['time']} WIB" for f in fixtures if f["id"] in wanted}
    data = [{"id": f"C{i + 1}", "by": p["owner"], "loc_tag": p["location"],
             **({k: v for k, v in p["hints"].items() if v} if p.get("hints") else {"text": p["caption"][:420]})}
            for i, p in enumerate(posts)]
    return f"""Fixtures: {json.dumps(fx, ensure_ascii=False)}
Posts (code already pre-filled "fixtures"/"venue"/"city"/"price"/"kickoff"/"open_gate" where it could;
check them against "text" and fix or fill them):
{json.dumps(data, ensure_ascii=False)}

For every post that announces an UPCOMING nobar for one of the fixtures, return one item per fixture it
covers (a venue showing two matches = two items). Skip recaps, past matches and non-announcements.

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


# ---------------------------------------------------------------- venue coordinates (free)
# OpenStreetMap Nominatim, limited to a box around Jabodetabek. Usage policy: at most
# 1 request/second and an identifying User-Agent (no personal data in it).
NOMINATIM = "https://nominatim.openstreetmap.org/search"
JABO_VIEWBOX = "106.40,-5.95,107.30,-6.80"
UA = {"User-Agent": "BallHead-nobar-finder/1.0 (+https://github.com/kiral001/football-scraper)"}


def _clean_addr(a):
    a = re.sub(r"\b(no|nomor)\.?\s*\d+\w*", " ", a, flags=re.I)        # house numbers confuse the search
    a = re.sub(r"\bjl\.?\s*", "Jalan ", a, flags=re.I)
    a = re.sub(r"\b(RT|RW)\.?\s*\d+(/\d+)?", " ", a, flags=re.I)
    return re.sub(r"\s+", " ", a).strip(" ,.-")


def _nominatim(q):
    try:
        r = requests.get(NOMINATIM, headers=UA, timeout=30, params={
            "q": q, "format": "json", "limit": 1, "countrycodes": "id", "viewbox": JABO_VIEWBOX, "bounded": 1})
        hits = r.json() if r.ok else []
    except (requests.RequestException, ValueError):
        hits = []
    time.sleep(1.1)   # Nominatim policy: max 1 request per second
    return (f"{float(hits[0]['lat']):.5f}", f"{float(hits[0]['lon']):.5f}") if hits else None


def geocode(venue, address="", city=""):
    """-> (lat, lng, precision). Small cafes are often missing from OpenStreetMap, but streets
    and districts are there: try the venue, then its street, then its area."""
    city = "" if city == "Jabodetabek" else city
    addr = _clean_addr(address)
    area = city or next(iter(JAB_WORD.findall(address)), "")
    steps = [("venue", ", ".join(x for x in (venue, city) if x)),
             ("street", ", ".join(x for x in (addr, city) if x) if addr else ""),
             ("area", f"{area}, Indonesia" if area else "")]
    for precision, q in steps:
        if q:
            hit = _nominatim(q)
            if hit:
                return hit[0], hit[1], precision
    return "", "", ""


def _col(n):
    out = ""
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def ensure_header(ws):
    """Tabs made before Lat/Lng existed get the new columns."""
    if ws.row_values(1)[:len(HEADER)] != HEADER:
        if ws.col_count < len(HEADER):
            ws.add_cols(len(HEADER) - ws.col_count)
        ws.update(values=[HEADER], range_name="A1")


def backfill_coords(ws, limit=15):
    """Look up coordinates for earlier rows that have none (a few per run)."""
    c = HEADER.index("Lat") + 1
    n = 0
    for i, r in enumerate(ws.get_all_records(), start=2):
        if n >= limit:
            break
        if not r.get("Venue") or str(r.get("Lat") or "").strip():
            continue
        lat, lng, geo = geocode(str(r["Venue"]), str(r.get("Address") or ""), str(r.get("City") or ""))
        n += 1
        if lat:
            ws.update(values=[[lat, lng, geo]], range_name=f"{_col(c)}{i}:{_col(c + 2)}{i}", value_input_option="RAW")
    return n


SEEN_TAB = "nobar_seen"


def seen_tab(client):
    """Instagram posts already read by the AI (so they are never sent twice)."""
    sh = client.open_by_url(s.FIXTURES_SHEET_URL)
    try:
        return sh.worksheet(SEEN_TAB)
    except Exception:
        ws = sh.add_worksheet(title=SEEN_TAB, rows=2, cols=2)
        ws.update(values=[["Instagram Post", "Read At"]], range_name="A1")
        return ws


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
        # strip labels the AI/code sometimes copies along ("Tempat: Sejati Coffee", "📍 Venue - X")
        venue = re.sub(r"^[\W_]*(tempat|venue|lokasi|location|place|at|di)\s*[:：\-]\s*", "",
                       str(it.get("venue") or "").strip(), flags=re.I).strip(" :-·|")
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
                     "auto-approved" if auto else "perlu dicek", "", "", ""])   # Lat/Lng/Geo filled in main()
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
    ensure_header(ws)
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
    n_nobarlike = len(posts)
    logging.info(f"Apify returned {len(items)} posts; {len(posts)} recent nobar-like captions")

    # Plain-code pre-pass: skip posts seen in earlier runs and posts about no team playing soon.
    seen_ws = seen_tab(client)
    seen = set(seen_ws.col_values(1))
    fresh = [p for p in posts if p["url"] not in seen]
    for p in fresh:
        p["hints"] = pre_extract(p, fixtures)
    posts = [p for p in fresh if p["hints"]["fixtures"]]
    logging.info(f"{len(fresh)} not seen before; {len(posts)} mention a team playing soon -> sent to the AI")

    extracted, engines, llm_errors, done_urls = [], set(), [], []
    for i in range(0, len(posts), BATCH):
        chunk = posts[i:i + BATCH]
        try:
            data, engine = ask_llm(build_prompt(fixtures, chunk))
            engines.add(engine)
            done_urls += [p["url"] for p in chunk]
        except RuntimeError as e:
            logging.error(f"LLM batch {i // BATCH + 1} failed: {e}")
            llm_errors.append(str(e))
            extracted += rule_items(chunk, offset=i)      # no-AI fallback -> review queue
            engines.add("rules")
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
    n_requests = -(-len(posts) // BATCH) if posts else 0
    report = (f"{now:%d/%m %H:%M} WIB: {len(items)} posts, {n_nobarlike} nobar-like, {len(posts)} sent to AI "
              f"in {n_requests} request(s), {len(extracted)} read as nobar "
              f"({'/'.join(sorted(engines)) or 'no LLM'}), {len(rows)} new "
              f"({sum(r[0] is True for r in rows)} auto-approved). Dropped: "
              + ", ".join(f"{k} {v}" for k, v in dropped.items() if v)
              + (f" | LLM errors ({len(llm_errors)} batches): {llm_errors[0][:600]}" if llm_errors else ""))
    logging.info(report)
    for r in rows:
        logging.info(f"  + {r[1]} vs {r[2]} | {r[7]} | {r[8]} | {r[13]}")
    if dry:
        return
    if done_urls:
        seen_ws.append_rows([[u, now.strftime("%d/%m/%Y %H:%M")] for u in done_urls], value_input_option="RAW")
    for r in rows:   # map coordinates for the distance feature (free, OpenStreetMap)
        r[17], r[18], r[19] = geocode(r[8], r[10], r[7])
    if rows:
        first = len(ws.col_values(2)) + 1          # first empty row (column B = Home is always filled)
        ws.append_rows(rows, value_input_option="RAW")
        # Checkboxes only on the rows we just added (blank pre-made checkboxes count as rows).
        ws.spreadsheet.batch_update({"requests": [{"setDataValidation": {
            "range": {"sheetId": ws.id, "startRowIndex": first - 1, "endRowIndex": first - 1 + len(rows),
                      "startColumnIndex": 0, "endColumnIndex": 1},
            "rule": {"condition": {"type": "BOOLEAN"}, "showCustomUi": True}}}]})
    filled = backfill_coords(ws)   # older rows without coordinates (e.g. found before this feature)
    if filled:
        report += f" | coords looked up for {filled} older row(s)"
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
