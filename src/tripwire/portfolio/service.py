"""Portfolio kept in the encrypted private store: edits, seeding from config, CIK lookup, ETF refresh."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import httpx

from ..private import PrivateStore
from .etf import fetch_holdings
from .models import Holding, Portfolio

log = logging.getLogger(__name__)

SECTION = "portfolio"
ETF_REFRESH = timedelta(days=7)


class PortfolioService:
    def __init__(self, store: PrivateStore):
        self.store = store
        self._cached: Portfolio | None = None

    def portfolio(self) -> Portfolio:
        if self._cached is None:
            self._cached = Portfolio.from_list(self.store.get(SECTION, []))
        return self._cached

    def save(self, portfolio: Portfolio) -> Portfolio:
        for h in portfolio.holdings:
            h.validate()
        self.store.set(SECTION, portfolio.to_list())
        self._cached = Portfolio.from_list(portfolio.to_list())
        return self._cached

    def change(self, edit: Callable[[Portfolio], None]) -> Portfolio:
        candidate = Portfolio.from_list(self.portfolio().to_list())
        edit(candidate)
        return self.save(candidate)

    def seed_from_file(self, path: Path) -> int:
        """First start: copy config/portfolio.toml into the encrypted store (later edits come from the bot)."""
        if self.store.get(SECTION) is not None or not path.is_file():
            return 0
        portfolio = Portfolio.from_file(path)
        self.save(portfolio)
        log.info("portfolio seeded from file", extra={"count": len(portfolio.holdings)})
        return len(portfolio.holdings)

    # --- edits used by the bot -------------------------------------------------------

    def add(self, holding: Holding) -> Portfolio:
        holding.validate()

        def edit(p: Portfolio) -> None:
            existing = p.get(holding.ticker)
            if existing is not None:
                p.holdings.remove(existing)
                holding.constituents = holding.constituents or existing.constituents
                holding.cik = holding.cik or existing.cik
            p.holdings.append(holding)

        return self.change(edit)

    def remove(self, ticker: str) -> Portfolio:
        def edit(p: Portfolio) -> None:
            h = p.get(ticker)
            if h is None:
                raise ValueError(f"{ticker.upper()} немає в портфелі")
            p.holdings.remove(h)

        return self.change(edit)

    def update_holding(self, ticker: str, edit: Callable[[Holding], None]) -> Holding:
        def change(p: Portfolio) -> None:
            h = p.get(ticker)
            if h is None:
                raise ValueError(f"{ticker.upper()} немає в портфелі")
            edit(h)

        return self.change(change).get(ticker)  # type: ignore[return-value]

    # --- background refresh ------------------------------------------------------------

    async def resolve_ciks(self, client: httpx.AsyncClient, directory) -> int:
        missing = [h for h in self.portfolio().holdings if h.kind == "stock" and not h.cik]
        found: dict[str, tuple[str, str]] = {}
        for h in missing:
            try:
                hit = await directory.lookup(client, h.ticker)
            except Exception as exc:
                log.warning("CIK lookup failed", extra={"error": f"{type(exc).__name__}"})
                return 0
            if hit:
                found[h.ticker] = hit
        if found:
            def edit(p: Portfolio) -> None:
                for h in p.holdings:
                    if h.ticker in found:
                        h.cik = found[h.ticker][0]
                        h.name = h.name or found[h.ticker][1]

            self.change(edit)
        return len(found)

    async def refresh_etfs(self, client: httpx.AsyncClient, *, force: bool = False) -> dict[str, str]:
        """Re-download constituents of ETFs that have a holdings URL. Returns ticker -> outcome."""
        now = datetime.now(timezone.utc)
        outcome: dict[str, str] = {}
        updates: dict[str, list] = {}
        for h in self.portfolio().holdings:
            if h.kind != "etf" or not h.holdings_url:
                continue
            if not force and h.constituents_updated:
                if now - datetime.fromisoformat(h.constituents_updated) < ETF_REFRESH:
                    continue
            try:
                updates[h.ticker] = await fetch_holdings(client, h.holdings_url)
                outcome[h.ticker] = f"ok, {len(updates[h.ticker])}"
            except Exception as exc:
                outcome[h.ticker] = f"{type(exc).__name__}"
                log.warning("ETF holdings refresh failed", extra={"error": type(exc).__name__})  # no ticker in logs
        if updates:
            def edit(p: Portfolio) -> None:
                for h in p.holdings:
                    if h.ticker in updates and updates[h.ticker]:
                        h.constituents = updates[h.ticker]
                        h.constituents_updated = now.isoformat()

            self.change(edit)
        return outcome
