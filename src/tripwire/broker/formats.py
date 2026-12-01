"""Recognises a broker file by its content (not its name) and turns it into an ImportBatch."""

from __future__ import annotations

from ..tax.importers import import_csv
from .models import ImportBatch
from .trading212_pdf import NotAStatement, parse_statement

SOURCES = {"Trading 212": "trading212-csv", "Interactive Brokers": "ibkr-csv", "CSV": "generic-csv"}


class UnknownFormat(ValueError):
    """The file is not one of the supported broker formats; the message is shown to the user."""


def parse_file(data: bytes, filename: str = "") -> ImportBatch:
    if data[:5] == b"%PDF-":
        try:
            return parse_statement(data)
        except NotAStatement:
            raise UnknownFormat("PDF не схожий на виписку Trading 212 (Activity statement).") from None
        except Exception as exc:  # a broken PDF must not break the bot
            raise UnknownFormat(f"PDF не вдалося прочитати ({type(exc).__name__}).") from None
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = data.decode("cp1250")
        except UnicodeDecodeError:
            raise UnknownFormat("Файл не текстовий і не PDF.") from None
    try:
        result = import_csv(text)
    except ValueError as exc:
        raise UnknownFormat(str(exc)) from None
    batch = ImportBatch(broker=result.broker, source=SOURCES.get(result.broker, "generic-csv"),
                        lots=result.lots, sales=result.sales, dividends=result.dividends, splits=result.splits,
                        names=dict(result.names), skipped=dict(result.skipped), problems=list(result.errors))
    days = [l.acquired for l in result.lots] + [s.sold for s in result.sales] + [d.paid for d in result.dividends]
    if days:
        batch.period_start, batch.period_end = min(days), max(days)
    if result.lots or result.sales:
        batch.account_currency = (result.lots or result.sales)[0].currency
    for item in [*result.lots, *result.sales]:
        if item.isin:
            batch.isins[item.ticker] = item.isin
    return batch
