"""Historical data for the crypto urgency study (docs/CRYPTO_URGENT.md): prices and news archives.

Everything here runs offline from the bot, once, by `tripwire crypto-research fetch`. The data stays in
DATA_DIR/research (not committed). Sources are free and need no key:

- Binance public data dumps (data.binance.vision): 1-minute klines, monthly zip files; the Binance REST API
  fills the current, not yet dumped month.
- Reddit r/CryptoCurrency posts with a news flair through the Arctic Shift archive (exact UTC times).
- Federal Reserve press releases (federalreserve.gov/json/ne-press.json, exact US Eastern times).
- DefiLlama hacks database (api.llama.fi/hacks, day precision).
- Cointelegraph monthly article sitemaps (allowed by robots.txt; month precision, the slug is the headline).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import zipfile
from array import array
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

log = logging.getLogger(__name__)

EPOCH = datetime(2020, 1, 1, tzinfo=timezone.utc)  # first minute of the stored price series
USER_AGENT = "tripwire-research/1.0 (personal news filter study)"


# --- prices -------------------------------------------------------------------------------------------


@dataclass
class MinuteSeries:
    """Close price of every minute since EPOCH (gaps carry the previous close)."""

    symbol: str
    closes: array

    @property
    def end(self) -> datetime:
        return EPOCH + timedelta(minutes=len(self.closes))

    def index(self, when: datetime) -> int:
        return int((when - EPOCH).total_seconds() // 60)

    def price_before(self, when: datetime) -> float | None:
        """Close of the last full minute before `when` (the price known at that moment)."""
        i = self.index(when) - 1
        return self.closes[i] if 0 <= i < len(self.closes) else None

    @classmethod
    def load(cls, path: Path, symbol: str) -> "MinuteSeries":
        closes = array("f")
        closes.frombytes(path.read_bytes())
        return cls(symbol, closes)

    def save(self, path: Path) -> None:
        path.write_bytes(self.closes.tobytes())


def _kline_rows(text: str):
    for line in text.splitlines():
        parts = line.split(",")
        if len(parts) < 5 or not parts[0].isdigit():
            continue
        ts = int(parts[0])
        if ts > 10**14:  # dumps since 2025 are in microseconds
            ts //= 1000
        yield ts, float(parts[4])


def _place(closes: array, rows) -> None:
    epoch_ms = int(EPOCH.timestamp() * 1000)
    for ts, close in rows:
        i = (ts - epoch_ms) // 60000
        if i < 0:
            continue
        if i >= len(closes):
            closes.extend([float("nan")] * (i + 1 - len(closes)))
        closes[i] = close


def _fill_gaps(closes: array) -> int:
    gaps, last = 0, None
    for i, value in enumerate(closes):
        if value != value:  # NaN
            gaps += 1
            if last is not None:
                closes[i] = last
        else:
            last = value
    return gaps


async def fetch_minutes(http: httpx.AsyncClient, symbol: str, out: Path, until: datetime) -> MinuteSeries:
    closes = array("f")
    month = date(EPOCH.year, EPOCH.month, 1)
    last_dump = date(until.year, until.month, 1)
    while month < last_dump:
        url = f"https://data.binance.vision/data/spot/monthly/klines/{symbol}/1m/{symbol}-1m-{month:%Y-%m}.zip"
        r = await http.get(url, timeout=120)
        if r.status_code == 404:
            break  # this month is not dumped yet; the REST API covers it
        r.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            _place(closes, _kline_rows(z.read(z.namelist()[0]).decode()))
        log.info("klines %s %s", symbol, month)
        month = date(month.year + month.month // 12, month.month % 12 + 1, 1)
    start = int((EPOCH + timedelta(minutes=len(closes))).timestamp() * 1000)
    end_ms = int(until.timestamp() * 1000)
    while start < end_ms:
        r = await http.get("https://api.binance.com/api/v3/klines",
                           params={"symbol": symbol, "interval": "1m", "startTime": start, "limit": 1000})
        r.raise_for_status()
        rows = r.json()
        if not rows:
            break
        _place(closes, ((int(row[0]), float(row[4])) for row in rows))
        start = int(rows[-1][0]) + 60000
        await asyncio.sleep(0.15)
    gaps = _fill_gaps(closes)
    series = MinuteSeries(symbol, closes)
    series.save(out)
    log.info("%s: %d minutes, %d gaps filled", symbol, len(closes), gaps)
    return series


# --- news archives ----------------------------------------------------------------------------------


@dataclass
class HistoricalItem:
    """One historical headline: what the bot would have received, and when."""

    at: datetime
    title: str
    source: str  # reddit | fed | defillama | cointelegraph
    precision: str = "minute"  # minute | day | month
    url: str = ""
    meta: str = ""  # reddit flair, Fed category, hack amount
    official: bool = False

    def to_dict(self) -> dict:
        return {"at": self.at.isoformat(), "title": self.title, "source": self.source, "precision": self.precision,
                "url": self.url, "meta": self.meta, "official": self.official}

    @classmethod
    def from_dict(cls, d: dict) -> "HistoricalItem":
        return cls(datetime.fromisoformat(d["at"]), d["title"], d["source"], d.get("precision", "minute"),
                   d.get("url", ""), d.get("meta", ""), bool(d.get("official", False)))


ARCTIC_FLAIRS = ("GENERAL-NEWS", "🟢 GENERAL-NEWS")  # the subreddit's news flair (with an emoji since 2023)


async def fetch_arctic(http: httpx.AsyncClient, out: Path, start: datetime, end: datetime,
                       flairs: tuple[str, ...] = ARCTIC_FLAIRS) -> int:
    """Every r/CryptoCurrency post with a news flair (Arctic Shift archive, exact times, no score filter).

    Month by month, newest first (long ranges time out on the server); resumable through `<out>.state`."""
    state_path = out.with_suffix(".state")
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    total = 0
    with out.open("a") as fh:
        months = []
        month = datetime(start.year, start.month, 1, tzinfo=timezone.utc)
        while month < end:
            months.append(month)
            month = datetime(month.year + month.month // 12, month.month % 12 + 1, 1, tzinfo=timezone.utc)
        for month in reversed(months):
            nxt = datetime(month.year + month.month // 12, month.month % 12 + 1, 1, tzinfo=timezone.utc)
            key = month.strftime("%Y-%m")
            for flair in flairs:
                if key in state.get(flair, []):
                    continue
                after = int(month.timestamp())
                while True:
                    params = {"subreddit": "CryptoCurrency", "link_flair_text": flair, "after": after,
                              "before": int(min(nxt, end).timestamp()), "limit": 100, "sort": "asc",
                              "fields": "created_utc,title,url"}
                    for attempt in range(8):
                        try:
                            r = await http.get("https://arctic-shift.photon-reddit.com/api/posts/search",
                                               params=params, timeout=90)
                            if r.status_code in (422, 429) or r.status_code >= 500:
                                raise httpx.HTTPStatusError("busy", request=r.request, response=r)
                            r.raise_for_status()
                            break
                        except httpx.HTTPError:
                            await asyncio.sleep(3 * (attempt + 1))
                    else:
                        raise RuntimeError(f"arctic shift keeps failing at {flair} {key}")
                    rows = r.json().get("data") or []
                    for p in rows:
                        fh.write(json.dumps({"t": p["created_utc"], "title": p.get("title", ""), "flair": flair,
                                             "url": p.get("url", "")}) + "\n")
                    total += len(rows)
                    await asyncio.sleep(0.5)
                    if len(rows) < 100:
                        break
                    after = int(rows[-1]["created_utc"]) + 1
                fh.flush()
                state.setdefault(flair, []).append(key)
                state_path.write_text(json.dumps(state))
            log.info("arctic %s: %d posts so far", key, total)
    return total


# Where the full stream is too large to download (2022-2024), posts with the words of the urgent types,
# in the months of the largest crypto failures and decisions: Terra/UST and Celsius (2022-05..07), FTX (2022-11),
# USDC and the US banks (2023-03), the spot bitcoin ETF (2024-01), the yen carry-trade crash (2024-08).
ARCTIC_KEYWORD_MONTHS = {
    "withdrawals": ["2022-05", "2022-06", "2022-07", "2022-11", "2023-03"],
    "bankruptcy": ["2022-06", "2022-07", "2022-11", "2023-03"],
    "depeg": ["2022-05", "2022-06", "2023-03"],
    "hacked": ["2022-03", "2022-08", "2022-10", "2022-11"],
    "ETF": ["2024-01", "2024-05"],
    "emergency": ["2023-03", "2024-08"],
}


async def fetch_arctic_keywords(http: httpx.AsyncClient, out: Path,
                                plan: dict[str, list[str]] = ARCTIC_KEYWORD_MONTHS) -> int:
    """Posts whose title has the word, any flair, in 10-day windows of the planned months.

    The selection is by words (what the classifier looks at) and by month, never by the price moves inside
    the month, so within those months it does not favour headlines that moved the market. A window the
    archive keeps failing on is logged and skipped."""
    state_path = out.with_suffix(".state")
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    total = 0
    with out.open("a") as fh:
        for word, months in plan.items():
            for key in months:
                y, m = map(int, key.split("-"))
                month = datetime(y, m, 1, tzinfo=timezone.utc)
                nxt = datetime(y + m // 12, m % 12 + 1, 1, tzinfo=timezone.utc)
                for start_day in (1, 11, 21):
                    window = f"{key}-{start_day:02d}"
                    if window in state.get(word, []):
                        continue
                    lo = month.replace(day=start_day)
                    hi = month.replace(day=start_day + 10) if start_day < 21 else nxt
                    params = {"subreddit": "CryptoCurrency", "title": word, "after": int(lo.timestamp()),
                              "before": int(hi.timestamp()), "limit": 100, "sort": "asc",
                              "fields": "created_utc,title,url,link_flair_text"}
                    rows = None
                    for attempt in range(5):
                        try:
                            r = await http.get("https://arctic-shift.photon-reddit.com/api/posts/search",
                                               params=params, timeout=90)
                            body = r.json()
                            if r.status_code == 200 and not body.get("error"):
                                rows = body.get("data") or []
                                break
                        except (httpx.HTTPError, ValueError):
                            pass
                        await asyncio.sleep(4 * (attempt + 1))
                    if rows is None:
                        log.warning("arctic keywords: %s %s skipped", word, window)
                        continue
                    for p in rows:
                        fh.write(json.dumps({"t": p["created_utc"], "title": p.get("title", ""),
                                             "flair": p.get("link_flair_text") or "", "url": p.get("url", ""),
                                             "keyword": word}) + "\n")
                    total += len(rows)
                    fh.flush()
                    state.setdefault(word, []).append(window)
                    state_path.write_text(json.dumps(state))
                    await asyncio.sleep(1.0)
                log.info("arctic keywords %s %s: %d posts so far", word, key, total)
    return total


NEWS_FLAIR_WORDS = ("NEWS", "EXCHANGE", "REGULATION", "SECURITY", "MARKETS", "POLITICS", "MEDIA")


def load_arctic(paths: list[Path]) -> list[HistoricalItem]:
    """News-flair posts from every Arctic Shift file, each title once (the earliest)."""
    rows = [json.loads(line) for path in paths for line in path.read_text().splitlines()]
    items, seen = [], set()
    for p in sorted(rows, key=lambda r: r["t"]):
        title = p["title"].strip()
        if title in seen or not any(w in p.get("flair", "").upper() for w in NEWS_FLAIR_WORDS):
            continue
        seen.add(title)
        items.append(HistoricalItem(datetime.fromtimestamp(p["t"], timezone.utc), title, "reddit", url=p["url"],
                                    meta=p["flair"]))
    return sorted(items, key=lambda i: i.at)


async def fetch_json(http: httpx.AsyncClient, url: str, out: Path) -> None:
    r = await http.get(url, timeout=120, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    out.write_bytes(r.content)


_FED_KEEP = re.compile(r"FOMC statement|discount rate|emergency|liquidity|swap line|facility|"
                       r"federal funds|bank term funding|statement", re.I)


def load_fed(path: Path) -> list[HistoricalItem]:
    """Monetary policy press releases (FOMC statements and extraordinary actions), exact Eastern time."""
    eastern = ZoneInfo("America/New_York")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    items = []
    for row in data:
        if "d" not in row or row.get("pt") != "Monetary Policy" or not _FED_KEEP.search(row["t"]):
            continue
        if row["t"].startswith("Minutes"):
            continue
        try:
            local = datetime.strptime(row["d"], "%m/%d/%Y %I:%M:%S %p").replace(tzinfo=eastern)
        except ValueError:
            continue  # old entries carry a date only
        title = re.sub(r"&#39;|&quot;", "'", row["t"])
        items.append(HistoricalItem(local.astimezone(timezone.utc), title, "fed", url="https://www.federalreserve.gov"
                                    + row["l"], meta=row["pt"], official=True))
    return sorted(items, key=lambda i: i.at)


def load_hacks(path: Path, min_amount: float = 20e6) -> list[HistoricalItem]:
    items = []
    for h in json.loads(path.read_text()):
        amount = h.get("amount") or 0
        if amount < min_amount:
            continue
        kind = "exchange" if h.get("targetType") == "CEX" else (h.get("targetType") or "protocol").lower()
        title = f"{h['name']} {kind} hacked: ${amount / 1e6:,.0f} million stolen ({h.get('technique') or 'exploit'})"
        items.append(HistoricalItem(datetime.fromtimestamp(h["date"], timezone.utc), title, "defillama",
                                    precision="day", meta=f"{amount:.0f}"))
    return sorted(items, key=lambda i: i.at)


async def fetch_cointelegraph(http: httpx.AsyncClient, out: Path, months: list[str]) -> int:
    rows = []
    for month in months:
        r = await http.get(f"https://cointelegraph.com/sitemap/articles/{month}.xml", timeout=60,
                           headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            continue
        for loc in re.findall(r"<loc>https://cointelegraph\.com/news/([^<]+)</loc>", r.text):
            rows.append({"month": month, "slug": loc})
        await asyncio.sleep(1)
    out.write_text("\n".join(json.dumps(r) for r in rows))
    return len(rows)


def load_cointelegraph(path: Path) -> list[HistoricalItem]:
    items = []
    for line in path.read_text().splitlines():
        row = json.loads(line)
        y, m = map(int, row["month"].split("-"))
        title = re.sub(r"\b(\d+)-(\d+)(b|m|bn)\b", r"$\1.\2\3", row["slug"]).replace("-", " ")
        items.append(HistoricalItem(datetime(y, m, 15, tzinfo=timezone.utc), title, "cointelegraph",
                                    precision="month", url="https://cointelegraph.com/news/" + row["slug"]))
    return items


# --- orchestration ----------------------------------------------------------------------------------


async def fetch_all(root: Path, coins: list[str], *, until: datetime, cointelegraph_months: list[str],
                    full_from: datetime, keywords_from: datetime) -> None:
    """Everything the study needs: prices since EPOCH, the full news stream since `full_from`, keyword posts
    in the planned earlier months, Fed press releases, DefiLlama hacks, Cointelegraph sitemaps."""
    root.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, follow_redirects=True) as http:
        await fetch_json(http, "https://www.federalreserve.gov/json/ne-press.json", root / "fed.json")
        await fetch_json(http, "https://api.llama.fi/hacks", root / "hacks.json")
        if cointelegraph_months:
            await fetch_cointelegraph(http, root / "cointelegraph.jsonl", cointelegraph_months)
        await asyncio.gather(*(fetch_minutes(http, f"{c}USDT", root / f"{c}USDT-1m.f32", until) for c in coins))
        # One stream at a time: the archive slows down ("Timeout. Maybe slow down a bit") under parallel load.
        await fetch_arctic(http, root / "arctic.jsonl", full_from, until)
        await fetch_arctic_keywords(http, root / "arctic-keywords.jsonl")
