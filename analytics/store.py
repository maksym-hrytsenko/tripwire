"""SQLite store of the analytics page (data/analytics.db): candles, sharp moves with their news, state."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Sequence

MINUTE, HOUR, DAY, WEEK = 60, 3600, 86400, 7 * 86400
RESOLUTIONS = (MINUTE, 5 * MINUTE, 15 * MINUTE, HOUR, 4 * HOUR, DAY, WEEK)
WEEK_ORIGIN = 4 * DAY  # 1970-01-05 was a Monday: weekly candles start on Monday 00:00 UTC, as on Binance

SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
    asset TEXT NOT NULL,
    res INTEGER NOT NULL,
    t INTEGER NOT NULL,
    o REAL NOT NULL, h REAL NOT NULL, l REAL NOT NULL, c REAL NOT NULL, v REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (asset, res, t)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    grp TEXT NOT NULL,
    onset INTEGER NOT NULL,
    peak INTEGER NOT NULL,
    direction TEXT NOT NULL,
    strength REAL NOT NULL,
    pct REAL NOT NULL,
    lead TEXT NOT NULL,
    assets TEXT NOT NULL,
    moves TEXT NOT NULL,
    market_z REAL,
    confidence TEXT NOT NULL,
    category TEXT,
    cause TEXT,
    bot TEXT NOT NULL,
    origin TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS events_onset ON events(onset);

CREATE TABLE IF NOT EXISTS news (
    event_id TEXT NOT NULL,
    rank INTEGER NOT NULL,
    t INTEGER NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT,
    category TEXT,
    score REAL,
    PRIMARY KEY (event_id, rank)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

Candle = tuple[int, float, float, float, float, float]  # t, open, high, low, close, volume


def bucket(t: int, res: int) -> int:
    origin = WEEK_ORIGIN if res == WEEK else 0
    return (t - origin) // res * res + origin


def aggregate(rows: Iterable[Sequence[float]], res: int) -> list[Candle]:
    """Candles of a coarser resolution from finer ones (sorted by time)."""
    out: list[list[float]] = []
    for t, o, h, l, c, v in rows:
        b = bucket(int(t), res)
        if out and out[-1][0] == b:
            cur = out[-1]
            cur[2] = max(cur[2], h)
            cur[3] = min(cur[3], l)
            cur[4] = c
            cur[5] += v
        else:
            out.append([b, o, h, l, c, v])
    return [(int(r[0]), r[1], r[2], r[3], r[4], r[5]) for r in out]


class AnalyticsStore:
    def __init__(self, path: Path | str, *, readonly: bool = False):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=30)
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            columns = {r[1] for r in self._conn.execute("PRAGMA table_info(events)").fetchall()}
            for name, kind in (("reaction", "TEXT"), ("outcome", "TEXT"), ("reach", "INTEGER")):
                if name not in columns:  # databases of the |z| version get the new columns empty
                    self._conn.execute(f"ALTER TABLE events ADD COLUMN {name} {kind}")
            if readonly:  # the page server never writes
                self._conn.execute("PRAGMA query_only=1")

    def close(self) -> None:
        self._conn.close()

    def _q(self, sql: str, params: tuple | dict = ()) -> list[tuple]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def _write(self, sql: str, rows: Iterable[tuple]) -> None:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.executemany(sql, rows)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    # --- candles ------------------------------------------------------------------------------------------

    def put_candles(self, asset: str, res: int, rows: Iterable[Sequence[float]]) -> None:
        self._write("INSERT OR REPLACE INTO candles (asset, res, t, o, h, l, c, v) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ((asset, res, int(r[0]), r[1], r[2], r[3], r[4], r[5]) for r in rows))

    def candles(self, asset: str, res: int, start: int, end: int, limit: int = 100_000) -> list[Candle]:
        return self._q("SELECT t, o, h, l, c, v FROM candles WHERE asset = ? AND res = ? AND t >= ? AND t < ? "
                       "ORDER BY t LIMIT ?", (asset, res, start, end, limit))

    def span(self, asset: str, res: int) -> tuple[int, int] | None:
        row = self._q("SELECT MIN(t), MAX(t) FROM candles WHERE asset = ? AND res = ?", (asset, res))[0]
        return (int(row[0]), int(row[1])) if row[0] is not None else None

    def spans(self) -> dict[str, dict[int, tuple[int, int]]]:
        out: dict[str, dict[int, tuple[int, int]]] = {}
        for asset, res, lo, hi in self._q("SELECT asset, res, MIN(t), MAX(t) FROM candles GROUP BY asset, res"):
            out.setdefault(asset, {})[int(res)] = (int(lo), int(hi))
        return out

    def rebuild(self, asset: str, src: int, targets: Sequence[int], start: int) -> None:
        """Re-aggregates the coarser resolutions from `src` candles from the bucket containing `start` on."""
        for res in targets:
            first = bucket(start, res)
            rows = self.candles(asset, src, first, 2**62, limit=10**9)
            self.put_candles(asset, res, aggregate(rows, res))

    # --- events -------------------------------------------------------------------------------------------

    def put_events(self, events: list[dict], news: dict[str, list[dict]]) -> None:
        now = int(time.time())
        self._write(
            "INSERT OR REPLACE INTO events (id, grp, onset, peak, direction, strength, pct, lead, assets, moves, "
            "market_z, confidence, category, cause, bot, origin, updated_at, reaction, outcome, reach) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ((e["id"], e["group"], e["onset"], e.get("peak", e.get("end", e["onset"])), e["direction"],
              e.get("strength", abs(e["pct"])), e["pct"], e["lead"],
              json.dumps(e["assets"]), json.dumps(e["moves"], ensure_ascii=False), e.get("market_z"),
              e["confidence"], e.get("category"), json.dumps(e.get("cause"), ensure_ascii=False),
              json.dumps(e.get("bot") or {}, ensure_ascii=False), e["origin"], now, e.get("reaction"),
              e.get("outcome"), e.get("reach")) for e in events))
        ids = [e["id"] for e in events]
        with self._lock:
            self._conn.executemany("DELETE FROM news WHERE event_id = ?", ((i,) for i in ids))
        self._write("INSERT OR REPLACE INTO news (event_id, rank, t, source, title, url, category, score) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ((eid, rank, n["t"], n["source"], n["title"], n.get("url"), n.get("category"), n.get("score"))
                     for eid, items in news.items() for rank, n in enumerate(items)))

    def clear_events(self) -> None:
        """Before a rebuild with another definition of a move: all events and their news go."""
        with self._lock:
            self._conn.execute("DELETE FROM news")
            self._conn.execute("DELETE FROM events")

    def delete_events(self, *, origin: str, since: int, group: str) -> int:
        ids = [r[0] for r in self._q("SELECT id FROM events WHERE origin = ? AND grp = ? AND onset >= ?",
                                     (origin, group, since))]
        with self._lock:
            self._conn.executemany("DELETE FROM news WHERE event_id = ?", ((i,) for i in ids))
            self._conn.executemany("DELETE FROM events WHERE id = ?", ((i,) for i in ids))
        return len(ids)

    def last_onset(self, group: str) -> int | None:
        row = self._q("SELECT MAX(onset) FROM events WHERE grp = ?", (group,))[0]
        return int(row[0]) if row[0] is not None else None

    _COLUMNS = ("id", "grp", "onset", "peak", "direction", "strength", "pct", "lead", "assets", "moves", "market_z",
                "confidence", "category", "cause", "bot", "origin", "updated_at", "reaction", "outcome", "reach")

    def _event(self, row: tuple) -> dict[str, Any]:
        e = dict(zip(self._COLUMNS, row))
        for key in ("assets", "moves", "cause", "bot"):
            e[key] = json.loads(e[key]) if e[key] else None
        return e

    def events(self) -> list[dict[str, Any]]:
        counts = dict(self._q("SELECT event_id, COUNT(*) FROM news GROUP BY event_id"))
        out = []
        for row in self._q(f"SELECT {', '.join(self._COLUMNS)} FROM events ORDER BY onset"):
            e = self._event(row)
            e["news_count"] = int(counts.get(e["id"], 0))
            out.append(e)
        return out

    def event(self, event_id: str) -> dict[str, Any] | None:
        rows = self._q(f"SELECT {', '.join(self._COLUMNS)} FROM events WHERE id = ?", (event_id,))
        if not rows:
            return None
        e = self._event(rows[0])
        e["news"] = [dict(zip(("t", "source", "title", "url", "category", "score"), r)) for r in
                     self._q("SELECT t, source, title, url, category, score FROM news WHERE event_id = ? ORDER BY rank",
                             (event_id,))]
        return e

    # --- meta ---------------------------------------------------------------------------------------------

    def get_meta(self, key: str, default: Any = None) -> Any:
        rows = self._q("SELECT value FROM meta WHERE key = ?", (key,))
        return json.loads(rows[0][0]) if rows else default

    def set_meta(self, key: str, value: Any) -> None:
        self._write("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    [(key, json.dumps(value, ensure_ascii=False))])
