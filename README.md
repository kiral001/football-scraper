# Football-Head

The **BallHead** app (Teman begadang nonton bola) and its alert system.

Free match reminders: OneFootball fixtures → Google Sheets → GitHub Actions →
Telegram / Gmail, ~15 min before kickoff, only to fans of the two teams.

## Files
- `scraper.py`: scrapes OneFootball daily, adds logos + Big/Small Club, writes the fixtures sheet
- `send_alerts.py`: every 15 min, alerts fans whose club is playing soon
- `.github/workflows/`: the two schedules (scrape daily 12:00 WIB, alerts 18:00–05:00 WIB)

## Setup
1. Push this folder to a **private** GitHub repo (never commit `credentials.json`).
2. Repo → Settings → Secrets and variables → Actions → add:
   `GOOGLE_CREDS` (whole credentials.json), `TELEGRAM_BOT_TOKEN`,
   `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD` (email is optional).
3. Share the **fixtures** and **subscribers** sheets with the service account email
   (`client_email` in credentials.json) as Editor. The **logo** sheet must be
   "Anyone with the link → Viewer" (it's read as a public CSV).
4. Actions tab → "Scrape fixtures" → Run workflow, to test.

## Web app (push notifications on phones)
- `webapp/`: the installable app. Readers pick clubs and turn on notifications.
- Subscriptions are saved to the `push_subs` tab of the subscribers sheet
  (locally by `dev_server.py`, online by `apps_script/Code.gs`).
- `send_alerts.py` pushes to them alongside Telegram/email.
- Keys: `vapid_keys.json` (never commit). Public key goes in `webapp/config.js`;
  private key goes in the GitHub secret `VAPID_PRIVATE_KEY`.
- Local: `python dev_server.py`, open http://localhost:8000 in Chrome, turn on
  notifications, then `python send_alerts.py --test-push` (sends to the newest device only).
- Phones need the app online over https (hosting + Apps Script deployment).
- Don't run plain `python send_alerts.py` locally while GitHub Actions is also running:
  both write `sent_log`, so a local run can mark matches as sent before GitHub alerts.

## Nobar list
- Curated in `data/nobar.csv` (from supporter-club / venue Instagram posts).
- `python build_nobar.py` writes `webapp/nobar.json` for the app's Nobar tab
  (drops malls, warkop, police venues and finished events). Re-upload `webapp/` after.
- `send_alerts.py` adds "📍 N nobar di <kota>" to app notifications from the same CSV.

## Local test (VS Code)
- `pip install -r requirements.txt`
- `python scraper.py --dry-run`: scrape only, saves `fixtures_preview.csv`, no credentials needed
- `python scraper.py`: scrape + write the fixtures sheet (needs `credentials.json`)
- `python send_alerts.py`: needs `credentials.json`; set `$env:TELEGRAM_BOT_TOKEN="..."`
  (and/or `GMAIL_ADDRESS` / `GMAIL_APP_PASSWORD`) in the terminal first
- Telegram "ID Telegram" must be the reader's numeric chat ID, not @username

## Notes
- Telegram readers must press **Start** on your bot once, or the bot can't message them.
- Club names readers type are matched via `CLUB_ALIASES` in `send_alerts.py`; add spellings there.
- `BIG_MATCH_ALERT_ALL = True` sends Big Match alerts to every subscriber.
- Free private-repo minutes: 2,000/month. The alert schedule uses about 1,300.
- Local run: put `credentials.json` next to `scraper.py`, then `python scraper.py`.
