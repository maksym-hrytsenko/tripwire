"""CNB exchange rates for tax conversion (§ 38 ZDP): the rate of the day or the uniform yearly rate.

Daily rates: https://www.cnb.cz/cs/financni-trhy/devizovy-trh/kurzy-devizoveho-trhu/kurzy-devizoveho-trhu/denni_kurz.txt?date=DD.MM.YYYY
For a weekend or holiday the CNB returns the last declared rates, which is the rate valid that day.
Rates are public, so they are cached in the ordinary database (kv), not in the private store.
The uniform rate (jednotný kurz) is published by the Finance Ministry after the year ends; set it
with /tax fx <year> <currency> <rate>.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx

from ..storage.db import Database

CNB_DAILY = ("https://www.cnb.cz/cs/financni-trhy/devizovy-trh/kurzy-devizoveho-trhu/kurzy-devizoveho-trhu/"
             "denni_kurz.txt")


class FxError(RuntimeError):
    pass


def parse_cnb_daily(text: str) -> dict[str, Decimal]:
    """'EMU|euro|1|EUR|24,250' -> {'EUR': Decimal('24.250')} (per 1 unit, 'množství' applied)."""
    rates: dict[str, Decimal] = {}
    for line in text.splitlines()[2:]:
        parts = line.split("|")
        if len(parts) != 5:
            continue
        amount, code, rate = parts[2], parts[3], parts[4]
        rates[code.strip().upper()] = Decimal(rate.replace(",", ".")) / Decimal(amount)
    return rates


class CnbRates:
    """Synchronous lookups for the tax maths; `prefetch` fills the cache from the network first."""

    def __init__(self, db: Database, *, method: str = "daily"):
        self.db = db
        self.method = method  # daily | uniform

    def _key(self, day: date) -> str:
        return f"fx:cnb:{day.isoformat()}"

    def uniform(self, year: int) -> dict[str, str]:
        return self.db.get_json(f"fx:uniform:{year}", {}) or {}

    def set_uniform(self, year: int, currency: str, rate: Decimal) -> None:
        rates = self.uniform(year)
        rates[currency.upper()] = str(rate)
        self.db.set_json(f"fx:uniform:{year}", rates)

    def cached(self, day: date) -> dict[str, str] | None:
        return self.db.get_json(self._key(day))

    async def prefetch(self, client: httpx.AsyncClient, days: set[date]) -> int:
        fetched = 0
        for day in sorted(days):
            if self.cached(day) is not None:
                continue
            response = await client.get(CNB_DAILY, params={"date": day.strftime("%d.%m.%Y")})
            response.raise_for_status()
            rates = parse_cnb_daily(response.text)
            if not rates:
                raise FxError(f"CNB returned no rates for {day}")
            self.db.set_json(self._key(day), {k: str(v) for k, v in rates.items()})
            fetched += 1
        return fetched

    def __call__(self, currency: str, day: date) -> Decimal:
        currency = currency.upper()
        if currency == "CZK":
            return Decimal(1)
        if self.method == "uniform":
            rate = self.uniform(day.year).get(currency)
            if rate:
                return Decimal(rate)
        rates = self.cached(day)
        if rates is None or currency not in rates:
            raise FxError(f"немає курсу ЧНБ {currency} на {day.isoformat()}")
        return Decimal(rates[currency])
