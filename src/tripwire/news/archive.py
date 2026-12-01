"""Queries over the stored news: period, level, topic, portfolio and measured market impact."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..storage.db import Database, iso

PERIODS = {"d": "Сьогодні", "h": "24 год", "w": "Тиждень"}
LEVELS = {"u": ("urgent",), "i": ("urgent", "important"), "a": ("urgent", "important", "info")}
LEVEL_NAMES = {"u": "Терміново", "i": "Важливо+", "a": "Усі"}
PAGE = 5


@dataclass(frozen=True)
class NewsFilter:
    period: str = "h"  # d | h | w
    level: str = "i"  # u | i | a
    topic: int | None = None  # index into the rule topics
    portfolio: bool = False
    impact: bool = False
    offset: int = 0

    def encode(self, prefix: str = "nw", **changes) -> str:
        f = replace(self, **changes)
        flags = ("p" if f.portfolio else "") + ("m" if f.impact else "") or "-"
        topic = "-" if f.topic is None else str(f.topic)
        return f"{prefix}:{f.period}:{f.level}:{topic}:{flags}:{f.offset}"

    @classmethod
    def decode(cls, data: str) -> "NewsFilter":
        _, period, level, topic, flags, offset = data.split(":")
        if period not in PERIODS or level not in LEVELS:
            raise ValueError("bad filter")
        return cls(period, level, None if topic == "-" else int(topic), "p" in flags, "m" in flags, max(0, int(offset)))


@dataclass
class NewsRow:
    id: str
    title: str
    headline: str  # in the reader's language when the AI already rewrote it, else the original
    url: str
    source: str
    published_at: datetime
    score: int
    severity: str
    topics: list[str]
    event_type: str
    portfolio: bool
    impact: str  # "yes" | "no" | "pending" | "" (not tracked)
    more: int = 0  # other sources about the same event (its dedup cluster), not listed separately


class NewsArchive:
    def __init__(self, db: Database, *, tz: str = "Europe/Kyiv", z_threshold: float = 2.0,
                 windows: tuple[str, ...] = ("5m", "1h")):
        self.db = db
        self.tz = tz
        self.z_threshold = z_threshold
        self.windows = windows

    def since(self, period: str, now: datetime | None = None) -> datetime:
        now = now or datetime.now(timezone.utc)
        if period == "d":
            local = now.astimezone(ZoneInfo(self.tz))
            return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        return now - (timedelta(days=7) if period == "w" else timedelta(hours=24))

    def _has_reactions(self) -> bool:
        return bool(self.db.query("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'reactions'"))

    def query(self, f: NewsFilter, topics: list[str], *, now: datetime | None = None,
              limit: int = PAGE) -> tuple[list[NewsRow], int]:
        where = ["severity IN (%s)" % ",".join("?" * len(LEVELS[f.level])), "published_at >= ?", "title != ''"]
        params: list = [*LEVELS[f.level], iso(self.since(f.period, now))]
        if f.portfolio:
            where.append("portfolio = 1")
        if f.topic is not None and 0 <= f.topic < len(topics):
            where.append("topics LIKE ?")
            params.append(f'%"{topics[f.topic]}"%')
        reactions = self._has_reactions()
        if f.impact:
            if not reactions:
                return [], 0
            windows = ",".join("?" * len(self.windows))
            where.append(f"id IN (SELECT item_id FROM reactions WHERE status = 'ok' AND overlap = 0 AND win IN ({windows})"
                         " AND ABS(z) >= ?)")
            params += [*self.windows, self.z_threshold]
        clause = " AND ".join(where)
        # One row per event: the best-scored (then earliest) item of each dedup cluster that matches the filter;
        # the other sources of the same event are only counted.
        best = (f"WITH hits AS (SELECT * FROM items WHERE {clause}), ranked AS (SELECT *, ROW_NUMBER() OVER "
                "(PARTITION BY cluster_id ORDER BY score DESC, published_at ASC) AS pos, COUNT(*) OVER "
                "(PARTITION BY cluster_id) AS size FROM hits) ")
        total = self.db.query(best + "SELECT COUNT(*) FROM ranked WHERE pos = 1", tuple(params))[0][0]
        rows = self.db.query(
            best + "SELECT id, title, url, score, severity, published_at, source_name, source_id, topics, event_type,"
            " portfolio, ai_headline, size FROM ranked WHERE pos = 1 ORDER BY published_at DESC LIMIT ? OFFSET ?",
            (*params, limit, f.offset),
        )
        impact = self._impact({r["id"] for r in rows}) if reactions else {}
        return [NewsRow(
            id=r["id"], title=r["title"], headline=r["ai_headline"] or r["title"], url=r["url"],
            source=r["source_name"] or r["source_id"], published_at=datetime.fromisoformat(r["published_at"]),
            score=r["score"] or 0, severity=r["severity"] or "info", topics=json.loads(r["topics"] or "[]"),
            event_type=r["event_type"] or "", portfolio=bool(r["portfolio"]), impact=impact.get(r["id"], ""),
            more=int(r["size"]) - 1,
        ) for r in rows], total

    def _impact(self, ids: set[str]) -> dict[str, str]:
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        out: dict[str, str] = {}
        for r in self.db.query(f"SELECT item_id, status, z, overlap, win FROM reactions WHERE item_id IN ({marks})",
                               tuple(ids)):
            current = out.get(r["item_id"], "")
            if r["status"] == "ok" and not r["overlap"] and r["win"] in self.windows:
                if abs(r["z"]) >= self.z_threshold:
                    out[r["item_id"]] = "yes"
                elif current != "yes":
                    out[r["item_id"]] = "no"
            elif r["status"] == "pending" and not current:
                out[r["item_id"]] = "pending"
        return out

    def item(self, item_id: str):
        rows = self.db.query("SELECT id, title, summary, url, source_name, source_id, ai_headline FROM items WHERE id = ?",
                             (item_id,))
        return rows[0] if rows else None
