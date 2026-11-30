"""
push_store.py
=============
Web-app push subscribers, stored in the `push_subs` tab of the subscribers sheet.
Same format as apps_script/Code.gs writes online:

  Endpoint | Subscription (JSON) | Clubs (comma separated) | Updated At | Prefs (JSON)

Prefs: {"big": bool (every Big Match), "nobar": bool (nobar line in alert), "city": str}
"""
import json
from datetime import datetime, timedelta, timezone

import gspread

PUSH_TAB = "push_subs"
HEADER = ["Endpoint", "Subscription", "Clubs", "Updated At", "Prefs"]
DEFAULT_PREFS = {"big": False, "nobar": True, "city": ""}


def clean_prefs(p):
    p = p if isinstance(p, dict) else {}
    return {"big": bool(p.get("big", False)), "nobar": bool(p.get("nobar", True)),
            "city": str(p.get("city") or "").strip()[:40]}
WIB = timezone(timedelta(hours=7))


def get_ws(sheet, create=True):
    try:
        return sheet.worksheet(PUSH_TAB)
    except gspread.exceptions.WorksheetNotFound:
        if not create:
            return None
        ws = sheet.add_worksheet(title=PUSH_TAB, rows=1000, cols=len(HEADER))
        ws.append_row(HEADER)
        return ws


def load(sheet):
    """-> list of {"endpoint", "subscription": dict, "clubs": str, "prefs": dict}"""
    ws = get_ws(sheet, create=False)
    if ws is None:
        return []
    out = []
    for r in ws.get_all_records():
        try:
            sub = json.loads(r.get("Subscription") or "")
        except ValueError:
            continue
        try:
            prefs = clean_prefs(json.loads(r.get("Prefs") or "{}"))
        except ValueError:
            prefs = dict(DEFAULT_PREFS)
        if sub.get("endpoint"):
            out.append({"endpoint": sub["endpoint"], "subscription": sub,
                        "clubs": str(r.get("Clubs") or ""), "prefs": prefs})
    return out


def _validate(sub):
    keys = (sub or {}).get("keys") or {}
    ep = str((sub or {}).get("endpoint") or "")
    if not ep.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise ValueError("invalid push subscription")
    return ep


def upsert(sheet, sub, clubs, prefs=None):
    ep = _validate(sub)
    clubs = [str(c).strip()[:60] for c in (clubs or []) if str(c).strip()][:30]
    row = [ep, json.dumps({"endpoint": ep, "keys": sub["keys"]}), ", ".join(clubs),
           datetime.now(WIB).strftime("%d/%m/%Y %H:%M:%S"), json.dumps(clean_prefs(prefs))]
    ws = get_ws(sheet)
    if ws.row_values(1)[:5] != HEADER:  # tab made before Prefs existed
        ws.update(values=[HEADER], range_name="A1:E1")
    endpoints = ws.col_values(1)
    if ep in endpoints:
        n = endpoints.index(ep) + 1
        ws.update(values=[row], range_name=f"A{n}:E{n}")
    else:
        ws.append_row(row)


def delete(sheet, endpoints):
    """Remove subscriptions (unsubscribed, or expired: push service said 404/410)."""
    endpoints = set(endpoints)
    ws = get_ws(sheet, create=False)
    if ws is None or not endpoints:
        return 0
    col = ws.col_values(1)
    rows = [i + 1 for i, ep in enumerate(col) if i > 0 and ep in endpoints]
    for n in sorted(rows, reverse=True):  # bottom-up so row numbers stay valid
        ws.delete_rows(n)
    return len(rows)
