"""One-off: the analytics database from the study (data/research) and the full price history.

    python -m analytics.build                       # writes data/analytics.db (then copy it to the server)
    python -m analytics.build --skip-candles        # events only, keep the candles already in the database

Candles: Binance monthly data dumps (5-minute since 2020, 1-minute from the month before the study), the REST API
for the days after the last dump; Yahoo for NVDA (daily since 2000, hourly with pre- and after-market for two years,
15-minute for 60 days) and QQQ (the market reference for NVDA moves). Events: every move of the study with
|z| >= 6 and its attribution (analysis/attribute.py), the headlines around it with links, and what the current
urgent filter would do (and the same without the exemplars of that day, as in the backtest).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus

import httpx

from analysis import attribute, causes, news
from analysis.common import DATA, FJ_START, RESULTS, STUDY_END, read_jsonl
from tripwire.urgent.filter import UrgentFilter

from . import market
from .live import Headline
from .store import DAY, HOUR, MINUTE, WEEK, AnalyticsStore, aggregate

log = logging.getLogger("analytics.build")
UTC = timezone.utc
DB_DEFAULT = Path("data/analytics.db")
KLINES = DATA / "klines"
FIVE_FROM = date(2020, 1, 1)
MINUTE_FROM = date(2024, 11, 1)
THRESHOLD = 75  # the bot's default urgent threshold (preferences.urgent_event_threshold)
_SPACE = re.compile(r"\s+")


def months(start: date, end: date) -> list[str]:
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def dump_rows(http: httpx.Client, asset: str, interval: str, month: str) -> list[tuple] | None:
    symbol = market.BINANCE_SYMBOLS[asset]
    path = KLINES / f"{symbol}-{interval}-{month}.zip"
    if not path.exists():
        response = http.get(market.BINANCE_DUMP.format(symbol=symbol, interval=interval, month=month))
        if response.status_code == 404:
            return None
        response.raise_for_status()
        KLINES.mkdir(parents=True, exist_ok=True)
        path.write_bytes(response.content)
    return market.read_binance_dump(path.read_bytes())


def build_crypto(store: AnalyticsStore, http: httpx.Client, asset: str) -> None:
    today = datetime.now(UTC).date()
    for interval, res, first in (("5m", 5 * MINUTE, FIVE_FROM), ("1m", MINUTE, MINUTE_FROM)):
        for month in months(first, today):
            rows = dump_rows(http, asset, interval, month)
            if rows is None:
                log.info("no dump yet", extra={"asset": asset, "month": month})
                break
            store.put_candles(asset, res, rows)
            log.info("dump", extra={"asset": asset, "interval": interval, "month": month})
    last = store.span(asset, MINUTE)[1]
    rows = market.binance_since(http, asset, last + MINUTE)
    store.put_candles(asset, MINUTE, rows)
    gap_start = store.span(asset, 5 * MINUTE)[1] + 5 * MINUTE
    store.put_candles(asset, 5 * MINUTE, aggregate(store.candles(asset, MINUTE, gap_start, 2**62, 10**9), 5 * MINUTE))
    five = store.candles(asset, 5 * MINUTE, 0, 2**62, 10**9)
    for res in (15 * MINUTE, HOUR, 4 * HOUR, DAY, WEEK):
        store.put_candles(asset, res, aggregate(five, res))


def build_stocks(store: AnalyticsStore, http: httpx.Client) -> None:
    now = int(time.time())
    for asset in ("NVDA", "QQQ"):
        daily = market.yahoo_bars(http, asset, "1d", period1="946684800", period2=str(now))
        store.put_candles(asset, DAY, daily)
        store.put_candles(asset, HOUR, market.yahoo_bars(http, asset, "1h", range="730d", includePrePost="true"))
        if asset == "NVDA":
            store.put_candles(asset, 15 * MINUTE,
                              market.yahoo_bars(http, asset, "15m", range="60d", includePrePost="true"))
            store.put_candles(asset, WEEK, aggregate(daily, WEEK))
        time.sleep(1)


# --- headlines with links -------------------------------------------------------------------------------------


def _clean(title: str) -> str:
    return _SPACE.sub(" ", title).strip()


def link_index() -> dict[tuple[str, str], list[tuple[int, str]]]:
    """(source kind, title) -> [(time, url)] from the raw archives (analysis/news.py drops the links)."""
    index: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    for channel, kind in (("financialjuice", "fj"), ("wublockchainenglish", "wu")):
        for path in sorted(DATA.glob(f"tg-{channel}*.jsonl")):
            for r in read_jsonl(path):
                index[(kind, _clean(r["title"]))].append((int(r["t"]), f"https://t.me/{channel}/{r['id']}"))
    for name in ("arctic.jsonl", "arctic-keywords.jsonl", "arctic-2024.jsonl"):
        for r in read_jsonl(DATA / name):
            if r.get("url"):
                index[("reddit", _clean(r["title"]))].append((int(r["t"]), r["url"]))
    if (DATA / "fed.json").exists():
        for r in json.loads((DATA / "fed.json").read_text(encoding="utf-8-sig")):
            if r.get("t") and r.get("l"):
                index[("fed", _clean(r["t"]))].append((0, "https://www.federalreserve.gov" + r["l"]))
    return index


def url_for(index: dict, n: news.News) -> str:
    found = index.get((n.source, n.title))
    if found:
        return min(found, key=lambda tu: abs(tu[0] - n.t) if tu[0] else 0)[1]
    if n.source.startswith("r/"):  # windows around moves keep no permalink: a search inside the subreddit
        return f"https://www.reddit.com/{n.source}/search/?q={quote_plus(n.title[:120])}&restrict_sr=1"
    return ""


def headline(index: dict, n: news.News) -> Headline:
    name = {"fj": "FinancialJuice", "wu": "Wu Blockchain", "fed": "ФРС", "reddit": "Reddit r/CryptoCurrency"}
    return Headline(n.t, n.source, n.title, url_for(index, n), name.get(n.source, f"Reddit {n.source}"), n.score)


# --- events ---------------------------------------------------------------------------------------------------


def study_events(index: dict) -> tuple[list[dict], dict[str, list[dict]]]:
    """Moves of >= T % (analysis/significant.py) with the causes of analysis/impact_study.py, the headlines around
    them with links, and whether the current urgent filter (levels 1-2) pushed in the move's catch window."""
    from analysis import impact_study

    from .live import catch_window

    study = json.loads((RESULTS / "impact-study.json").read_text())
    rows = {r["id"]: r for r in study["rows"]}
    pushes = json.loads((RESULTS / "impact-pushes.json").read_text())
    by_group = {"crypto": [p for p in pushes if set(p["assets"]) & {"BTC", "ETH"}],
                "nvda": [p for p in pushes if "NVDA" in p["assets"]]}
    events, news_by_event = [], {}
    for e in json.loads((RESULTS / "significant.json").read_text())["events"]:
        row = rows.get(e["id"], {})
        before, into = impact_study.WINDOW[e["reaction"]]
        around = [headline(index, n) for n in news.between(e["onset"] - before, e["onset"] + into)]
        by_title = {h.title: h for h in around}
        items = []
        for c in row.get("candidates", []):
            h = by_title.get(c["title"])
            items.append({"t": c["t"], "source": h.source if h else c["source"], "title": c["title"],
                          "url": h.url if h else "", "category": c["category"], "score": c["score"]})
        cause = row.get("cause")
        if cause:
            h = by_title.get(cause["title"])
            cause = {**cause, "url": h.url if h else "", "source": h.source if h else cause["source"]}
        start, end = catch_window(e)
        caught = [p for p in by_group[e["group"]] if start <= p["t"] <= end]
        best = max(caught, key=lambda p: p.get("score", 0), default=None)
        bot = {"push": best is not None, "threshold": THRESHOLD, "window": [start, end],
               "headline": ({"title": best["title"], "type": best["type"], "t": best["t"]} if best else None)}
        events.append({**e, "peak": e["end"], "strength": abs(e["pct"]), "market_z": None,
                       "confidence": row.get("confidence", "none") if e["onset"] >= FJ_START.timestamp() else "none",
                       "category": row.get("category"), "cause": cause, "bot": bot, "origin": "study",
                       "note": "" if e["onset"] >= FJ_START.timestamp() else
                       "до 06.03.2025: архіву FinancialJuice ще немає, причини не шукалися"})
        news_by_event[e["id"]] = items
    return events, news_by_event


