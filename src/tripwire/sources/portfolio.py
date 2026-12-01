"""News about the companies in your portfolio, polled per holding.

Feeds per company (each optional, see docs/PORTFOLIO.md for latency and limits):
- SEC EDGAR filings (Atom per company): 8-K, 10-Q/10-K, Form 4, 13D/G. Official, minutes after
  filing; at most 10 requests/s and a User-Agent with contact details (HTTP_USER_AGENT).
- Yahoo Finance headlines RSS per ticker: free, unofficial, minutes.
- Finnhub company news (if FINNHUB_API_KEY): free, 60 requests/min.
- The company's investor-relations RSS (`ir_rss`), if it publishes one.

Every item is tagged with the ticker, so the matcher does not depend on the headline naming it.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlsplit

import httpx

from ..models import RawItem
from ..portfolio.events import kind_from_filing
from ..portfolio.models import Holding, Portfolio
from .base import FetchResult, SourceInfo, SourceState
from .finnhub import parse_news
from .rss import parse_feed

log = logging.getLogger(__name__)

EDGAR_FEED = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&type=&dateb=&owner=include"
              "&count=20&output=atom")
EDGAR_TICKERS = "https://www.sec.gov/files/company_tickers.json"
YAHOO_RSS = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={symbol}&region=US&lang=en-US"
FINNHUB_COMPANY = "https://finnhub.io/api/v1/company-news"
SEC_PAUSE = 0.15  # stays well under the SEC's 10 requests per second

_TAG = re.compile(r"<[^>]+>")
_ITEM_LINE = re.compile(r"Item (\d\.\d\d):?\s*([^<\n]+)")
FORM_NAMES = {
    "10-Q": "quarterly report", "10-K": "annual report", "4": "insider transaction", "8-K": "current report",
    "SC 13D": "stake above 5%", "SC 13G": "stake above 5%", "6-K": "foreign issuer report", "20-F": "annual report",
}


def parse_edgar(info: SourceInfo, holding_ticker: str, company: str, content: bytes) -> list[RawItem]:
    """EDGAR company Atom feed -> items titled like 'Apple: 8-K, Results of Operations…'."""
    items = []
    for raw in parse_feed(info, content):
        summary = html.unescape(raw.summary)
        form_match = re.match(r"\s*([A-Z0-9/\- ]+?)\s+-\s", raw.title)
        form = form_match.group(1).strip() if form_match else raw.title.split(" ")[0]
        described = [d.strip() for _, d in _ITEM_LINE.findall(summary)]
        detail = "; ".join(d for d in described if not d.lower().startswith("financial statements and exhibits"))
        detail = detail or FORM_NAMES.get(form, raw.title.split(" - ", 1)[-1].strip())
        items.append(RawItem(
            source_id=info.id,
            source_name="SEC EDGAR",
            title=f"{company or holding_ticker}: {form} filing, {detail}",
            url=raw.url,
            summary=_TAG.sub(" ", summary),
            published_at=raw.published_at,
            external_id=raw.external_id,
            official=True,
            weight=1.1,
            tickers=(holding_ticker,),
            event_hint=kind_from_filing(form, summary) or "",
        ))
    return items


class CikDirectory:
    """Ticker -> CIK from the SEC's public list, loaded once a day."""

    def __init__(self) -> None:
        self._map: dict[str, tuple[str, str]] = {}
        self._loaded: datetime | None = None

    async def lookup(self, client: httpx.AsyncClient, ticker: str) -> tuple[str, str] | None:
        now = datetime.now(timezone.utc)
        if self._loaded is None or now - self._loaded > timedelta(days=1):
            response = await client.get(EDGAR_TICKERS)
            response.raise_for_status()
            self._map = {row["ticker"].upper(): (str(row["cik_str"]).zfill(10), row["title"])
                         for row in response.json().values()}
            self._loaded = now
        return self._map.get(ticker.split(".")[0].upper())


class PortfolioSource:
    def __init__(self, info: SourceInfo, portfolio: Callable[[], Portfolio], *, finnhub_key: str | None = None,
                 constituent_feeds: int = 5, use_yahoo: bool = True, pause: float = SEC_PAUSE):
        self.info = info
        self._portfolio = portfolio
        self._finnhub_key = finnhub_key
        self.constituent_feeds = constituent_feeds
        self.use_yahoo = use_yahoo
        self.pause = pause

    def targets(self) -> list[tuple[Holding, bool]]:
        """(company, is_direct): direct holdings, then the top constituents of each ETF."""
        out: list[tuple[Holding, bool]] = []
        seen: set[str] = set()
        portfolio = self._portfolio()
        for h in portfolio.holdings:
            out.append((h, True))
            seen.add(h.ticker)
        for h in portfolio.holdings:
            if h.kind != "etf":
                continue
            for c in sorted(h.constituents, key=lambda c: -c.weight)[: self.constituent_feeds]:
                if c.ticker and c.ticker not in seen:
                    seen.add(c.ticker)
                    out.append((Holding(ticker=c.ticker, name=c.name), False))
        return out

    async def fetch(self, client: httpx.AsyncClient, state: SourceState) -> FetchResult:
        items: list[RawItem] = []
        errors = 0
        attempts = 0
        today = datetime.now(timezone.utc).date()
        for holding, direct in self.targets():
            feeds: list[tuple[str, Callable[[httpx.Response], list[RawItem]], dict]] = []
            if holding.cik:
                feeds.append((EDGAR_FEED.format(cik=holding.cik),
                              lambda r, h=holding: parse_edgar(self.info, h.ticker, h.name, r.content), {}))
            if self.use_yahoo and holding.kind == "stock":
                feeds.append((YAHOO_RSS.format(symbol=holding.symbol),
                              lambda r, h=holding: self._tag(parse_feed(self.info, r.content), h, "Yahoo Finance"), {}))
            if self._finnhub_key and holding.kind == "stock" and "." not in holding.ticker:
                params = {"symbol": holding.ticker, "from": str(today - timedelta(days=2)), "to": str(today)}
                feeds.append((FINNHUB_COMPANY, lambda r, h=holding: self._tag(parse_news(self.info, r.json())[0], h, ""),
                              {"params": params, "headers": {"X-Finnhub-Token": self._finnhub_key}}))
            if direct and holding.ir_rss:
                feeds.append((holding.ir_rss,
                              lambda r, h=holding: self._tag(parse_feed(self.info, r.content), h, "IR"), {}))
            for url, parse, kwargs in feeds:
                attempts += 1
                try:
                    response = await client.get(url, **kwargs)
                    response.raise_for_status()
                    items.extend(parse(response))
                except Exception as exc:
                    errors += 1
                    # never the ticker: holdings stay out of the logs (CLAUDE.md, personal data)
                    log.warning("portfolio feed failed", extra={"source": self.info.id, "feed": urlsplit(url).hostname,
                                                                "error": type(exc).__name__})
                if self.pause:
                    await asyncio.sleep(self.pause)
        if attempts and errors == attempts:
            raise RuntimeError(f"all {attempts} portfolio feeds failed")
        return FetchResult(items=items, state=state)

    def _tag(self, items: list[RawItem], holding: Holding, publisher: str) -> list[RawItem]:
        name = f"{publisher} ({holding.ticker})" if publisher else f"{self.info.name} ({holding.ticker})"
        return [RawItem(**{**i.__dict__, "tickers": (holding.ticker,),
                           "source_name": i.source_name if not publisher else name}) for i in items]
