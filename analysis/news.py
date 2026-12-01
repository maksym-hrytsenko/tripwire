"""All cached news archives as one time-sorted list of headlines.

| source | what | time precision |
|---|---|---|
| fj | Telegram @financialjuice (macro, central banks, politics, geopolitics, companies) | seconds, real time |
| wu | Telegram @wublockchainenglish (crypto) | seconds, real time |
| reddit | r/CryptoCurrency news-flair posts, full stream | post time, minutes after the news |
| r/<sub> | r/Bitcoin, r/NVDA_Stock, r/stocks around every move (analysis/fetch_reddit.py) | post time |
| fed | Federal Reserve monetary policy press releases | exact |

The bot reads the first two and the Fed feed live, so they also serve as the backtest stream.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from functools import lru_cache

from .archives import load_fed
from .common import DATA, STUDY_START, read_jsonl

FAST = {"fj", "wu", "fed"}  # real-time sources: their time is the time the news broke


@dataclass(frozen=True)
class News:
    t: int
    source: str
    title: str
    score: int = 0  # Reddit score; 0 for other sources

    @property
    def fast(self) -> bool:
        return self.source in FAST


_SPACE = re.compile(r"\s+")


def _clean(title: str) -> str:
    return _SPACE.sub(" ", title).strip()


@lru_cache(maxsize=None)
def load(include_windows: bool = True) -> tuple[News, ...]:
    items: dict[tuple[str, str], News] = {}

    def add(n: News) -> None:
        if n.t < STUDY_START.timestamp() - 60 * 86400:  # stray old posts in the archives
            return
        key = (n.source, n.title.lower(), n.t // 3600 if n.fast else 0)  # live feeds repeat titles over days
        if key not in items or n.t < items[key].t:
            items[key] = n

    for channel, source in (("financialjuice", "fj"), ("wublockchainenglish", "wu")):
        for path in sorted(DATA.glob(f"tg-{channel}*.jsonl")):  # parallel id ranges are separate files
            for r in read_jsonl(path):
                add(News(int(r["t"]), source, _clean(r["title"])))
    for name in ("arctic.jsonl", "arctic-keywords.jsonl", "arctic-2024.jsonl"):
        for r in read_jsonl(DATA / name):
            add(News(int(r["t"]), "reddit", _clean(r["title"]), int(r.get("score", 0) or 0)))
    if include_windows:
        for row in read_jsonl(DATA / "reddit-buckets.jsonl"):
            for p in row["posts"]:
                add(News(int(p["created_utc"]), f"r/{row['sub']}", _clean(p["title"]), int(p.get("score") or 0)))
    if (DATA / "fed.json").exists():
        for item in load_fed(DATA / "fed.json"):
            add(News(int(item.at.timestamp()), "fed", item.title))
    return tuple(sorted(items.values(), key=lambda n: n.t))


@lru_cache(maxsize=None)
def _times(include_windows: bool) -> list[int]:
    return [n.t for n in load(include_windows)]


def between(start: int, end: int, include_windows: bool = True) -> list[News]:
    news = load(include_windows)
    times = _times(include_windows)
    return list(news[bisect_left(times, start):bisect_right(times, end)])


def coverage() -> dict[str, tuple[int, int, int]]:
    """source -> (count, first t, last t)."""
    out: dict[str, list[int]] = {}
    for n in load():
        c = out.setdefault(n.source, [0, n.t, n.t])
        c[0] += 1
        c[1] = min(c[1], n.t)
        c[2] = max(c[2], n.t)
    return {k: tuple(v) for k, v in out.items()}


def stream() -> list[News]:
    """What the bot would have seen live: fast sources and the full r/CryptoCurrency stream, no windows."""
    return [n for n in load(False)]


def dump(path, news: list[News]) -> None:
    path.write_text("\n".join(json.dumps(n.__dict__, ensure_ascii=False) for n in news))
