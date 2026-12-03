"""Real impact of every urgent alert: did the price really move by the significance threshold afterwards?

After an urgent market alert the bot measures every asset of it at 1 h, 4 h, 24 h, 3 days and 7 days after the
news (15-minute bars: Binance for crypto, Yahoo for stocks), the largest rise and fall in between, and compares them
with the asset's threshold (/report threshold; BTC and ETH 5 %, NVDA 7 %, docs/MOVES_STUDY.md):

- reaction "instant": the threshold was reached within 4 hours; "drift": later, within 7 days; "none": never;
- outcome after 7 days: "held" (at least half of the largest move is still there), "reverted" (less than half),
  "full" (back at or beyond the level before the news);
- verdict "affected" when the threshold was reached within 24 hours; "drift" when only later, within 7 days (the
  study found a move of the threshold within a week after 87 % of random moments, so a slow move proves little);
  "not" when 7 days passed without it; "pending" until then.

Rows live in SQLite (`alert_impact`), are read by /report, the weekly summary and the analytics page.
This is a record of the past, not a forecast.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from ..storage.db import Database, iso
from .prices import Bar, ProviderRouter

log = logging.getLogger(__name__)

WINDOWS = {"1h": 3600, "4h": 4 * 3600, "24h": 86400, "3d": 3 * 86400, "7d": 7 * 86400}
INSTANT = 4 * 3600
SAME_DAY = 86400
HORIZON = 7 * 86400
SETTLE = 300  # the provider's last bar needs a few minutes
DEFAULT_THRESHOLDS = {"BTC": 5.0, "ETH": 5.0, "NVDA": 7.0}

SCHEMA = """
CREATE TABLE IF NOT EXISTS alert_impact (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    asset TEXT NOT NULL,
    provider TEXT NOT NULL,
    symbol TEXT NOT NULL,
    threshold REAL NOT NULL,
    sent_at TEXT NOT NULL,
    base REAL,
    changes TEXT NOT NULL DEFAULT '{}',
    max_up REAL,
    max_down REAL,
    reach_s INTEGER,
    reaction TEXT NOT NULL DEFAULT 'pending',
    outcome TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT 'pending',
    next_due TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT,
    UNIQUE (item_id, asset)
);
CREATE INDEX IF NOT EXISTS alert_impact_due ON alert_impact(verdict, next_due);
CREATE INDEX IF NOT EXISTS alert_impact_sent ON alert_impact(sent_at);
"""


def threshold_for(asset: str, kind: str, thresholds: dict[str, float]) -> float:
    if asset in thresholds:
        return float(thresholds[asset])
    return 5.0 if kind == "crypto" else 7.0


@dataclass
class Measure:
    base: float
    changes: dict[str, float]
    max_up: float
    max_down: float
    reach_s: int | None
    reaction: str
    outcome: str
    verdict: str


def measure(bars: list[Bar], sent_at: datetime, now: datetime, threshold: float, interval: int = 900) -> Measure | None:
    """Changes after the news from 15-minute bars; None without a price at the news."""
    before = [b for b in bars if b.start.timestamp() + interval <= sent_at.timestamp() + 60]
    after = [b for b in bars if b.start.timestamp() + interval > sent_at.timestamp() + 60]
    if not before:
        return None
    base = before[-1].close
    t0 = sent_at.timestamp()
    elapsed = min(now.timestamp() - SETTLE, t0 + HORIZON) - t0
    changes: dict[str, float] = {}
    for name, w in WINDOWS.items():
        if w <= elapsed:
            upto = [b for b in after if b.start.timestamp() + interval <= t0 + w + 60]
            if upto:
                changes[name] = round((upto[-1].close / base - 1) * 100, 2)
    seen = [b for b in after if b.start.timestamp() + interval <= t0 + elapsed + 60]
    ups = [(b.close / base - 1) * 100 for b in seen]
    max_up = max(ups, default=0.0)
    max_down = min(ups, default=0.0)
    reach = None
    for b in seen:
        if abs(b.close / base - 1) * 100 >= threshold:
            reach = int(b.start.timestamp() + interval - t0)
            break
    final = elapsed >= HORIZON - SETTLE
    if reach is not None:
        reaction = "instant" if reach <= INSTANT else "drift"
    else:
        reaction = "none" if final else "pending"
    outcome = ""
    if final and seen:
        extreme = max_up if abs(max_up) >= abs(max_down) else max_down
        last = changes.get("7d", ups[-1])
        kept = last / extreme if extreme else 0.0
        outcome = "full" if kept <= 0 else ("reverted" if kept < 0.5 else "held")
    if reach is not None:
        verdict = "affected" if reach <= SAME_DAY else "drift"
    else:
        verdict = "not" if final else "pending"
    return Measure(base, changes, round(max_up, 2), round(max_down, 2), reach, reaction, outcome, verdict)


class AlertImpact:
    def __init__(self, db: Database, router: ProviderRouter, thresholds: Callable[[], dict[str, float]],
                 clock: Callable[[], datetime] | None = None):
        self.db = db
        self.router = router
        self.thresholds = thresholds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        db.ensure_schema(SCHEMA)

    def schedule(self, *, item_id: str, title: str, url: str, event_type: str, label: str, sent_at: datetime,
                 assets: list[Any]) -> int:
        """`assets`: urgent.events.WatchedAsset (symbol, kind, provider, ticker)."""
        added = 0
        for a in assets:
            threshold = threshold_for(a.symbol, a.kind, self.thresholds())
            cur = self.db.execute(
                "INSERT OR IGNORE INTO alert_impact (item_id, title, url, event_type, label, asset, provider, symbol, "
                "threshold, sent_at, next_due) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (item_id, title, url, event_type, label, a.symbol, a.provider, a.ticker or a.symbol, threshold,
                 iso(sent_at), iso(sent_at + timedelta(seconds=WINDOWS["1h"] + SETTLE))))
            added += cur.rowcount
        return added

    def pending_count(self) -> int:
        return self.db.query("SELECT COUNT(*) FROM alert_impact WHERE verdict = 'pending'")[0][0]

    async def process_due(self, limit: int = 20) -> int:
        now = self._clock()
        rows = self.db.query("SELECT * FROM alert_impact WHERE verdict = 'pending' AND next_due <= ? "
                             "ORDER BY next_due LIMIT ?", (iso(now), limit))
        done = 0
        for row in rows:
            sent_at = datetime.fromisoformat(row["sent_at"])
            try:
                provider = self.router.get(row["provider"])
                bars = await provider.bars(row["symbol"], "15m", sent_at - timedelta(hours=2),
                                           min(now, sent_at + timedelta(seconds=HORIZON + 3600)))
                m = measure(bars, sent_at, now, float(row["threshold"]))
            except Exception as exc:  # provider down: try again later
                log.warning("impact measurement failed", extra={"error": type(exc).__name__})
                m = None
            if m is None:
                self.db.execute("UPDATE alert_impact SET attempts = attempts + 1, next_due = ? WHERE id = ?",
                                (iso(now + timedelta(minutes=30)), row["id"]))
                if row["attempts"] >= 20:
                    self.db.execute("UPDATE alert_impact SET verdict = 'no_data' WHERE id = ?", (row["id"],))
                continue
            elapsed = (now - sent_at).total_seconds()
            upcoming = [w for w in WINDOWS.values() if w > elapsed - SETTLE]
            next_due = None if m.verdict != "pending" and not upcoming else \
                iso(sent_at + timedelta(seconds=(upcoming[0] if upcoming else HORIZON) + SETTLE))
            # a moved alert keeps being measured until 7 days for the windows and the outcome
            verdict = m.verdict if (m.verdict not in ("affected", "drift") or not upcoming) else "pending_moved"
            self.db.execute(
                "UPDATE alert_impact SET base = ?, changes = ?, max_up = ?, max_down = ?, reach_s = ?, reaction = ?, "
                "outcome = ?, verdict = ?, next_due = ?, attempts = attempts + 1, updated_at = ? WHERE id = ?",
                (m.base, json.dumps(m.changes), m.max_up, m.max_down, m.reach_s, m.reaction, m.outcome,
                 "pending" if verdict == "pending_moved" else verdict, next_due, iso(now), row["id"]))
            done += 1
        return done

    # --- reports -----------------------------------------------------------------------------------------------

    def rows(self, since: datetime | None = None) -> list[dict]:
        sql = "SELECT * FROM alert_impact"
        params: tuple = ()
        if since is not None:
            sql += " WHERE sent_at >= ?"
            params = (iso(since),)
        return [normalize_row(dict(r)) for r in self.db.query(sql + " ORDER BY sent_at DESC", params)]

    def summary(self, since: datetime | None = None) -> dict:
        return summarize(self.rows(since))


def summarize(rows: list[dict]) -> dict:
    """Per alert (all its assets): affected if any asset moved the threshold within a day, etc.; per event type."""
    alerts: dict[str, list[dict]] = {}
    for r in rows:
        alerts.setdefault(r["item_id"], []).append(r)
    verdict = {"affected": 0, "drift": 0, "not": 0, "pending": 0, "no_data": 0}
    by_type: dict[str, dict] = {}
    for item_rows in alerts.values():
        found = {r["verdict"] for r in item_rows}
        # an alert without prices for any asset is not "no move": it is counted apart
        v = next((x for x in ("affected", "drift", "pending", "not") if x in found), "no_data")
        verdict[v] += 1
        label = item_rows[0]["label"] or item_rows[0]["event_type"]
        t = by_type.setdefault(label, {"alerts": 0, "affected": 0, "drift": 0, "not": 0, "pending": 0, "no_data": 0,
                                       "moves": []})
        t["alerts"] += 1
        t[v] += 1
        t["moves"].append(max((max(abs(r["max_up"] or 0), abs(r["max_down"] or 0)) for r in item_rows), default=0))
    for t in by_type.values():
        moves = sorted(t.pop("moves"))
        t["median_move"] = round(moves[len(moves) // 2], 1) if moves else 0.0
    return {"alerts": len(alerts), **verdict, "by_type": by_type}


def normalize_row(d: dict) -> dict:
    """A database row as the report reads it (changes parsed, a moved pending row shown with its verdict)."""
    d = dict(d)
    d["changes"] = json.loads(d["changes"] or "{}") if isinstance(d.get("changes"), str) else d.get("changes", {})
    if d["verdict"] == "pending" and d.get("reach_s") is not None:
        d["verdict"] = "affected" if d["reach_s"] <= SAME_DAY else "drift"
    return d
