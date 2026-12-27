#!/usr/bin/env python3
"""
HYPE Monitor Local Production Server (Stdlib Only)
- Serves static dashboard files (index.html, live_data.json, evals/*.json)
- GET /api/live           -> returns cached live_data.json; auto-refreshes if missing or older than TTL
- GET /api/live?refresh=1 -> executes fetch_live_data.fetch_all() live & atomically updates live_data.json
- GET /api/health         -> returns snapshot freshness, TTL, and per-source health summary
"""

import datetime
import json
import os
import sys
import threading
import time
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
LIVE_JSON_PATH = os.path.join(ROOT_DIR, "live_data.json")
CACHE_TTL_SECONDS = max(30, int(os.environ.get("HYPE_CACHE_TTL", "600")))
_REFRESH_LOCK = threading.Lock()

sys.path.insert(0, ROOT_DIR)
import fetch_live_data  # noqa: E402


def _read_cached_snapshot():
    if not os.path.exists(LIVE_JSON_PATH):
        return None
    try:
        with open(LIVE_JSON_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("meta"), dict):
            return data
    except Exception:
        return None
    return None


def _snapshot_age_seconds(payload):
    if not isinstance(payload, dict):
        return None
    as_of = (payload.get("meta") or {}).get("asOf")
    if isinstance(as_of, str) and as_of:
        try:
            dt = datetime.datetime.fromisoformat(as_of.replace("Z", "+00:00"))
            age = (datetime.datetime.now(datetime.timezone.utc) - dt).total_seconds()
            return max(0.0, age)
        except ValueError:
            pass
    if os.path.exists(LIVE_JSON_PATH):
        try:
            return max(0.0, time.time() - os.path.getmtime(LIVE_JSON_PATH))
        except OSError:
            return None
    return None


def get_live_payload(force_refresh=False):
    cached = _read_cached_snapshot()
    age = _snapshot_age_seconds(cached)
    needs_refresh = force_refresh or cached is None or age is None or age > CACHE_TTL_SECONDS
    if not needs_refresh:
        return cached, False

    with _REFRESH_LOCK:
        # Re-check after acquiring lock in case another request just refreshed
        cached = _read_cached_snapshot()
        age = _snapshot_age_seconds(cached)
        if not force_refresh and cached is not None and age is not None and age <= CACHE_TTL_SECONDS:
            return cached, False

        try:
            fresh = fetch_live_data.fetch_all()
            if (fresh.get("meta") or {}).get("source", "").endswith("Unavailable"):
                raise RuntimeError("All upstream sources returned unavailable")
            fetch_live_data.write_json_atomic(LIVE_JSON_PATH, fresh)
            return fresh, True
        except Exception as exc:
            if cached is not None:
                fallback = json.loads(json.dumps(cached))
                fallback.setdefault("meta", {})
                fallback["meta"]["serveNotice"] = f"自动刷新失败，当前展示缓存快照 ({exc})"
                fallback["meta"]["refreshError"] = str(exc)
                return fallback, False
            raise


class HypeMonitorHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT_DIR, **kwargs)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _send_json(self, status_code, obj):
        body = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/health":
            cached = _read_cached_snapshot()
            age = _snapshot_age_seconds(cached)
            meta = (cached or {}).get("meta") or {}
            source_health = meta.get("sourceHealth") or {}
            degraded = [k for k, v in source_health.items() if isinstance(v, dict) and v.get("status") != "ok"]
            self._send_json(
                200,
                {
                    "status": "degraded" if (cached is None or degraded or (age is not None and age > CACHE_TTL_SECONDS)) else "ok",
                    "asOf": meta.get("asOf"),
                    "cacheAgeSeconds": round(age, 1) if age is not None else None,
                    "cacheTtlSeconds": CACHE_TTL_SECONDS,
                    "degradedSources": degraded,
                    "sourceHealth": source_health,
                },
            )
            return

        if parsed.path == "/api/live":
            qs = urllib.parse.parse_qs(parsed.query)
            force_refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            try:
                payload, _ = get_live_payload(force_refresh=force_refresh)
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return
        super().do_GET()


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", "8765"))
    host = os.environ.get("HOST", "127.0.0.1")
    server = ThreadingHTTPServer((host, port), HypeMonitorHandler)
    print(
        f"HYPE Monitor server running at http://{host}:{port}/index.html (cache TTL: {CACHE_TTL_SECONDS}s)",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
