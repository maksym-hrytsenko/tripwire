"""/chart, /target, /summary and chart subscriptions (owner only)."""

from __future__ import annotations

import html
import re

from ..charts.service import RANGES, Subscription, tradingview_url
from . import texts

WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
            "пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "нд": 6}


def esc(value: str) -> str:
    return html.escape(value, quote=False)


def chart_caption(data, notes: list[str]) -> str:
    lines = [f"<b>{esc(data.ticker)}</b> {esc(data.name)}".strip()]
    if data.last is not None:
        lines.append(f"Зараз: {data.last:,.2f} {esc(data.currency)}")
    if data.quantity:
        lines.append(f"У вас: {data.quantity.normalize():f} шт.")
    if data.average_price:
        lines.append(f"Середня ціна купівлі: {float(data.average_price):,.2f} {esc(data.currency)}"
                     + (f" → {data.profit_pct:+.1f}%" if data.profit_pct is not None else ""))
    if data.tax_free_dates:
        day, units = data.tax_free_dates[0]
        lines.append(f"Наступні безподаткові: {units.normalize():f} шт. з {day.strftime('%d.%m.%Y')}")
    if data.targets:
        lines.append("Цілі: " + ", ".join(f"{t:,.2f}" for t in data.targets))
    lines += [f"ℹ️ {esc(n)}" for n in notes]
    return "\n".join(lines)


def summary_text(rows) -> str:
    lines = ["<b>📊 Зведення позицій</b> (середня ціна — метод брокера)"]
    for ticker, qty, avg, last, currency in rows:
        if last is None:
            lines.append(f"{esc(ticker)}: {qty.normalize():f} шт., сер. {float(avg):,.2f} {esc(currency)}, ціна недоступна")
            continue
        pct = (last / float(avg) - 1) * 100 if avg else 0.0
        mark = "🟢" if pct >= 0 else "🔴"
        lines.append(f"{mark} {esc(ticker)}: {qty.normalize():f} шт. · сер. {float(avg):,.2f} → {last:,.2f} "
                     f"{esc(currency)} · {pct:+.1f}%")
    lines.append("\nГрафік: /chart TICKER · " + texts.TAX_SHORT_DISCLAIMER.replace("податкова ", ""))
    return "\n".join(lines)


class ChartCommands:
    """Mixin for BotController; expects self.charts (ChartService | None)."""

    def _need_charts(self):
        if self.charts is None:
            raise ValueError(texts.PRIVATE_OFF)
        return self.charts

    async def cmd_chart(self, args: str):
        from .handlers import Reply

        charts = self._need_charts()
        parts = args.split()
        if not parts:
            return Reply(texts.CHART_HELP)
        action = parts[0].lower()
        if action in ("subscribe", "sub"):
            return Reply(self._subscribe(parts[1:]))
        if action in ("unsubscribe", "off", "stop"):
            charts.set_subscription(Subscription())
            return Reply(f"{texts.SAVED} Регулярні зведення вимкнено.")
        ticker = parts[0].upper()
        period = parts[1].lower() if len(parts) > 1 else "1y"
        if period not in RANGES:
            raise ValueError("Період: 3m, 6m, 1y, 2y, 5y, max")
        try:
            png, data, notes = await charts.chart(ticker, period)
        except ValueError:
            raise
        except Exception:  # network or provider trouble
            raise ValueError(f"не вдалося отримати ціни {ticker}; перевірте тикер або символ (/portfolio)") from None
        keyboard = [[("📈 Відкрити в TradingView", "url:" + tradingview_url(ticker, charts.symbol(ticker)))]]
        return Reply(chart_caption(data, notes), keyboard, photo=png)

    def _subscribe(self, parts: list[str]) -> str:
        charts = self._need_charts()
        if not parts or parts[0].lower() not in ("daily", "weekly"):
            raise ValueError("Формат: /chart subscribe weekly [пн] [09:00] [AAPL,VUAG] або daily [08:30]")
        sub = Subscription(frequency=parts[0].lower())
        for token in parts[1:]:
            low = token.lower()
            if re.fullmatch(r"\d{1,2}:\d{2}", token):
                sub.time = token.zfill(5)
            elif low in WEEKDAYS:
                sub.weekday = WEEKDAYS[low]
            else:
                sub.tickers = tuple(t.strip().upper() for t in token.split(",") if t.strip())
        charts.set_subscription(sub)
        when = "щодня" if sub.frequency == "daily" else f"щотижня ({list(WEEKDAYS)[7 + sub.weekday]})"
        what = ", ".join(sub.tickers) or "3 найбільші позиції"
        return f"{texts.SAVED} Зведення {when} о {sub.time}: таблиця позицій і графіки ({esc(what)})."

    def cmd_target(self, args: str):
        from .handlers import Reply

        charts = self._need_charts()
        parts = args.replace(",", " ").split()
        if not parts:
            raise ValueError("Формат: /target VUAG 120 140 · /target VUAG clear")
        ticker = parts[0].upper()
        if len(parts) == 1:
            levels = charts.targets(ticker)
            return Reply(f"Цілі {esc(ticker)}: {', '.join(f'{x:g}' for x in levels) or 'немає'}")
        if parts[1].lower() in ("clear", "off", "-"):
            charts.set_targets(ticker, [])
            return Reply(f"{texts.SAVED} Цілі {esc(ticker)} прибрано.")
        try:
            levels = [float(x) for x in parts[1:]]
        except ValueError:
            raise ValueError("рівні мають бути числами в валюті інструмента") from None
        charts.set_targets(ticker, levels)
        return Reply(f"{texts.SAVED} Цілі {esc(ticker)}: {', '.join(f'{x:g}' for x in sorted(levels))}. /chart {esc(ticker)}")

    async def cmd_summary(self, args: str):
        from .handlers import Reply

        charts = self._need_charts()
        tickers = [t.strip().upper() for t in args.replace(",", " ").split()] or charts.held_tickers()
        rows = await charts.summary_rows(tickers)
        if not rows:
            return Reply("Позицій ще немає: надішліть виписку брокера (/import).")
        return Reply(summary_text(rows))
