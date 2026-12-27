#!/usr/bin/env python3
"""
HYPE Monitor Local Production Server (Stdlib Only)
- Serves static dashboard files (index.html, live_data.json, evals/*.json)
- GET /api/live          -> returns cached live_data.json (or fetches if missing)
- GET /api/live?refresh=1 -> executes fetch_live_data.fetch_all() live & updates live_data.json
"""

import json
import os
import sys
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
LIVE_JSON_PATH = os.path.join(ROOT_DIR, "live_data.json")
sys.path.insert(0, ROOT_DIR)
import fetch_live_data  # noqa: E402


class HypeMonitorHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT_DIR, **kwargs)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/live":
            qs = urllib.parse.parse_qs(parsed.query)
            force_refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            try:
                if force_refresh or not os.path.exists(LIVE_JSON_PATH):
                    payload = fetch_live_data.fetch_all()
                    with open(LIVE_JSON_PATH, "w", encoding="utf-8") as f:
                        json.dump(payload, f, indent=2, ensure_ascii=False)
                        f.write("\n")
                else:
                    with open(LIVE_JSON_PATH, "r", encoding="utf-8") as f:
                        payload = json.load(f)
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                err = json.dumps({"error": str(exc)}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return
        super().do_GET()


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    server = ThreadingHTTPServer(("127.0.0.1", port), HypeMonitorHandler)
    print(f"HYPE Monitor server running at http://localhost:{port}/index.html", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
