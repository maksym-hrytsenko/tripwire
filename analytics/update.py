"""Scheduled update of the analytics database (systemd timer on the server, every 10 minutes).

    python -m analytics.update [--db data/analytics.db] [--bot-db data/tripwire.db]

1. New candles: Binance 1-minute klines since the last stored one (coarser candles are re-aggregated), Yahoo
   bars of NVDA and QQQ for the last days.
2. New sharp moves since the study (analytics/detect.py, the study's method). The last two days are detected
   again on every run, so a move still in progress and news published after it are picked up; older events stay.
3. For every new move: the headlines the bot read around it (its database), the study's attribution, what the
   current urgent filter would push and what the bot actually sent.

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
from .detect import MinuteSeries, crypto_events, nvda_events
from .live import AFTER_SLOW, BEFORE, attribute_event, bot_decision, bot_headlines
from .store import DAY, HOUR, MINUTE, WEEK, AnalyticsStore

log = logging.getLogger("analytics.update")
REDETECT = 2 * DAY
CRYPTO_HISTORY = 92 * DAY  # the 1-day window's sigma looks 90 days back
STOCK_HISTORY = 200 * DAY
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


def _new_events(store: AnalyticsStore, group: str, detected: list, since: int) -> list:
    """Detected events from `since` that do not repeat a kept (study or finished) event."""
    kept = [e for e in store.events() if e["grp"] == group and not (e["origin"] == "live" and e["onset"] >= since)]
    out = []
    for ev in detected:
        if ev.onset < since:
            continue
        if any(abs(k["onset"] - ev.onset) <= 90 * 60 for k in kept):
            continue
        out.append(ev)
    return out


def detect_and_attribute(store: AnalyticsStore, bot_db: Path, sources_file: Path, now: int) -> int:
    live_from = store.get_meta("live_from", {})
    lifts = store.get_meta("lifts", {})
    threshold = int(store.get_meta("threshold", 75))
    flt = UrgentFilter.load()
    official = _official_sources(sources_file)
    total = 0
    for group in ("crypto", "nvda"):
        since = max(int(live_from.get(group, now - REDETECT)), now - REDETECT)
        if group == "crypto":
            series = {}
            for asset in ("BTC", "ETH"):
                rows = store.candles(asset, MINUTE, since - CRYPTO_HISTORY, now - MINUTE + 1, 10**9)
                rows = [r for r in rows if r[0] + MINUTE <= now]  # finished minutes only
                series[asset] = MinuteSeries.from_candles(rows, (since - CRYPTO_HISTORY) // DAY * DAY)
            detected = crypto_events(series, since)
        else:
            def bars(asset: str, res: int) -> list[tuple[int, float]]:
                return [(r[0], r[4]) for r in store.candles(asset, res, since - STOCK_HISTORY, now, 10**9)
                        if r[0] + res <= now]

            detected = nvda_events((bars("NVDA", HOUR), bars("NVDA", DAY)), (bars("QQQ", HOUR), bars("QQQ", DAY)),
                                   since)
        fresh = _new_events(store, group, detected, since)
        store.delete_events(origin="live", since=since, group=group)
        records, news = [], {}
        for ev in fresh:
            rec = ev.to_record()
            end = max(rec["onset"], rec["peak"]) if group == "nvda" else rec["onset"]
            heads = bot_headlines(bot_db, rec["onset"] - BEFORE, end + AFTER_SLOW, official)
            confidence, category, cause, items = attribute_event(group, rec["onset"], end, heads, lifts.get(group, {}))
            rec.update(confidence=confidence, category=category, cause=cause, origin="live",
                       bot=bot_decision(group, rec["onset"], rec["peak"], heads, flt, threshold, live=True))
            records.append(rec)
            news[rec["id"]] = items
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
        log.info("live events in the last two days: %d", found)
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
