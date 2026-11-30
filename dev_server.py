"""
dev_server.py: run the web app on your PC for testing.

    python dev_server.py        -> open http://localhost:8000 in Chrome

Serves webapp/ and handles POST /api/subscribe (online, apps_script/Code.gs
does this job). Push only works on https:// or http://localhost, so to test on
a phone you need the online version.
"""
import json
import logging
import os
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import send_alerts  # reuses Google auth + sheet URL (and truststore fix)
import push_store

PORT = 8000
WEBAPP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp")


class Handler(SimpleHTTPRequestHandler):
    extensions_map = {**SimpleHTTPRequestHandler.extensions_map,
                      ".webmanifest": "application/manifest+json", ".js": "text/javascript"}

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=WEBAPP, **kw)

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_POST(self):
        if self.path != "/api/subscribe":
            return self.send_error(404)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 10_000:
                raise ValueError("request too large")
            body = json.loads(self.rfile.read(length) or b"{}")
            sheet = send_alerts.get_gspread_client().open_by_url(send_alerts.SUBSCRIBERS_SHEET_URL)
            if body.get("action") == "unsubscribe":
                push_store.delete(sheet, [body.get("subscription", {}).get("endpoint")])
            else:
                push_store.upsert(sheet, body.get("subscription"), body.get("clubs"), body.get("prefs"))
            logging.info(f"{body.get('action')}: clubs={body.get('clubs')}")
            self._json(200, {"ok": True})
        except Exception as e:
            logging.error(f"subscribe failed: {e}")
            self._json(400, {"ok": False, "error": str(e)})

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError:
            pass  # browser closed/reloaded before the answer arrived


if __name__ == "__main__":
    print(f"Kickoff Alerts web app: http://localhost:{PORT}   (Ctrl+C to stop)")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
