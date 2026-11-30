"""Turn a real Trading 212 statement PDF into an anonymised fixture of extracted rows.

    .venv/bin/python tools/anonymize_statement.py statement.pdf tests/fixtures/t212_statement_rows.txt

Keeps the structure (sections, columns, number and date formats, currencies, split pairs) and a
sample of rows; removes the name, client and account ids, replaces order ids, scales quantities
and money by a constant factor, and drops most rows. Review the output before committing it.
"""

from __future__ import annotations

import re
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from tripwire.broker.trading212_pdf import DATETIME_RE, ISIN_RE, pdf_lines, number  # noqa: E402

FACTOR = Decimal("0.37")
NUM = re.compile(r"^(-?[\d\s]+,\d+|-?\d+)(\s*\S*)$")


def scale(cell: str) -> str:
    match = NUM.match(cell.replace(" ", " "))
    if not match:
        return cell
    value = number(match.group(1)) * FACTOR
    places = len(match.group(1).split(",")[1]) if "," in match.group(1) else 0
    text = f"{value:.{places}f}".replace(".", ",")
    return text + match.group(2)


def main(src: str, dst: str, keep_every: int = 6) -> None:
    rows = pdf_lines(Path(src).read_bytes())
    out, order, kept = [], 0, 0
    for cells in rows:
        joined = " | ".join(cells)
        if re.search(r"\d{6,}", joined) and not (DATETIME_RE.match(cells[0]) or (len(cells) > 1 and ISIN_RE.match(cells[1]))):
            continue  # client / account ids and the name line next to them
        if "КЛИЕНТА" in joined or "CLIENT" in joined.upper() or "Идентификатор счета" in joined:
            continue
        is_trade = DATETIME_RE.match(cells[0]) and len(cells) > 4 and ISIN_RE.match(cells[2])
        if is_trade:
            kept += 1
            is_split = any("дробление" in c.lower() or "split" in c.lower() for c in cells)
            if not is_split and kept % keep_every:
                continue
            order += 1
            cells = [cells[0], cells[1], cells[2], f"9{order:010d}", cells[3 + 1],
                     *[scale(c) if i in (5, 7) or i >= 12 else c for i, c in enumerate(cells) if i >= 5]]
        elif DATETIME_RE.match(cells[0]) or (len(cells) > 1 and ISIN_RE.match(cells[1])):
            kept += 1
            if kept % 2:
                continue
            if DATETIME_RE.match(cells[0]):  # cash transaction
                cells = [cells[0], cells[1], *[scale(c) for c in cells[2:]]]
            elif len(cells) > 4 and re.match(r"\d\d\.\d\d\.\d{4}", cells[4]):  # dividend
                cells = [scale(c) if i in (3, 6, 8, 10) else c for i, c in enumerate(cells)]
            else:  # open position: quantity and values scale, prices and FX stay
                cells = [scale(c) if i in (2, 5, 6, 8, 9) else c for i, c in enumerate(cells)]
        elif re.fullmatch(r"\d+/\d+", joined) or joined.strip().lower() in ("обычные часы", "торговли"):
            continue  # page numbers and the wrapped session label
        elif len(cells) == 2 and NUM.match(cells[1].replace("\u00a0", " ")):
            cells = [cells[0], scale(cells[1])]  # overview totals
        out.append(" | ".join(cells))
        if joined.strip().lower() in ("глоссарий", "glossary"):
            break
    Path(dst).write_text("\n".join(out) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
