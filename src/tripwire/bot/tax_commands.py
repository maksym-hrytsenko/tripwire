"""Bot commands for tax lots and the Czech time test (owner only, data in the encrypted store)."""

from __future__ import annotations

import html
import logging
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from ..tax import czech
from ..tax.fx import FxError
from ..tax.models import Lot, Sale, dec
from ..tax.service import days_word
from . import texts

log = logging.getLogger(__name__)


def esc(value: str) -> str:
    return html.escape(value, quote=False)


def q(value: Decimal) -> str:
    """Quantity without trailing zeros: 1.250000 -> 1.25."""
    text = format(value.normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def kc(value: Decimal) -> str:
    return f"{value:,.0f}".replace(",", " ") + " Kč"


def _parse_trade(args: str) -> tuple[str, Decimal, Decimal, str, date, str]:
    parts = args.split()
    if len(parts) < 4:
        raise ValueError("Формат: TICKER КІЛЬКІСТЬ ЦІНА ВАЛЮТА [РРРР-ММ-ДД] [брокер]")
    try:
        quantity, price = dec(parts[1]), dec(parts[2])
    except InvalidOperation as exc:
        raise ValueError("кількість і ціна мають бути числами") from exc
    currency = parts[3].upper()
    if len(currency) != 3 or not currency.isalpha():
        raise ValueError("валюта трьома літерами: EUR, USD, CZK")
    day = date.today()
    rest = parts[4:]
    if rest:
        try:
            day = date.fromisoformat(rest[0])
            rest = rest[1:]
        except ValueError:
            pass
    return parts[0].upper(), quantity, price, currency, day, " ".join(rest)


class TaxCommands:
    """Mixin for BotController; expects self.tax (TaxService | None), self.portfolio, self.http, self.quote."""

    def _need_tax(self):
        if self.tax is None:
            raise ValueError(texts.PRIVATE_OFF)
        return self.tax

    def _today(self) -> date:
        return datetime.now(ZoneInfo(self.tz)).date()

    async def _fx_ready(self, extra: set[date] | None = None) -> None:
        try:
            if self.http is not None:
                await self.tax.prefetch_fx(self.http, extra)
        except Exception as exc:  # a missing rate is reported by the calculation itself
            log.warning("CNB rates prefetch failed", extra={"error": type(exc).__name__})

    # --- lots -----------------------------------------------------------------------------------

    async def cmd_lots(self, args: str):
        from .handlers import Reply

        tax = self._need_tax()
        action, _, rest = args.strip().partition(" ")
        if action.lower() in ("remove", "rm", "del"):
            section = tax.remove(rest.strip())
            return Reply(f"{texts.SAVED} Видалено з {section}.")
        await self._fx_ready()
        today = self._today()
        only = action.upper() if action else ""
        open_lots = tax.open_lots()
        if not open_lots:
            return Reply(texts.LOTS_EMPTY)
        lines = [f"<b>🧾 Лоти й часовий тест</b> (на {today.strftime('%d.%m.%Y')})"]
        for ticker in sorted(open_lots):
            if only and ticker != only:
                continue
            lots = open_lots[ticker]
            held = sum((o.remaining for o in lots), Decimal(0))
            free = czech.tax_free_quantity(lots, today)
            lines.append(f"\n<b>{esc(ticker)}</b>: {q(held)} шт., безподатково вже {q(free)}")
            shown = lots if only else lots[:6]
            for o in shown:
                start = czech.first_exempt_day(o.lot.acquired)
                if o.exempt_on(today):
                    status = "✅ безподатково"
                else:
                    days = (start - today).days
                    status = f"⏳ з {start.strftime('%d.%m.%Y')}, ще {days} {days_word(days)}"
                lines.append(f"<code>{o.lot.id}</code> {o.lot.acquired.strftime('%d.%m.%Y')} · {q(o.remaining)} шт. "
                             f"по {q(o.lot.price.quantize(Decimal('0.0001')))} {o.lot.currency} · {status}")
            if len(lots) > len(shown):
                lines.append(f"… ще {len(lots) - len(shown)} лотів: /lots {esc(ticker)}")
        lines.append("\n" + texts.TAX_SHORT_DISCLAIMER)
        return Reply(_trim("\n".join(lines)))

    def cmd_buy(self, args: str):
        from .handlers import Reply

        tax = self._need_tax()
        ticker, quantity, price, currency, day, broker = _parse_trade(args)
        lot = tax.add_lot(Lot(id="", ticker=ticker, acquired=day, quantity=quantity, price=price, currency=currency,
                              broker=broker))
        start = czech.first_exempt_day(day)
        if self.portfolio is not None and self.portfolio.portfolio().get(ticker) is None:
            self.portfolio.add(_new_holding(ticker))
        return Reply(f"{texts.SAVED} Лот <code>{lot.id}</code>: {esc(ticker)} {q(quantity)} шт. від "
                     f"{day.strftime('%d.%m.%Y')}. Безподатково з {start.strftime('%d.%m.%Y')}.")

    async def cmd_sell(self, args: str):
        from .handlers import Reply

        tax = self._need_tax()
        ticker, quantity, price, currency, day, broker = _parse_trade(args)
        await self._fx_ready({day})
        sale = tax.add_sale(Sale(id="", ticker=ticker, sold=day, quantity=quantity, price=price, currency=currency,
                                 broker=broker))
        return Reply(f"{texts.SAVED} Продаж <code>{sale.id}</code> записано (FIFO). Звіт: /taxreport {day.year}")

    # --- what if -------------------------------------------------------------------------------

    async def cmd_whatif(self, args: str):
        from .handlers import Reply

        tax = self._need_tax()
        parts = args.split()
        if len(parts) not in (2, 4):
            raise ValueError("Формат: /whatif TICKER КІЛЬКІСТЬ [ЦІНА ВАЛЮТА], наприклад /whatif VUAA 3 або /whatif NVDA 2 180 USD")
        ticker, quantity = parts[0].upper(), dec(parts[1].replace("all", "0"))
        if len(parts) == 4:
            price, currency = dec(parts[2]), parts[3].upper()
        else:
            price, currency = await self._latest_price(ticker)
        today = self._today()
        await self._fx_ready({today})
        if parts[1].lower() == "all":
            quantity = sum((o.remaining for o in tax.open_lots().get(ticker, [])), Decimal(0))
        try:
            plan = tax.plan(ticker, quantity, today, price, currency)
        except FxError as exc:
            raise ValueError(f"{exc}. Спробуйте пізніше або задайте курс: /tax fx {today.year} {currency} 24.5")
        return Reply(_trim(format_plan(plan, price, currency, tax.rate)))

    async def _latest_price(self, ticker: str) -> tuple[Decimal, str]:
        if self.quote is None:
            raise ValueError("ціну не вдалося отримати: вкажіть її, /whatif TICKER КІЛЬКІСТЬ ЦІНА ВАЛЮТА")
        holding = self.portfolio.portfolio().get(ticker) if self.portfolio else None
        symbol = holding.symbol if holding else ticker
        try:
            price, currency = await self.quote(symbol)
        except Exception:
            raise ValueError("ціну не вдалося отримати: вкажіть її, /whatif TICKER КІЛЬКІСТЬ ЦІНА ВАЛЮТА") from None
        return Decimal(str(price)), currency

    # --- yearly report ------------------------------------------------------------------------------

    async def cmd_taxreport(self, args: str):
        from .handlers import Reply

        tax = self._need_tax()
        year = int(args) if args.strip().isdigit() else self._today().year
        await self._fx_ready()
        try:
            report = tax.report(year)
        except FxError as exc:
            raise ValueError(str(exc))
        return Reply(_trim(format_report(report)))

    def cmd_taxhelp(self, args: str):
        from .handlers import Reply

        return Reply(texts.TAX_HELP)

    def cmd_tax(self, args: str):
        from .handlers import Reply

        tax = self._need_tax()
        parts = args.split()
        if len(parts) == 4 and parts[0] == "fx":
            year, currency, rate = int(parts[1]), parts[2].upper(), dec(parts[3])
            tax.fx.set_uniform(year, currency, rate)
            return Reply(f"{texts.SAVED} Єдиний курс {year}: 1 {esc(currency)} = {rate} Kč. "
                         "Використовується, якщо TAX_FX_METHOD=uniform.")
        if len(parts) == 2 and parts[0] == "rate" and parts[1] in ("15", "23"):
            tax.rate = Decimal(parts[1]) / 100
            return Reply(f"{texts.SAVED} Ставка для оцінок: {parts[1]} % (до перезапуску; постійно — TAX_RATE у .env).")
        upcoming = tax.next_exemptions(self._today())
        lines = ["<b>🇨🇿 Податки</b>: /lots · /whatif · /taxreport · /import · /taxhelp"]
        if upcoming:
            lines.append("\nНайближчі лоти, що стануть безподатковими:")
            for up in upcoming:
                lines.append(f"{esc(up.lot.ticker)} {q(up.remaining)} шт. з {up.exempt_from.strftime('%d.%m.%Y')} "
                             f"(ще {up.days_left} {days_word(up.days_left)})")
        return Reply("\n".join(lines))

    # --- imports ----------------------------------------------------------------------------------

    def cmd_import(self, args: str):
        from .handlers import Reply

        self._need_tax()
        return Reply(texts.IMPORT_HELP)

    async def handle_document(self, message: dict[str, Any]):
        from .handlers import Reply

        if self.tax is None:
            return Reply(texts.PRIVATE_OFF)
        document = message.get("document") or {}
        name = (document.get("file_name") or "").lower()
        if not name.endswith((".csv", ".txt")):
            return Reply(texts.IMPORT_ONLY_CSV)
        content = await self.telegram.download_file(document["file_id"])
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("cp1250")
        known = {h.ticker for h in self.portfolio.portfolio().holdings} if self.portfolio else set()
        summary = self.tax.import_text(text, known)
        if self.portfolio is not None:
            for ticker in summary.new_tickers:
                self.portfolio.add(_new_holding(ticker))
        await self._fx_ready()
        lines = [
            f"📥 <b>Імпорт {esc(summary.broker)}</b>",
            f"Нових лотів (покупок): {summary.lots_added}, продажів: {summary.sales_added}, "
            f"дивідендів: {summary.dividends_added}; уже були: {summary.duplicates}",
        ]
        if summary.new_tickers:
            lines.append(f"Додано в портфель (без частки): {esc(', '.join(summary.new_tickers))}. "
                         "Частки: /portfolio weight TICKER 12")
        if summary.skipped:
            lines.append("Пропущено: " + esc(", ".join(f"{k} × {v}" for k, v in summary.skipped.items())))
        if summary.errors:
            lines.append("⚠️ Помилки: " + esc("; ".join(summary.errors[:5])))
        lines.append("Далі: /lots · /whatif TICKER КІЛЬКІСТЬ · /taxreport")
        return Reply("\n".join(lines))


def _new_holding(ticker: str):
    from ..portfolio.models import Holding

    return Holding(ticker=ticker)


def format_plan(plan: czech.SalePlan, price: Decimal, currency: str, rate: Decimal) -> str:
    lines = [
        f"<b>🧮 Якщо продати {q(plan.quantity)} {esc(plan.ticker)}</b> сьогодні по {q(price)} {esc(currency)}",
        f"У вас {q(plan.held)} шт.; безподатково за часовим тестом зараз можна продати {q(plan.tax_free_now)}.",
        "",
        "Які лоти вважатимуться проданими (FIFO):",
    ]
    by_status: dict[bool, Decimal] = defaultdict(Decimal)
    for a in plan.allocations[:12]:
        mark = "✅" if a.exempt_time else "💸"
        lines.append(f"{mark} {a.lot.acquired.strftime('%d.%m.%Y')} · {q(a.quantity)} шт. · прибуток {kc(a.gain_czk)}")
    for a in plan.allocations:
        by_status[a.exempt_time] += a.gain_czk
    if len(plan.allocations) > 12:
        lines.append(f"… ще {len(plan.allocations) - 12} лотів")
    after = plan.report_after
    lines.append("")
    if after.value_test_passed:
        lines.append(f"Сума продажів за {plan.day.year} ≤ 100 000 Kč: усе звільнено (§ 4 odst. 1 písm. t).")
    else:
        lines.append(f"Прибуток, що оподатковується: {kc(by_status[False])} (лоти до 3 років).")
        lines.append(f"Додатковий податок за рік ≈ <b>{kc(plan.extra_tax_czk)}</b> за ставкою {rate * 100:.0f} %.")
    pending = [a for a in plan.allocations if not a.exempt_time]
    if pending and by_status[False] > 0 and not after.value_test_passed:
        first = min(czech.first_exempt_day(a.lot.acquired) for a in pending)
        last = max(czech.first_exempt_day(a.lot.acquired) for a in pending)
        lines.append(f"Ці лоти стануть безподатковими з {first.strftime('%d.%m.%Y')} "
                     f"(усі — з {last.strftime('%d.%m.%Y')}).")
    lines.append("\n" + texts.TAX_SHORT_DISCLAIMER)
    return "\n".join(lines)


def format_report(r: czech.YearReport) -> str:
    lines = [
        f"<b>📑 Продажі цінних паперів за {r.year}</b> (курс ЧНБ, FIFO)",
        f"Продажів: {len(r.results)}, виручка разом: {kc(r.gross_proceeds_czk)}",
    ]
    if not r.results:
        lines.append("Продажів не було.")
    elif r.value_test_passed:
        lines.append("✅ Виручка ≤ 100 000 Kč: звільнено повністю (§ 4 odst. 1 písm. t), у декларацію не вносити.")
    else:
        lines += [
            f"✅ Звільнено часовим тестом (> 3 роки): {kc(r.exempt_time_proceeds_czk)}",
            f"💸 Оподатковувана виручка: {kc(r.taxable_proceeds_czk)}, витрати (ціна покупки, комісії): "
            f"{kc(r.taxable_expenses_czk)}",
            f"Основа (§ 10, «ostatní příjmy», прибутки мінус збитки): <b>{kc(r.taxable_base_czk)}</b>",
            f"Орієнтовний податок {r.rate * 100:.0f} %: <b>{kc(r.estimated_tax_czk)}</b>",
        ]
    if r.notice_38v:
        lines.append("⚠️ Звільнений дохід понад 5 000 000 Kč: потрібне повідомлення фінустанові (§ 38v) "
                     "до строку подання декларації, інакше штраф до 15 %.")
    if r.dividends_czk:
        lines.append(f"\nДивіденди: {kc(r.dividends_czk)} брутто, утримано за кордоном {kc(r.dividends_withheld_czk)} "
                     "(§ 8, у декларацію з зарахуванням податку, сплаченого за кордоном).")
    if r.unmatched:
        tickers = ", ".join(sorted({x.sale.ticker for x in r.unmatched}))
        lines.append(f"\n⚠️ Продано більше, ніж є лотів: {esc(tickers)}. Імпортуйте старіші покупки (/import).")
    if r.results:
        lines.append("\n<b>Продажі</b>")
        for res in r.results[:20]:
            exempt = sum((a.proceeds_czk for a in res.allocations if a.exempt_time), Decimal(0))
            lines.append(f"{res.sale.sold.strftime('%d.%m')} {esc(res.sale.ticker)} {q(res.sale.quantity)} шт. · "
                         f"{kc(res.proceeds_czk)}, з них звільнено {kc(exempt)}")
    lines.append("\n" + texts.TAX_SHORT_DISCLAIMER)
    return "\n".join(lines)


def format_reminders(due: list[tuple[str, czech.Upcoming]], *, min_saving: Decimal = Decimal(300)) -> list[str]:
    """One message per (kind, ticker): monthly pie buys would otherwise produce a message per lot."""
    groups: dict[tuple[str, str], list[czech.Upcoming]] = defaultdict(list)
    for kind, up in due:
        groups[(kind, up.lot.ticker)].append(up)
    order = {"today": 0, "soon7": 1, "soon30": 2, "wait": 3}
    out = []
    for (kind, ticker), ups in sorted(groups.items(), key=lambda kv: (order[kv[0][0]], kv[0][1])):
        qty = sum((u.remaining for u in ups), Decimal(0))
        first = min(u.exempt_from for u in ups)
        last = max(u.exempt_from for u in ups)
        lots = f"{len(ups)} лот(и)" if len(ups) > 1 else f"лот від {ups[0].lot.acquired.strftime('%d.%m.%Y')}"
        head = f"{esc(ticker)} {q(qty)} шт. ({lots})"
        if kind == "today":
            out.append(f"✅ <b>Став безподатковим</b>: {head}. Продаж від сьогодні проходить часовий тест.")
        elif kind in ("soon7", "soon30"):
            days = ups[0].days_left
            when = first.strftime("%d.%m.%Y") if first == last else f"{first.strftime('%d.%m')}–{last.strftime('%d.%m.%Y')}"
            out.append(f"⏳ <b>Скоро 3 роки</b>: {head} стане безподатковим {when} (через {days} {days_word(days)}).")
        else:
            saved = sum((u.tax_if_sold_now_czk or Decimal(0) for u in ups), Decimal(0))
            if saved < min_saving:
                continue
            out.append(
                f"💡 <b>Очікування вигідніше</b>: {head}. Продаж зараз ≈ {kc(saved)} податку (якщо продажі за рік "
                f"перевищать 100 000 Kč), а з {last.strftime('%d.%m.%Y')} — 0 Kč. " + texts.TAX_SHORT_DISCLAIMER
            )
    return out


def format_reminder(kind: str, up: czech.Upcoming) -> str:
    return (format_reminders([(kind, up)], min_saving=Decimal(0)) or [""])[0]


def _trim(text: str, limit: int = 4000) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
