"""Scheduled update of the analytics database (systemd timer on the server, every 10 minutes).

    python -m analytics.update [--db data/analytics.db] [--bot-db data/tripwire.db]

1. New candles: Binance 1-minute klines since the last stored one (coarser candles are re-aggregated), Yahoo
   bars of NVDA and QQQ for the last days.
2. New moves of >= T % since the study (analytics/detect.py = analysis/significant.py). The last two weeks are
   detected again on every run: a drift takes up to 7 days, its outcome is known 7 days later.
3. For every new move: the headlines the bot read around it (its database), the study's attribution, what the
   current urgent filter would push in the move's catch window and what the bot actually sent.

History is never deleted: study events and finished live events stay; candles are only added or corrected.
Exit code 1 when a step failed (the server's health check reports the age of the last good run).
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
import tomllib
from pathlib import Path

import httpx

from tripwire.urgent.filter import UrgentFilter

from . import market
from .live import bot_headlines
from .store import DAY, HOUR, MINUTE, WEEK, AnalyticsStore

log = logging.getLogger("analytics.update")
REDETECT = 14 * DAY
HISTORY = 30 * DAY  # bars before the re-detected period, so a move that began earlier is seen whole
CRYPTO_TARGETS = (5 * MINUTE, 15 * MINUTE, HOUR, 4 * HOUR, DAY, WEEK)


def update_crypto_candles(store: AnalyticsStore, http: httpx.Client, now: int) -> None:
    for asset in ("BTC", "ETH"):
        span = store.span(asset, MINUTE)
        start = span[1] if span else now - 7 * DAY  # the last stored minute may have been unfinished
        rows = market.binance_since(http, asset, start, end=now)
        if rows:
            store.put_candles(asset, MINUTE, rows)
            store.rebuild(asset, MINUTE, CRYPTO_TARGETS, rows[0][0])


def update_stock_candles(store: AnalyticsStore, http: httpx.Client) -> None:
    for asset in ("NVDA", "QQQ"):
        store.put_candles(asset, HOUR, market.yahoo_bars(http, asset, "1h", range="5d", includePrePost="true"))
        daily = market.yahoo_bars(http, asset, "1d", range="1mo")
        store.put_candles(asset, DAY, daily)
        if asset == "NVDA":
            store.put_candles(asset, 15 * MINUTE,
                              market.yahoo_bars(http, asset, "15m", range="5d", includePrePost="true"))
            if daily:
                store.rebuild(asset, DAY, (WEEK,), daily[0][0])
        time.sleep(1)


def _official_sources(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    return {s["id"] for s in data.get("source", []) if s.get("official")}


def _minute_finder(store: AnalyticsStore, asset: str):
    """The low (before a rise) or high (before a fall) to the minute around a 15-minute bar."""
    def find(t: int, up: bool):
        rows = store.candles(asset, MINUTE, t - 15 * MINUTE, t + 16 * MINUTE)
        if not rows:
            return None
        best = min(rows, key=lambda r: r[4]) if up else max(rows, key=lambda r: r[4])
        return int(best[0]), float(best[4])
    return find


def detect_and_attribute(store: AnalyticsStore, bot_db: Path, sources_file: Path, now: int) -> int:
    """Moves of >= T % (analytics/detect.py = analysis/significant.py) since the study; the last two weeks are
    detected again on every run, because a drift takes up to 7 days and its outcome another 7."""
    from .detect import DEFAULT_THRESHOLDS, significant_events, significant_moves
    from .live import attribute_significant, bot_catch

    live_from = store.get_meta("live_from", {})
    thresholds = store.get_meta("thresholds", DEFAULT_THRESHOLDS)
    lifts = store.get_meta("lifts", {})
    threshold = int(store.get_meta("threshold", 75))
    flt = UrgentFilter.load()
    official = _official_sources(sources_file)
    since = max(int(min(live_from.values(), default=now - REDETECT)), now - REDETECT)
    found = {}
    for asset, res in (("BTC", 15 * MINUTE), ("ETH", 15 * MINUTE), ("NVDA", HOUR)):
        rows = [r for r in store.candles(asset, res, since - HISTORY, now + 1, 10**9) if r[0] + res <= now]
        if len(rows) < 2:
            continue
        times = [int(r[0]) + res for r in rows]  # the close time of each bar
        closes = [float(r[4]) for r in rows]
        found[asset] = significant_moves(asset, times, closes, float(thresholds.get(asset, 5.0)),
                                         _minute_finder(store, asset) if res == 15 * MINUTE else None)
    detected = [e for e in significant_events(found) if e["onset"] >= since]
    total = 0
    for group in ("crypto", "nvda"):
        store.delete_events(origin="live", since=since, group=group)
        kept = [e for e in store.events() if e["grp"] == group]
        records, news = [], {}
        for e in (e for e in detected if e["group"] == group):
            if any(k["direction"] == e["direction"] and abs(k["onset"] - e["onset"]) <= 6 * HOUR for k in kept):
                continue  # already in the study's list
            from analysis import impact_study

            before, into = impact_study.WINDOW[e["reaction"]]
            heads = bot_headlines(bot_db, e["onset"] - before, e["onset"] + into, official)
            confidence, category, cause, items = attribute_significant(
                group, e["onset"], e["reaction"], heads, lifts.get(group, {}).get(e["reaction"], {}))
            e.update(peak=e["end"], strength=abs(e["pct"]), market_z=None, confidence=confidence, category=category,
                     cause=cause, origin="live", bot=bot_catch(group, e, heads, flt, threshold, live=True))
            records.append(e)
            news[e["id"]] = items
        if records:
            store.put_events(records, news)
        total += len(records)
    return total


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=Path("data/analytics.db"))
    ap.add_argument("--bot-db", type=Path, default=Path("data/tripwire.db"))
    ap.add_argument("--sources", type=Path, default=Path("config/sources.toml"))
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    if not args.db.is_file():
        log.error("no analytics database: build it with python -m analytics.build and copy it here")
        return 1
    store = AnalyticsStore(args.db)
    now = int(time.time())
    failed = []
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": "tripwire-analytics/1.0"}) as http:
        for name, step in (("crypto candles", lambda: update_crypto_candles(store, http, now)),
                           ("stock candles", lambda: update_stock_candles(store, http))):
            try:
                step()
            except Exception as exc:  # one source down must not stop the rest
                failed.append(name)
                log.warning("%s failed: %s", name, f"{type(exc).__name__}: {exc}"[:300])
    try:
        found = detect_and_attribute(store, args.bot_db, args.sources, now)
        log.info("live moves of >= T %% since the last two weeks: %d", found)
    except Exception:
        failed.append("events")
        log.exception("event detection failed")
    store.set_meta("last_run", {"at": now, "failed": failed})
    if not failed:
        store.set_meta("last_ok", now)
    store.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
