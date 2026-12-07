"""Sharp moves of the watched assets themselves: an alert even when no headline rule knew the cause.

The news filter only knows the kinds of events it was taught. In December 2026 BTC lost almost 30 % of its price
in three days on fears about AI and cryptography, and no rule had a type for that. The price needs no type:

- crypto: the move from the high or low of the last 4 hours reaches the asset's threshold;
- stocks: the move from the previous session's close reaches it (regular session only).

After an alert the count restarts from that price, so a continuing crash gives one alert per further
threshold, not one per minute. Thresholds: `Preferences.price_thresholds` (docs/MARKET_DATA.md).
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Callable
from zoneinfo import ZoneInfo

from ..storage.db import Database
from .prices import Bar, ProviderRouter

if TYPE_CHECKING:
    from ..urgent.events import WatchedAsset
    from ..urgent.filter import UrgentFilter

log = logging.getLogger(__name__)

KEY = "price_watch"
WINDOW = timedelta(hours=4)
STOCK_EVERY = timedelta(minutes=5)  # Yahoo is polled less often than Binance
FRESH = timedelta(minutes=30)  # an older last bar means the market is closed or the data are late
DEFAULT_THRESHOLD = 7.0
NEWS_HOURS = 6
NEWS_LIMIT = 4


@dataclass(frozen=True)
class PriceMove:
    symbol: str
    kind: str  # crypto | stock
    pct: float  # signed, %
    price: float
    reference: float
    since: datetime  # when the reference price was
    at: datetime


@dataclass(frozen=True)
class Headline:
    title: str
    url: str
    source: str


def crypto_move(bars: list[Bar], last: tuple[datetime, float] | None, now: datetime) -> tuple[float, float, datetime] | None:
    """(move %, reference price, its time) from the window's high or low, whichever is further from the price now."""
    start = now - WINDOW
    points = [(b.start, b.close) for b in bars if b.start >= start]
    if last is not None and last[0] >= start:  # an alert inside the window: count from its price
        points = [last] + [p for p in points if p[0] > last[0]]
    if len(points) < 2 or now - points[-1][0] > FRESH:
        return None
    price = points[-1][1]
    when, reference = max(points, key=lambda p: abs(price / p[1] - 1))
    return (price / reference - 1) * 100, reference, when


def stock_move(bars: list[Bar], last: tuple[datetime, float] | None, now: datetime) -> tuple[float, float, datetime] | None:
    """(move %, reference price, its time) from the previous session's close, or from today's earlier alert."""
    if not bars or now - bars[-1].start > FRESH:
        return None
    today = bars[-1].start.date()
    before = [b for b in bars if b.start.date() < today]
    if last is not None and last[0].date() == today:
        when, reference = last
    elif before:
        when, reference = before[-1].start, before[-1].close
    else:
        return None
    return (bars[-1].close / reference - 1) * 100, reference, when


class PriceWatch:
    def __init__(self, db: Database, router: ProviderRouter, clock: Callable[[], datetime] | None = None):
        self.db = db
        self.router = router
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._stock_checked: datetime | None = None

    async def check(self, assets: list["WatchedAsset"], thresholds: dict[str, float]) -> list[PriceMove]:
        """Assets past their threshold now. Nothing is remembered until `commit`, so a failed send is retried."""
        now = self.clock()
        stocks_due = self._stock_checked is None or now - self._stock_checked >= STOCK_EVERY
        if stocks_due:
            self._stock_checked = now
        state = self.db.get_json(KEY, {})
        moves = []
        for a in assets:
            crypto = a.kind == "crypto"
            if not crypto and (not stocks_due or now.weekday() >= 5):
                continue
            saved = state.get(a.symbol)
            last = (datetime.fromisoformat(saved["at"]), float(saved["price"])) if saved else None
            try:
                bars = await self.router.get(a.provider).bars(
                    a.ticker, "5m", now - (WINDOW if crypto else timedelta(days=5)), now)
            except Exception as exc:  # one asset without prices must not silence the others
                log.warning("price watch failed", extra={"source": a.provider, "error": type(exc).__name__})
                continue
            found = (crypto_move if crypto else stock_move)(bars, last, now)
            if found is not None and abs(found[0]) >= thresholds.get(a.symbol, DEFAULT_THRESHOLD):
                moves.append(PriceMove(a.symbol, a.kind, found[0], bars[-1].close, found[1], found[2], now))
        return sorted(moves, key=lambda m: -abs(m.pct))

    def commit(self, moves: list[PriceMove]) -> None:
        state = self.db.get_json(KEY, {})
        for m in moves:
            state[m.symbol] = {"at": m.at.isoformat(), "price": m.price}
        self.db.set_json(KEY, state)


def likely_causes(db: Database, urgent: "UrgentFilter", moves: list[PriceMove], now: datetime) -> list[Headline]:
    """Fresh headlines about the moved assets, events of an urgent kind first, one per event."""
    moved = urgent.watched([f"{m.symbol}:{m.kind}" for m in moves])
    crypto = any(m.kind == "crypto" for m in moves)
    rows = db.query(
        "SELECT title, ai_headline, url, source_name, source_id, score, cluster_id FROM items "
        "WHERE fetched_at >= ? AND score IS NOT NULL ORDER BY fetched_at DESC",
        ((now - timedelta(hours=NEWS_HOURS)).isoformat(),))
    ranked = []
    for row in rows:
        title = row["title"]
        signal = urgent.classifier.classify(title, moved)
        named = any(a.named_in(title) for a in moved)
        if signal is None and not named and not (crypto and urgent.classifier.is_crypto(title)):
            continue
        ranked.append(((signal is not None and signal.type.urgent, named, row["score"] or 0), row))
    ranked.sort(key=lambda r: r[0], reverse=True)
    out, seen = [], set()
    for _, row in ranked:
        if row["cluster_id"] in seen:
            continue
        seen.add(row["cluster_id"])
        out.append(Headline(row["ai_headline"] or row["title"], row["url"] or "", row["source_name"] or row["source_id"]))
        if len(out) == NEWS_LIMIT:
            break
    return out


def format_moves(moves: list[PriceMove], news: list[Headline], *, tz: str = "Europe/Kyiv") -> str:
    zone = ZoneInfo(tz)
    names = ", ".join(m.symbol for m in moves)
    lines = [f"🔴 <b>РІЗКИЙ РУХ ЦІНИ</b> · {html.escape(names, quote=False)}", ""]
    for m in moves:
        arrow, sign = ("📉", "−") if m.pct < 0 else ("📈", "+")
        since = m.since.astimezone(zone).strftime("%d.%m %H:%M")
        lines.append(f"{arrow} <b>{html.escape(m.symbol, quote=False)} {sign}{abs(m.pct):.1f}%</b>: "
                     f"${m.reference:,.0f} ({since}) → <b>${m.price:,.0f}</b>")
    lines.append("")
    if news:
        lines.append(f"📰 <b>Свіжі новини за {NEWS_HOURS} год</b> (можлива причина, зв'язок не доведено):")
        for n in news:
            title = html.escape(n.title[:200], quote=False)
            link = f'<a href="{html.escape(n.url)}">{title}</a>' if n.url else title
            lines.append(f"• {link} — {html.escape(n.source, quote=False)}")
    else:
        lines.append("📰 Новин, що пояснюють рух, поки немає.")
    return "\n".join(lines)
