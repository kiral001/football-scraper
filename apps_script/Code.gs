/**
 * Football-Head (BallHead app): subscribe endpoint for the web app (free, runs on your Google account).
 * Saves push subscriptions to the `push_subs` tab of the subscribers sheet
 * (same format as push_store.py).
 *
 * Deploy: script.google.com → New project → paste this → Deploy → New deployment
 *   → type "Web app", Execute as "Me", Who has access "Anyone" → Deploy
 *   → copy the /exec URL into webapp/config.js SUBSCRIBE_URL.
 */
const SUBSCRIBERS_SHEET_ID = "1e_cR5X9HCfszFVEbyq0VriX-KFjI0Wr6a9VIdHDV8Mo";
const TAB = "push_subs";
const HEADER = ["Endpoint", "Subscription", "Clubs", "Updated At", "Prefs"];

function cleanPrefs_(p) {
  p = p || {};
  return { big: !!p.big, nobar: p.nobar !== false, city: String(p.city || "").trim().slice(0, 40) };
}

function doPost(e) {
  const lock = LockService.getScriptLock();
  try {
    lock.waitLock(10000);
    const body = JSON.parse((e.postData && e.postData.contents) || "{}");
    const sub = body.subscription || {};
    const endpoint = String(sub.endpoint || "");
    const keys = sub.keys || {};
    if (endpoint.indexOf("https://") !== 0 || !keys.p256dh || !keys.auth) throw new Error("invalid push subscription");

    const ws = sheet_();
    const endpoints = ws.getRange(1, 1, Math.max(ws.getLastRow(), 1), 1).getValues().map(r => String(r[0]));
    const idx = endpoints.indexOf(endpoint); // 0-based; row = idx + 1

    if (body.action === "unsubscribe") {
      if (idx > 0) ws.deleteRow(idx + 1);
    } else {
      const clubs = (Array.isArray(body.clubs) ? body.clubs : [])
        .map(c => String(c).trim().slice(0, 60)).filter(Boolean).slice(0, 30);
      const row = [endpoint, JSON.stringify({ endpoint: endpoint, keys: { p256dh: keys.p256dh, auth: keys.auth } }),
                   clubs.join(", "), Utilities.formatDate(new Date(), "Asia/Jakarta", "dd/MM/yyyy HH:mm:ss"),
                   JSON.stringify(cleanPrefs_(body.prefs))];
      if (idx > 0) ws.getRange(idx + 1, 1, 1, 5).setValues([row]);
      else ws.appendRow(row);
    }
    return json_({ ok: true });
  } catch (err) {
    return json_({ ok: false, error: String(err.message || err) });
  } finally {
    lock.releaseLock();
  }
}

function doGet() {
  return json_({ ok: true, service: "Football-Head subscribe" });
}

function sheet_() {
  const ss = SpreadsheetApp.openById(SUBSCRIBERS_SHEET_ID);
  let ws = ss.getSheetByName(TAB);
  if (!ws) {
    ws = ss.insertSheet(TAB);
    ws.appendRow(HEADER);
  }
  if (ws.getRange(1, 5).getValue() !== "Prefs") ws.getRange(1, 1, 1, 5).setValues([HEADER]);
  // Plain text so Sheets never reformats the JSON or dates.
  ws.getRange("A:E").setNumberFormat("@");
  return ws;
}

function json_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
