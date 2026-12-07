"""Broker files sent to the bot: preview, confirm, write; monthly statement reminders. Owner only."""

from __future__ import annotations

import html
import logging
from datetime import date
from decimal import Decimal
from typing import Any

from ..broker import reminders
from ..broker.formats import UnknownFormat
from ..broker.importer import Preview
from ..preferences import Preferences
from . import texts

log = logging.getLogger(__name__)

MAX_FILE = 15_000_000
KINDS_UK = {"lots": "покупок (лотів)", "sales": "продажів", "splits": "поділів акцій", "dividends": "дивідендів",
            "cash": "грошових операцій"}


def esc(value: str) -> str:
    return html.escape(value, quote=False)


def d(day: date | None) -> str:
    return day.strftime("%d.%m.%Y") if day else "?"


def money(value: Decimal, currency: str) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + f" {currency}"


def format_preview(p: Preview) -> str:
    b = p.batch
    source = {"trading212-statement-pdf": "виписка PDF", "trading212-csv": "експорт CSV"}.get(b.source, b.source)
    lines = [f"📥 <b>{esc(b.broker)}</b>, {esc(source)}: {d(b.period_start)} – {d(b.period_end)}"]
    if p.already_imported:
        lines.append("Цей самий файл уже надсилали.")
    new = [f"{KINDS_UK[k]} {v}" for k, v in p.new.items() if v]
    lines.append("Нове: " + (", ".join(new) if new else "нічого, усе вже є в базі"))
    dups = sum(p.duplicates.values())
    if dups:
        lines.append(f"Уже були (пропускаються): {dups}")
    if b.lots or b.sales:
        cur = b.account_currency
        bought = sum((l.cost for l in b.lots), Decimal(0))
        sold = sum((s.proceeds for s in b.sales), Decimal(0))
        lines.append(f"Куплено на {money(bought, cur)}, продано на {money(sold, cur)}, комісії {money(b.fees_total, cur)}")
    if b.dividends:
        lines.append(f"Дивіденди: {len(b.dividends)} виплат")
    deposits = [c for c in b.cash if c.kind == "deposit"]
    if deposits:
        lines.append(f"Поповнень рахунку: {len(deposits)}")
    tickers = sorted({x.ticker for x in [*b.lots, *b.sales]})
    if tickers:
        lines.append(f"Інструменти ({len(tickers)}): {esc(', '.join(tickers[:30]))}")
    if p.new_tickers:
        lines.append(f"Нові в портфелі: {esc(', '.join(p.new_tickers))}")
    if b.splits:
        lines.append("Поділи: " + ", ".join(f"{esc(s.ticker)} 1:{s.ratio.normalize()} ({d(s.day)})" for s in b.splits)
                     + " — дати покупок для 3-річного тесту зберігаються")

    problems = []
    for start, end in p.gaps:
        problems.append(f"немає виписки за {d(start)} – {d(end)}"
                        + (" (позиції сходяться, тож операцій там, найімовірніше, не було)" if not p.mismatches else ""))
    if p.missing_before:
        problems.append(texts.HISTORY_MISSING.format(day=d(p.missing_before))
                        + f" (не сходиться позицій: {len(p.mismatches)})")
    elif p.mismatches:
        problems.append("кількість не збігається з позиціями брокера: " + "; ".join(p.mismatches[:6]))
    if p.unmatched_sales:
        problems.append("продажі без відповідних покупок (бракує старішої виписки): " + ", ".join(p.unmatched_sales[:6]))
    if b.problems:
        problems.append(f"нерозпізнані рядки: {len(b.problems)}")
    if b.skipped:
        problems.append("пропущено: " + ", ".join(f"{k} × {v}" for k, v in b.skipped.items()))
    lines.append("\n⚠️ <b>Проблеми</b>:\n• " + "\n• ".join(esc(x) for x in problems) if problems
                 else "\n✅ Перевірка: проблем не знайдено" + (", позиції збігаються з брокером." if b.positions else "."))
    if p.total_new:
        lines.append("\nЗаписати в базу?")
    return "\n".join(lines)


