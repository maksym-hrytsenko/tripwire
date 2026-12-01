"""SQLite storage: seen items, clusters, preferences, source state, AI cache and spend, deferred alerts."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    tokens TEXT NOT NULL,
    published_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    score INTEGER,
    severity TEXT,
    notified_at TEXT
);
CREATE INDEX IF NOT EXISTS items_fetched ON items(fetched_at);
CREATE INDEX IF NOT EXISTS items_cluster ON items(cluster_id);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_state (
    source_id TEXT PRIMARY KEY,
    etag TEXT,
    last_modified TEXT,
    cursor TEXT,
    seeded INTEGER NOT NULL DEFAULT 0,
    last_ok TEXT,
    last_error TEXT,
    last_error_at TEXT,
    error_count INTEGER NOT NULL DEFAULT 0,
    items_total INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ai_cache (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_spend (
    day TEXT PRIMARY KEY,
    usd REAL NOT NULL DEFAULT 0,
    calls INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS deferred (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


class Database:
    """Thin synchronous wrapper. Volumes are small (thousands of rows/day), so calls are sub-millisecond."""

    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        """Columns added after the first release (news on demand); old databases get them empty."""
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(items)").fetchall()}
        for name, kind in (("source_name", "TEXT"), ("summary", "TEXT"), ("topics", "TEXT"), ("event_type", "TEXT"),
                           ("portfolio", "INTEGER"), ("ai_headline", "TEXT"), ("ai_summary", "TEXT")):
            if name not in columns:
                self._conn.execute(f"ALTER TABLE items ADD COLUMN {name} {kind}")
        self._conn.execute("CREATE INDEX IF NOT EXISTS items_published ON items(published_at)")

    def close(self) -> None:
        self._conn.close()

    def _exec(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    # Generic access for modules that own their tables (market/, portfolio/, tax/).

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        return self._exec(sql, params)

    def query(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        return self._exec(sql, params).fetchall()

    def ensure_schema(self, script: str) -> None:
        with self._lock:
            self._conn.executescript(script)

    def ping(self) -> bool:
        return self._exec("SELECT 1").fetchone()[0] == 1

    # --- items -------------------------------------------------------------

    def has_item(self, item_id: str) -> bool:
        return self._exec("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone() is not None

    def add_item(
        self,
        *,
        item_id: str,
        source_id: str,
        title: str,
        url: str,
        tokens: frozenset[str],
        published_at: datetime,
        fetched_at: datetime,
        cluster_id: str,
        score: int | None = None,
        severity: str | None = None,
    ) -> None:
        self._exec(
            "INSERT OR IGNORE INTO items (id, source_id, title, url, tokens, published_at, fetched_at,"
            " cluster_id, score, severity) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                item_id,
                source_id,
                title,
                url,
                " ".join(sorted(tokens)),
                iso(published_at),
                iso(fetched_at),
                cluster_id,
                score,
                severity,
            ),
        )

    def annotate_item(self, item_id: str, *, source_name: str, summary: str, topics: list[str], event_type: str,
                      portfolio: bool, ai_headline: str = "", ai_summary: str = "") -> None:
        """What the news archive (/news) shows later for items that were scored."""
        self._exec(
            "UPDATE items SET source_name = ?, summary = ?, topics = ?, event_type = ?, portfolio = ?,"
            " ai_headline = ?, ai_summary = ? WHERE id = ?",
            (source_name, summary[:1200], json.dumps(topics), event_type, int(portfolio), ai_headline or None,
             ai_summary or None, item_id),
        )

    def update_item_score(self, item_id: str, score: int, severity: str) -> None:
        self._exec("UPDATE items SET score = ?, severity = ? WHERE id = ?", (score, severity, item_id))

    def mark_notified(self, item_id: str, when: datetime | None = None) -> None:
        self._exec("UPDATE items SET notified_at = ? WHERE id = ?", (iso(when or utcnow()), item_id))

    def cluster_notified(self, cluster_id: str) -> bool:
        row = self._exec(
            "SELECT 1 FROM items WHERE cluster_id = ? AND notified_at IS NOT NULL LIMIT 1", (cluster_id,)
        ).fetchone()
        return row is not None

    def notified_in_cluster(self, cluster_id: str) -> str | None:
        """Id of the item of this cluster that was pushed (the message other sources are appended to)."""
        row = self._exec(
            "SELECT id FROM items WHERE cluster_id = ? AND notified_at IS NOT NULL ORDER BY notified_at LIMIT 1",
            (cluster_id,),
        ).fetchone()
        return row["id"] if row else None

    def recent_items(self, since: datetime) -> Iterator[sqlite3.Row]:
        return iter(
            self._exec(
                "SELECT id, source_id, tokens, fetched_at, cluster_id FROM items WHERE fetched_at >= ?"
                " ORDER BY fetched_at",
                (iso(since),),
            ).fetchall()
        )

    def recent_alerts(self, limit: int = 10) -> list[sqlite3.Row]:
        return self._exec(
            "SELECT title, url, score, severity, notified_at, source_id FROM items"
            " WHERE notified_at IS NOT NULL ORDER BY notified_at DESC LIMIT ?",
            (limit,),
        ).fetchall()

    def counts_since(self, since: datetime) -> dict[str, int]:
        row = self._exec(
            "SELECT COUNT(*) AS total, SUM(notified_at IS NOT NULL) AS sent FROM items WHERE fetched_at >= ?",
            (iso(since),),
        ).fetchone()
        return {"total": row["total"] or 0, "sent": row["sent"] or 0}

    def prune(self, older_than: timedelta) -> int:
        cutoff = iso(utcnow() - older_than)
        cur = self._exec("DELETE FROM items WHERE fetched_at < ?", (cutoff,))
        self._exec("DELETE FROM ai_cache WHERE created_at < ?", (cutoff,))
        return cur.rowcount

    # --- key/value ---------------------------------------------------------

    def get_json(self, key: str, default: Any = None) -> Any:
        row = self._exec("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_json(self, key: str, value: Any) -> None:
        self._exec(
            "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    def delete_key(self, key: str) -> None:
        self._exec("DELETE FROM kv WHERE key = ?", (key,))

    # --- source state ------------------------------------------------------

    def source_state(self, source_id: str) -> dict[str, Any]:
        row = self._exec("SELECT * FROM source_state WHERE source_id = ?", (source_id,)).fetchone()
        if row is None:
            self._exec("INSERT OR IGNORE INTO source_state (source_id) VALUES (?)", (source_id,))
            row = self._exec("SELECT * FROM source_state WHERE source_id = ?", (source_id,)).fetchone()
        return dict(row)

    def all_source_states(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._exec("SELECT * FROM source_state ORDER BY source_id").fetchall()]

    def save_source_ok(
        self,
        source_id: str,
        *,
        etag: str | None,
        last_modified: str | None,
        cursor: str | None,
        new_items: int,
    ) -> None:
        self.source_state(source_id)
        self._exec(
            "UPDATE source_state SET etag = ?, last_modified = ?, cursor = ?, seeded = 1, last_ok = ?,"
            " error_count = 0, items_total = items_total + ? WHERE source_id = ?",
            (etag, last_modified, cursor, iso(utcnow()), new_items, source_id),
        )

    def save_source_error(self, source_id: str, error: str) -> None:
        self.source_state(source_id)
        self._exec(
            "UPDATE source_state SET last_error = ?, last_error_at = ?, error_count = error_count + 1"
            " WHERE source_id = ?",
            (error[:500], iso(utcnow()), source_id),
        )

    # --- AI cache & spend --------------------------------------------------

    def ai_cache_get(self, key: str) -> dict | None:
        row = self._exec("SELECT value FROM ai_cache WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None

    def ai_cache_put(self, key: str, value: dict) -> None:
        self._exec(
            "INSERT OR REPLACE INTO ai_cache (key, value, created_at) VALUES (?, ?, ?)",
            (key, json.dumps(value, ensure_ascii=False), iso(utcnow())),
        )

    def ai_spend_today(self, day: str) -> float:
        row = self._exec("SELECT usd FROM ai_spend WHERE day = ?", (day,)).fetchone()
        return float(row["usd"]) if row else 0.0

    def ai_spend_add(self, day: str, usd: float) -> None:
        self._exec(
            "INSERT INTO ai_spend (day, usd, calls) VALUES (?, ?, 1)"
            " ON CONFLICT(day) DO UPDATE SET usd = usd + excluded.usd, calls = calls + 1",
            (day, usd),
        )

    def ai_spend_month(self, month_prefix: str) -> tuple[float, int]:
        row = self._exec(
            "SELECT COALESCE(SUM(usd), 0) AS usd, COALESCE(SUM(calls), 0) AS calls FROM ai_spend WHERE day LIKE ?",
            (month_prefix + "%",),
        ).fetchone()
        return float(row["usd"]), int(row["calls"])

    # --- deferred alerts (quiet hours) ----------------------------------------

    def defer(self, payload: dict) -> None:
        self._exec(
            "INSERT INTO deferred (payload, created_at) VALUES (?, ?)",
            (json.dumps(payload, ensure_ascii=False), iso(utcnow())),
        )

    def take_deferred(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT id, payload FROM deferred ORDER BY id").fetchall()
            if rows:
                self._conn.execute("DELETE FROM deferred WHERE id <= ?", (rows[-1]["id"],))
        return [json.loads(r["payload"]) for r in rows]

    def deferred_count(self) -> int:
        return self._exec("SELECT COUNT(*) FROM deferred").fetchone()[0]