def labels() -> dict[str, str]:
    flt = UrgentFilter.load()
    out = {t.id: t.label_uk for t in flt.types.values()}
    for cat in causes.CATEGORIES:
        out[f"other:{cat}"] = causes.label(cat)
        out.setdefault(cat, causes.label(cat))
    out["other:macro_data"] = causes.label("macro_data")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=DB_DEFAULT)
    ap.add_argument("--skip-candles", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    store = AnalyticsStore(args.db)
    with httpx.Client(timeout=60, follow_redirects=True, headers={"User-Agent": "tripwire-analytics/1.0"}) as http:
        if not args.skip_candles:
            for asset in ("BTC", "ETH"):
                build_crypto(store, http, asset)
            build_stocks(store, http)
    events, news_by_event = study_events(link_index())
    store.clear_events()  # the |z| events of the first version are replaced, the candles stay
    store.put_events(events, news_by_event)
    study = json.loads((RESULTS / "impact-study.json").read_text())
    store.set_meta("method", "significant")
    store.set_meta("lifts", {g: study["stats"][g]["lift"] for g in ("crypto", "nvda")})
    store.set_meta("labels", labels())
    store.set_meta("study_end", int(STUDY_END.timestamp()))
    store.set_meta("live_from", {"crypto": int(STUDY_END.timestamp()), "nvda": int(STUDY_END.timestamp())})
    store.set_meta("thresholds", json.loads((RESULTS / "significant.json").read_text())["thresholds"])
    store.set_meta("threshold_table", json.loads((RESULTS / "significant-thresholds.json").read_text()))
    store.set_meta("study_tables", study["tables"])
    store.set_meta("backtest", study["backtest"])
    store.set_meta("known", study["known"])
    store.set_meta("threshold", THRESHOLD)
    store.set_meta("built_at", int(time.time()))
    print(f"events: {len(events)}; candles: " + ", ".join(
        f"{a}/{r}: {lo}..{hi}" for a, spans in store.spans().items() for r, (lo, hi) in sorted(spans.items())))


if __name__ == "__main__":
    main()