class BrokerCommands:
    """Mixin for BotController; expects self.importer (BrokerImporter | None) and self.telegram."""

    async def handle_document(self, message: dict[str, Any]):
        from .handlers import Reply

        if self.importer is None:
            return Reply(texts.PRIVATE_OFF)
        document = message.get("document") or {}
        if int(document.get("file_size") or 0) > MAX_FILE:
            return Reply(texts.IMPORT_TOO_BIG)
        try:
            content = await self.telegram.download_file(document["file_id"], max_bytes=MAX_FILE)
        except Exception as exc:
            log.warning("document download failed", extra={"error": type(exc).__name__})
            return Reply(texts.IMPORT_DOWNLOAD_FAILED)
        return self.stage_reply(content, document.get("file_name") or "file")

    def stage_reply(self, content: bytes, file_name: str, head: str = ""):
        """A file from Telegram or from the reports mailbox: the preview and the confirm buttons."""
        from .handlers import Reply

        try:
            preview = self.importer.stage(content, file_name)
        except UnknownFormat as exc:
            return Reply(texts.IMPORT_UNKNOWN.format(reason=esc(str(exc))))
        except Exception:
            log.exception("import staging failed")
            return Reply(texts.IMPORT_UNKNOWN.format(reason="внутрішня помилка під час читання"))
        keyboard = None
        if preview.total_new:
            keyboard = [[("✅ Записати", f"imp:ok:{preview.pending_id}"), ("✖️ Скасувати", f"imp:no:{preview.pending_id}")]]
        else:
            self.importer.cancel(preview.pending_id)
        return Reply(head + format_preview(preview), keyboard)

    def import_callback(self, action: str, pending_id: str):
        from .handlers import Reply

        if self.importer is None:
            return Reply(texts.PRIVATE_OFF)
        if action == "no":
            self.importer.cancel(pending_id)
            return Reply("✖️ Імпорт скасовано, нічого не записано. Копія файлу лишилась зашифрованою; /files")
        try:
            result = self.importer.commit(pending_id)
        except ValueError as exc:
            return Reply(f"⚠️ {esc(str(exc))}")
        added = ", ".join(f"{KINDS_UK[k]} +{v}" for k, v in result.added.items() if v) or "нічого нового"
        spans = "; ".join(f"{d(s)} – {d(e)}" for s, e in result.coverage)
        lines = [f"✅ <b>Дані оновлено</b>: {added}.", f"Покрито виписками: {spans}"]
        if result.holdings_added:
            lines.append(f"Додано в портфель: {esc(', '.join(result.holdings_added))}")
        if result.weights_updated:
            lines.append("Частки портфеля оновлено за позиціями з виписки.")
        if result.missing_before:
            lines.append("⚠️ " + texts.HISTORY_MISSING.format(day=d(result.missing_before)) + ".")
        else:
            lines.append("Нагадування про звіт цього місяця вимкнено. Далі: /lots · /whatif · /chart")
        return Reply("\n".join(lines))

    def cmd_files(self, args: str):
        from .handlers import Reply

        if self.importer is None:
            return Reply(texts.PRIVATE_OFF)
        files = self.importer.store.get("files", [])
        if not files:
            return Reply("Файлів ще не було. Як отримати звіт: /import")
        lines = ["<b>🗄 Отримані файли</b> (зберігаються зашифровано на сервері)"]
        for f in files[-15:]:
            lines.append(f"{f['received'][:10]} · {esc(f['name'])} · {f.get('start') or '?'} – {f.get('end') or '?'}")
        spans = "; ".join(f"{d(s)} – {d(e)}" for s, e in self.importer.coverage())
        lines.append(f"\nПокрито: {spans or '—'}")
        return Reply("\n".join(lines))

    def cmd_reminders(self, args: str):
        from .handlers import Reply

        value = args.strip().lower()
        if value in ("on", "off"):
            self.prefs.update(lambda p: setattr(p, "report_reminder_enabled", value == "on"))
            return Reply(texts.SAVED)
        if value:
            parts = value.split()
            if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
                raise ValueError("Формат: /reminders 6 10 10:00 (перше, повторне, час) · /reminders off")

            def change(p: Preferences) -> None:
                p.report_reminder_day, p.report_reminder_repeat_day = int(parts[0]), int(parts[1])
                p.report_reminder_time = parts[2].zfill(5)

            self.prefs.update(change)
        p = self.prefs.current
        state = "увімкнено" if p.report_reminder_enabled else "вимкнено"
        spans = self.importer.coverage() if self.importer else []
        start, end = reminders.requested_period(
            date.today(), spans[-1][1] if spans else None,
            incomplete=self.importer is not None and self.importer.missing_before() is not None)
        return Reply(
            f"🔔 Нагадування про звіт брокера: <b>{state}</b>. {p.report_reminder_day} числа о {p.report_reminder_time}, "
            f"повтор {p.report_reminder_repeat_day} числа, далі щотижня, не більше {p.report_reminder_max} на місяць; "
            "після імпорту цього місяця нагадувань більше немає.\n"
            "Змінити: /reminders 6 10 10:00 · /reminders off\n\n" + texts.report_instructions(start, end)
        )
