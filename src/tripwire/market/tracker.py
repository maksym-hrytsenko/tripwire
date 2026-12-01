"""Schedules and performs reaction measurements after an event; results live in SQLite.

Each (event, asset, window) is one row in `reactions`. It is created as `pending` with a due time
(event + window + provider delay + settle margin) and measured by `process_due`, which the app
calls every minute. Rows survive restarts, so a measurement due while the bot was down is done
on the next start (as long as the provider still has the bars).
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from ..storage.db import Database, iso
from .assets import Asset
from .prices import ProviderRouter
from .reaction import fetch_range, measure_reaction, parse_window

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS reactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    title TEXT NOT NULL,
    event_time TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    asset_label TEXT NOT NULL,
    provider TEXT NOT NULL,
    symbol TEXT NOT NULL,
    measure TEXT NOT NULL,
    around_clock INTEGER NOT NULL DEFAULT 0,
    win TEXT NOT NULL,
    due_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    move REAL,
    sigma REAL,
    z REAL,
    samples INTEGER,
    overlap INTEGER NOT NULL DEFAULT 0,
    measured_at TEXT,
    UNIQUE (item_id, asset_id, win)
);
CREATE INDEX IF NOT EXISTS reactions_due ON reactions(status, due_at);
CREATE INDEX IF NOT EXISTS reactions_type ON reactions(event_type);
"""

SETTLE = timedelta(minutes=2)
MAX_ATTEMPTS = 5
RETRY_AFTER = timedelta(minutes=10)


@dataclass(frozen=True)
class TrackedEvent:
    item_id: str
    event_type: str
    source_id: str
    title: str
    event_time: datetime


class ReactionTracker:
    def __init__(self, db: Database, router: ProviderRouter, windows: list[str], *,
                 clock: Callable[[], datetime] | None = None):
        self.db = db
        self.router = router
        self.windows = windows
        for w in windows:
            parse_window(w)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        db.ensure_schema(SCHEMA)

    def schedule(self, event: TrackedEvent, assets: list[Asset]) -> int:
        created = 0
        for asset in assets:
            for window in self.windows:
                due = event.event_time + parse_window(window) + timedelta(minutes=asset.delay_minutes) + SETTLE
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO reactions (item_id, event_type, source_id, title, event_time, asset_id,"
                    " asset_label, provider, symbol, measure, around_clock, win, due_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (event.item_id, event.event_type, event.source_id, event.title[:300], iso(event.event_time),
                     asset.id, asset.label, asset.provider, asset.symbol, asset.measure, int(asset.around_the_clock),
                     window, iso(due)),
                )
                created += cur.rowcount
        return created

    def pending_count(self) -> int:
        return self.db.query("SELECT COUNT(*) FROM reactions WHERE status = 'pending'")[0][0]

    async def process_due(self, now: datetime | None = None, limit: int = 60) -> int:
        """Measure every due row; rows sharing a symbol and bar size share one provider request."""
        now = now or self._clock()
        rows = self.db.query(
            "SELECT * FROM reactions WHERE status = 'pending' AND due_at <= ? ORDER BY due_at LIMIT ?",
            (iso(now), limit),
        )
        groups: dict[tuple[str, str, str], list] = defaultdict(list)
        for row in rows:
            event_time = datetime.fromisoformat(row["event_time"])
            _, _, interval = fetch_range(event_time, parse_window(row["win"]))
            groups[(row["provider"], row["symbol"], interval)].append(row)

        done = 0
        for (provider, symbol, interval), group in groups.items():
            ranges = [fetch_range(datetime.fromisoformat(r["event_time"]), parse_window(r["win"])) for r in group]
            start = min(r[0] for r in ranges)
            end = min(max(r[1] for r in ranges), now)
            try:
                bars = await self.router.get(provider).bars(symbol, interval, start, end)
            except Exception as exc:
                log.warning("price fetch failed", extra={"source": provider, "error": type(exc).__name__})  # no symbol: may be a holding
                for row in group:
                    self._retry(row, now)
                continue
            for row in group:
                event_time = datetime.fromisoformat(row["event_time"])
                window = parse_window(row["win"])
                reaction = measure_reaction(bars, event_time, window, measure=row["measure"],
                                            around_the_clock=bool(row["around_clock"]))
                self.db.execute(
                    "UPDATE reactions SET status = ?, move = ?, sigma = ?, z = ?, samples = ?, overlap = ?,"
                    " measured_at = ?, attempts = attempts + 1 WHERE id = ?",
                    (reaction.status, reaction.move, reaction.sigma, reaction.z, reaction.samples,
                     int(self._overlaps(row, event_time, window)), iso(now), row["id"]),
                )
                done += 1
        return done

    def _retry(self, row, now: datetime) -> None:
        if row["attempts"] + 1 >= MAX_ATTEMPTS:
            self.db.execute("UPDATE reactions SET status = 'failed', attempts = attempts + 1 WHERE id = ?", (row["id"],))
        else:
            self.db.execute(
                "UPDATE reactions SET attempts = attempts + 1, due_at = ? WHERE id = ?", (iso(now + RETRY_AFTER), row["id"])
            )

    def _overlaps(self, row, event_time: datetime, window: timedelta) -> bool:
        """Another tracked event hit the same asset within the window: the move cannot be attributed."""
        other = self.db.query(
            "SELECT 1 FROM reactions WHERE asset_id = ? AND win = ? AND item_id != ?"
            " AND event_time > ? AND event_time < ? LIMIT 1",
            (row["asset_id"], row["win"], row["item_id"], iso(event_time - window), iso(event_time + window)),
        )
        return bool(other)

    def recent(self, limit: int = 20) -> list:
        return self.db.query(
            "SELECT * FROM reactions WHERE status != 'pending' ORDER BY measured_at DESC LIMIT ?", (limit,)
        )
