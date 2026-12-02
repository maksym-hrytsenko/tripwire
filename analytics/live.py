"""News around a move and what the bot's urgent filter does with them, for study and live events alike.

Attribution is the study's own (analysis/attribute.py): the same candidate window, score and lift-based decision,
with the lifts measured by the study (stored in the analytics database). Live headlines come from the bot's
database, so a new move is matched with what the bot actually read and sent.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from analysis import attribute
from analysis.news import News
from tripwire.urgent.filter import UrgentFilter

BEFORE = attribute.BEFORE_MIN * 60
AFTER_FAST = attribute.AFTER_FAST_MIN * 60
AFTER_SLOW = attribute.AFTER_SLOW_MIN * 60
PUSH_BEFORE = 60 * 60  # the backtest's hit window: a push from an hour before to an hour after the onset
PUSH_AFTER = 60 * 60
WATCHED = {"crypto": ["BTC", "ETH"], "nvda": ["NVDA"]}
NEWS_PER_EVENT = 8

# Bot source ids -> the study's source kinds (time decay after the onset, analysis/attribute.py DECAY_MIN).
SOURCE_KIND = {"tg_financialjuice": "fj", "mw_bulletins": "fj", "tg_wublockchain": "wu", "coindesk": "wu",
               "theblock": "wu", "cointelegraph": "wu", "decrypt": "wu"}
SOURCE_NAMES = {"fj": "FinancialJuice", "wu": "Wu Blockchain", "fed": "ФРС", "reddit": "Reddit"}


@dataclass
class Headline:
    t: int
    kind: str  # fj | wu | fed | reddit | r/<sub>: the study's source kinds
    title: str
    url: str = ""
    source: str = ""  # display name
    score: int = 0  # Reddit votes
    severity: str | None = None  # live only: what the bot decided
    notified: bool = False  # live only: the bot sent it

    def news(self) -> News:
        return News(self.t, self.kind, self.title, self.score)


def kind_of(source_id: str, official: bool) -> str:
    return SOURCE_KIND.get(source_id) or ("fed" if official else "fj")


def bot_headlines(db_path: Path, start: int, end: int, official: set[str]) -> list[Headline]:
    """What the bot read between two moments (its database keeps 14 days)."""
    if not Path(db_path).is_file():
        return []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    try:
        rows = conn.execute(
            "SELECT source_id, COALESCE(source_name, source_id), title, url, published_at, severity, notified_at "
            "FROM items WHERE published_at >= ? AND published_at <= ? ORDER BY published_at",
            (datetime.fromtimestamp(start - 60, timezone.utc).isoformat(),  # stored as UTC ISO strings
             datetime.fromtimestamp(end + 60, timezone.utc).isoformat())).fetchall()
    finally:
        conn.close()
    out = []
    for source_id, name, title, url, published, severity, notified in rows:
        t = int(datetime.fromisoformat(published).timestamp())
        if start <= t <= end:
            out.append(Headline(t, kind_of(source_id, source_id in official), title, url or "", name,
                                severity=severity, notified=bool(notified)))
    return out


def attribute_event(group: str, onset: int, end: int, headlines: Iterable[Headline],
                    lifts: dict[str, dict]) -> tuple[str, str | None, dict | None, list[dict]]:
    """(confidence, category, cause, news): the study's decision over these headlines."""
    cands = []
    for h in headlines:
        n = h.news()
        if n.t < onset - BEFORE or n.t > end + AFTER_SLOW or (n.fast and n.t > end + AFTER_FAST):
            continue
        cat = attribute.classify(n.title, group)
        if cat is None or cat == "price_action" or not attribute.relevant(n.title, cat, group):
            continue
        anchor = onset if n.t <= onset or group != "nvda" else min(n.t, end)
        s = attribute.score(n, cat, group, anchor)
        if s >= 0.1:
            cands.append((s, cat, h))
    cands.sort(key=lambda c: -c[0])
    confidence, best = attribute.decide([(s, c, h.news()) for s, c, h in cands], lifts)
    cause = None
    if best is not None:
        h = next(h for s, c, h in cands if h.t == best[2].t and h.title == best[2].title)
        cause = {"title": h.title, "source": h.source or SOURCE_NAMES.get(h.kind, h.kind), "t": h.t,
                 "url": h.url, "lag_min": round((h.t - onset) / 60, 1), "score": round(best[0], 3)}
    news = [{"t": h.t, "source": h.source or SOURCE_NAMES.get(h.kind, h.kind), "title": h.title, "url": h.url,
             "category": c, "score": round(s, 3)} for s, c, h in cands[:NEWS_PER_EVENT]]
    return confidence, (best[1] if best else None), cause, news


