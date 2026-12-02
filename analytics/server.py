"""The analytics page and its JSON API, for the owner only (behind Caddy, which terminates HTTPS).

    python -m analytics.server            # listens on ANALYTICS_HOST:ANALYTICS_PORT (127.0.0.1:8090)

    GET /analytics/                       the page (static files from analytics/web, no data in them)
    GET /analytics/api/health             {"status": "ok" | "stale" | "empty", "age": seconds since the last good update}
    GET /analytics/api/meta               assets, candle ranges, cause labels, filter settings      (owner)
    GET /analytics/api/candles            ?asset=BTC&from=&to=&px=&span=  candles for a view px wide   (owner)
    GET /analytics/api/events             every sharp move with its cause and the filter's decision    (owner)
    GET /analytics/api/event/<id>         one move with its headlines and links                        (owner)
    GET /analytics/api/impact?days=30     what the urgent alerts really did to prices (bot database)    (owner)
    GET /analytics/api/criteria           thresholds, the study's tables and backtest, event types       (owner)

Owner = a valid Telegram Mini App launch signature of TELEGRAM_OWNER_ID ("Authorization: tma <initData>") or a
personal link token ("Authorization: Bearer v1.…", tripwire.webapp). The page shows only public prices and
news: nothing from the portfolio, lots or tax data is read here.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from tripwire.config import load_dotenv
from tripwire.webapp import REVOKED_KEY, verify_init_data, verify_link

from .store import RESOLUTIONS, AnalyticsStore

log = logging.getLogger("analytics.server")
WEB = Path(__file__).resolve().parent / "web"
PREFIX = "/analytics"
ASSETS = ("BTC", "ETH", "NVDA")
STALE_AFTER = 40 * 60
MAX_FAILS = 20  # failed authentications per client in FAIL_WINDOW before it gets 429
FAIL_WINDOW = 600
CSP = ("default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'self' https://web.telegram.org https://*.telegram.org; "
       "base-uri 'none'; form-action 'none'")
_EVENT_ID = re.compile(r"^[a-z]+-\d{8}-\d{4}$")


def pick_resolution(span: int, px: int, spans: dict[int, tuple[int, int]], start: int, end: int) -> int | None:
    """The finest resolution that gives at most ~px/3 candles (100 on a narrow phone) and has data for most of
    the range. analytics/web/chart.js has the same rule, so the page knows what it will get."""
    limit = max(100, min(1500, px // 3))
    fallback = None
    for res in RESOLUTIONS:
        if res not in spans or span / res > limit:
            continue
        lo, hi = spans[res]
        if hi < start or lo > end:
            continue
        fallback = fallback or res
        if lo <= start + (end - start) // 2:
            return res
    return fallback or (max(spans) if spans else None)


class Access:
    """Who may read the API: the owner through Telegram or a personal link."""

    def __init__(self, bot_token: str, owner_id: int, bot_db: Path):
        self.bot_token = bot_token
        self.owner_id = owner_id
        self.bot_db = bot_db
        self._revoked = (0.0, 0)
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def revoked_before(self) -> int:
        checked, value = self._revoked
        if time.time() - checked < 30:
            return value
        value = 0
        try:
            conn = sqlite3.connect(f"file:{self.bot_db}?mode=ro", uri=True, timeout=5)
            try:
                row = conn.execute("SELECT value FROM kv WHERE key = ?", (REVOKED_KEY,)).fetchone()
                value = int(json.loads(row[0])) if row else 0
            finally:
                conn.close()
        except (sqlite3.Error, ValueError):
            pass
        self._revoked = (time.time(), value)
        return value

    def blocked(self, client: str) -> bool:
        with self._lock:
            recent = [t for t in self._fails.get(client, []) if time.time() - t < FAIL_WINDOW]
            self._fails[client] = recent
            return len(recent) >= MAX_FAILS

    def check(self, header: str, client: str) -> bool:
        scheme, _, value = header.partition(" ")
        ok = False
        if scheme == "tma":
            ok = verify_init_data(value, self.bot_token, self.owner_id)
        elif scheme == "Bearer":
            ok = verify_link(value, self.bot_token, self.owner_id, revoked_before=self.revoked_before())
        if not ok:
            with self._lock:
                self._fails.setdefault(client, []).append(time.time())
        return ok


class Api:
    def __init__(self, store: AnalyticsStore, bot_db: Path | None = None):
        self.store = store
        self.bot_db = bot_db
        self._spans: tuple[float, dict] = (0.0, {})

    def _bot_query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        """The bot's database, read-only: alert impact rows and preferences (never the private store)."""
        if self.bot_db is None or not Path(self.bot_db).is_file():
            return []
        conn = sqlite3.connect(f"file:{self.bot_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def impact(self, query: dict[str, list[str]]) -> tuple[int, dict]:
        from tripwire.market.alert_impact import normalize_row, summarize

        raw = (query.get("days") or ["30"])[0]
        sql = ("SELECT item_id, title, url, event_type, label, asset, threshold, sent_at, base, changes, max_up, "
               "max_down, reach_s, reaction, outcome, verdict FROM alert_impact")
        params: tuple = ()
        if raw != "all":
            try:
                days = max(1, min(3650, int(raw)))
            except ValueError:
                return 400, {"error": "days: a number or all"}
            since = datetime.fromtimestamp(time.time() - days * 86400, timezone.utc).isoformat()
            sql, params = sql + " WHERE sent_at >= ?", (since,)
        rows = [normalize_row(dict(r)) for r in self._bot_query(sql + " ORDER BY sent_at DESC", params)]
        return 200, {"summary": summarize(rows), "rows": rows}

    def criteria(self) -> dict:
        from tripwire.urgent.filter import UrgentFilter

        prefs = {}
        row = self._bot_query("SELECT value FROM kv WHERE key = 'preferences'")
        if row:
            data = json.loads(row[0][0])
            prefs = {k: data.get(k) for k in ("impact_thresholds", "urgent_event_threshold", "urgent_assets",
                                              "impact_weekly", "urgent_ai_verify")}
        flt = UrgentFilter.load()
        return {
            "prefs": prefs, "thresholds": self.store.get_meta("thresholds", {}),
            "threshold_table": self.store.get_meta("threshold_table", []),
            "backtest": self.store.get_meta("backtest", {}), "tables": self.store.get_meta("study_tables", {}),
            "known": self.store.get_meta("known", []),
            "types": [{"id": t.id, "label": t.label_uk, "urgent": t.urgent, "base": t.base, "scope": t.scope}
                      for t in flt.types.values()],
        }

    def spans(self) -> dict[str, dict[int, tuple[int, int]]]:
        checked, value = self._spans
        if time.time() - checked > 120:
            value = self.store.spans()
            self._spans = (time.time(), value)
        return value

    def health(self) -> tuple[int, dict]:
        last_ok = self.store.get_meta("last_ok")
        built = self.store.get_meta("built_at")
        if last_ok is None and built is None:
            return 503, {"status": "empty"}
        age = int(time.time() - (last_ok or built))
        status = "ok" if age < STALE_AFTER else "stale"
        return (200 if status == "ok" else 503), {"status": status, "age": age}

    def meta(self) -> dict:
        spans = self.spans()
        return {
            "assets": {a: {str(r): list(v) for r, v in spans.get(a, {}).items()} for a in ASSETS},
            "labels": self.store.get_meta("labels", {}),
            "threshold": self.store.get_meta("threshold", 75),
            "event_z": self.store.get_meta("event_z", 6),
            "study_end": self.store.get_meta("study_end"),
            "last_ok": self.store.get_meta("last_ok") or self.store.get_meta("built_at"),
        }

    def candles(self, query: dict[str, list[str]]) -> tuple[int, dict]:
        asset = (query.get("asset") or [""])[0].upper()
        try:
            start, end = int(query["from"][0]), int(query["to"][0])
            px = int((query.get("px") or ["800"])[0])
        except (KeyError, ValueError, IndexError):
            return 400, {"error": "from, to: unix seconds"}
        if asset not in ASSETS or end <= start or end - start > 40 * 365 * 86400:
            return 400, {"error": "bad asset or range"}
        try:  # the visible span: the page asks for more on both sides to pan without waiting
            visible = min(end - start, max(60, int((query.get("span") or [end - start])[0])))
        except ValueError:
            return 400, {"error": "span: seconds"}
        spans = self.spans().get(asset, {})
        middle = (start + end) // 2
        res = pick_resolution(visible, px, spans, middle - visible // 2, middle + visible // 2)
        forced = (query.get("res") or [""])[0]
        if forced.isdigit() and int(forced) in spans and visible / int(forced) <= 3000:
            res = int(forced)  # the reader chose the candles; too many for the range falls back to automatic
        if res is None:
            return 200, {"res": None, "candles": []}
        rows = self.store.candles(asset, res, start - res, end + res, limit=6000)
        return 200, {"res": res, "candles": [[t, o, h, l, c, round(v, 4)] for t, o, h, l, c, v in rows]}

    def events(self) -> dict:
        out = []
        for e in self.store.events():
            bot = e["bot"] or {}
            out.append({
                "id": e["id"], "grp": e["grp"], "onset": e["onset"], "end": e["peak"], "dir": e["direction"],
                "size": abs(e["pct"]), "pct": e["pct"], "lead": e["lead"], "assets": e["assets"],
                "reaction": e.get("reaction"), "outcome": e.get("outcome"), "reach": e.get("reach"),
                "moves": {a: {"onset": m["onset"], "pct": m["pct"], "reaction": m.get("reaction"),
                              "windows": m.get("windows", {})} for a, m in e["moves"].items()},
                "conf": e["confidence"], "cat": e["category"], "news": e["news_count"],
                "push": bool(bot.get("push")), "loo": bot.get("push_without_own_exemplar"),
                "sent": bool(bot.get("sent")) if "sent" in bot else None, "origin": e["origin"],
            })
        return {"events": out}

    def event(self, event_id: str) -> tuple[int, dict]:
        if not _EVENT_ID.match(event_id):
            return 400, {"error": "bad id"}
        e = self.store.event(event_id)
        return (200, e) if e else (404, {"error": "not found"})


def make_handler(api: Api, access: Access):
    class Handler(BaseHTTPRequestHandler):
        server_version = "tripwire-analytics"
        sys_version = ""

        def log_message(self, fmt: str, *args) -> None:  # paths only: tokens travel in headers, not URLs
            log.debug("%s %s", self.command, urlsplit(self.path).path)

        def _client(self) -> str:
            return (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()

        def _send(self, status: int, body: bytes, ctype: str, cache: str = "no-store") -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Strict-Transport-Security", "max-age=31536000")
            self.send_header("Content-Security-Policy", CSP)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, data: dict) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(),
                       "application/json; charset=utf-8")

        def do_HEAD(self) -> None:
            self.do_GET()

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            path = parts.path
            if path == PREFIX:
                self.send_response(HTTPStatus.MOVED_PERMANENTLY)
                self.send_header("Location", PREFIX + "/")
                self.end_headers()
                return
            if not path.startswith(PREFIX + "/"):
                return self._json(404, {"error": "not found"})
            rel = path[len(PREFIX) + 1:]
            try:
                if rel.startswith("api/"):
                    return self._api(rel[4:], parse_qs(parts.query))
                return self._static(rel or "index.html")
            except Exception:
                log.exception("request failed")
                return self._json(500, {"error": "internal"})

        def _static(self, rel: str) -> None:
            target = (WEB / rel).resolve()
            if WEB not in target.parents or not target.is_file():
                return self._json(404, {"error": "not found"})
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
                ctype += "; charset=utf-8"
            self._send(200, target.read_bytes(), ctype, cache="no-cache")

        def _api(self, route: str, query: dict) -> None:
            if route == "health":
                status, data = api.health()
                return self._json(status, data)
            client = self._client()
            if access.blocked(client):
                return self._json(429, {"error": "too many attempts"})
            if not access.check(self.headers.get("Authorization", ""), client):
                return self._json(401, {"error": "owner only"})
            if route == "meta":
                return self._json(200, api.meta())
            if route == "candles":
                return self._json(*api.candles(query))
            if route == "events":
                return self._json(200, api.events())
            if route.startswith("event/"):
                return self._json(*api.event(route[6:]))
            if route == "impact":
                return self._json(*api.impact(query))
            if route == "criteria":
                return self._json(200, api.criteria())
            return self._json(404, {"error": "not found"})

    return Handler


def main() -> None:
    load_dotenv(Path(".env"))  # systemd passes the same file as EnvironmentFile; nothing from it is logged
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    owner = int(os.environ.get("TELEGRAM_OWNER_ID", "0") or 0)
    if not token or not owner:
        raise SystemExit("TELEGRAM_BOT_TOKEN and TELEGRAM_OWNER_ID are required")
    data_dir = Path(os.environ.get("DATA_DIR", "data"))
    store = AnalyticsStore(data_dir / "analytics.db", readonly=True)
    access = Access(token, owner, data_dir / "tripwire.db")
    host = os.environ.get("ANALYTICS_HOST", "127.0.0.1")
    port = int(os.environ.get("ANALYTICS_PORT", "8090"))
    server = ThreadingHTTPServer((host, port), make_handler(Api(store, data_dir / "tripwire.db"), access))
    server.daemon_threads = True
    log.info("analytics server on %s:%d", host, port)
    try:
        server.serve_forever()
    finally:
        store.close()


if __name__ == "__main__":
    main()