def bot_decision(group: str, onset: int, peak: int, headlines: Iterable[Headline], flt: UrgentFilter,
                 threshold: int, *, live: bool = False) -> dict:
    """Would the current filter (levels 1-2) push an alert for this move? For live events also: did it."""
    best = None
    sent = None
    start, end = onset - PUSH_BEFORE, max(onset + PUSH_AFTER, peak if group == "nvda" else onset + PUSH_AFTER)
    for h in headlines:
        if not start <= h.t <= end:
            continue
        signal = flt.evaluate(h.title, h.title, WATCHED[group], official=h.kind == "fed")
        if live and h.notified and h.severity == "urgent":
            sent = {"title": h.title, "source": h.source, "t": h.t, "url": h.url}
        if signal is None or not signal.can_be_urgent(threshold):
            continue
        if best is None or signal.score > best["score"]:
            best = {"title": h.title, "source": h.source or SOURCE_NAMES.get(h.kind, h.kind), "t": h.t, "url": h.url,
                    "type": signal.type.id, "label": signal.type.label_uk, "score": signal.score,
                    "similarity": round(signal.similarity, 2)}
    out = {"push": best is not None, "headline": best, "threshold": threshold}
    if live:
        out["sent"] = sent
    return out


# --- significant moves (analysis/impact_study.py) ----------------------------------------------------------------


def attribute_significant(group: str, onset: int, reaction: str, headlines: Iterable[Headline],
                          lifts: dict[str, dict]) -> tuple[str, str | None, dict | None, list[dict]]:
    """The study's decision for a move of >= T %: news in the window that fits its speed (hours or days)."""
    from analysis import impact_study

    before, into = impact_study.WINDOW[reaction]
    cands = []
    for h in headlines:
        n = h.news()
        if not onset - before <= n.t <= onset + into:
            continue
        cat = attribute.classify(n.title, group)
        if cat is None or cat == "price_action" or not attribute.relevant(n.title, cat, group):
            continue
        s = impact_study.score(n, cat, group, onset, reaction)
        if s >= 0.1:
            cands.append((s, cat, h))
    cands.sort(key=lambda c: -c[0])
    confidence, best = attribute.decide([(s, c, h.news()) for s, c, h in cands], lifts)
    cause = None
    if best is not None:
        h = next(h for s, c, h in cands if h.t == best[2].t and h.title == best[2].title)
        cause = {"title": h.title, "source": h.source or SOURCE_NAMES.get(h.kind, h.kind), "t": h.t, "url": h.url,
                 "lag_h": round((h.t - onset) / 3600, 2), "score": round(best[0], 3)}
    news = [{"t": h.t, "source": h.source or SOURCE_NAMES.get(h.kind, h.kind), "title": h.title, "url": h.url,
             "category": c, "score": round(s, 3)} for s, c, h in cands[:NEWS_PER_EVENT]]
    return confidence, (best[1] if best else None), cause, news


def catch_window(event: dict) -> tuple[int, int]:
    """A push counts for a move when it comes from 1 hour (instant) or 24 hours (drift) before the onset until the
    move reached the threshold (at most a day): the same rule as the backtest."""
    before = 3600 if event["reaction"] == "instant" else 86400
    return event["onset"] - before, event["onset"] + min(int(event.get("reach") or 0), 86400)


def bot_catch(group: str, event: dict, headlines: Iterable[Headline], flt: UrgentFilter, threshold: int,
              *, live: bool = False) -> dict:
    """Would the current filter (levels 1-2) have pushed in the catch window? For live events also: did it."""
    start, end = catch_window(event)
    best, sent = None, None
    for h in headlines:
        if not start <= h.t <= end:
            continue
        if live and h.notified and h.severity == "urgent":
            sent = {"title": h.title, "source": h.source, "t": h.t, "url": h.url}
        signal = flt.evaluate(h.title, h.title, WATCHED[group], official=h.kind == "fed")
        if signal is None or not signal.can_be_urgent(threshold):
            continue
        if best is None or signal.score > best["score"]:
            best = {"title": h.title, "source": h.source or SOURCE_NAMES.get(h.kind, h.kind), "t": h.t, "url": h.url,
                    "type": signal.type.id, "label": signal.type.label_uk, "score": signal.score,
                    "similarity": round(signal.similarity, 2)}
    out = {"push": best is not None, "headline": best, "threshold": threshold, "window": [start, end]}
    if live:
        out["sent"] = sent
    return out
