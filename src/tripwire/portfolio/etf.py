"""ETF constituents from public holdings data, refreshed weekly without manual entry.

- CSV: iShares ("Detailed holdings and analytics" → CSV link on the fund page), Invesco, Global X, Xtrackers.
- XLSX: SPDR's daily holdings file (ssga.com, "Daily holdings" → XLSX) and Vanguard's holdings export. Read
  with the standard library (the file is a zip of XML sheets).
- SEC N-PORT (`nport:<US ticker>`, e.g. `nport:VOO`): the full portfolio every US-registered fund files with
  the SEC (quarterly, public with a delay of up to two months). A UCITS fund such as VUAA or VFEA has no
  filing of its own: use its US twin on the same index (VOO for the S&P 500, VWO for FTSE emerging markets).
  N-PORT has names and ISINs, no tickers: tickers come from the SEC's company list by name.

The table parser looks for a header row with a ticker (or name) column and a weight column, so it copes with
the preamble lines issuers put on top. Manual entry stays possible (`/etf <ETF> set AAPL 4.5, MSFT 4.1`).
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from xml.etree import ElementTree

import httpx

from .models import Constituent

TICKER_COLUMNS = ("ticker", "symbol", "issuer ticker", "holding ticker", "ticker symbol")
NAME_COLUMNS = ("name", "security name", "holding", "holding name", "description", "company", "security")
WEIGHT_COLUMNS = ("weight (%)", "weight", "% of net assets", "% of fund", "weight %", "% weight", "percent of fund",
                  "market value weight", "weighting", "% of net assets (%)")
CLASS_COLUMNS = ("asset class", "asset type", "type")
NON_EQUITY = re.compile(r"cash|money market|futures|derivative|fx|currency|collateral", re.IGNORECASE)
KEEP = 50


def _find(header: list[str], names: tuple[str, ...]) -> int | None:
    lowered = [h.strip().lower() for h in header]
    for name in names:
        if name in lowered:
            return lowered.index(name)
    return None


def _number(value: str) -> float | None:
    cleaned = value.strip().replace("%", "").replace(",", "").replace(" ", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_holdings_csv(text: str) -> list[Constituent]:
    return parse_holdings_rows(list(csv.reader(io.StringIO(text.lstrip("\ufeff")))))


def parse_holdings_rows(rows: list[list[str]]) -> list[Constituent]:
    for start, header in enumerate(rows):
        weight_col = _find(header, WEIGHT_COLUMNS)
        ticker_col = _find(header, TICKER_COLUMNS)
        name_col = _find(header, NAME_COLUMNS)
        if weight_col is not None and (ticker_col is not None or name_col is not None):
            break
    else:
        raise ValueError("no header with ticker/name and weight columns found")
    class_col = _find(header, CLASS_COLUMNS)

    out: list[Constituent] = []
    for row in rows[start + 1 :]:
        if len(row) <= weight_col:
            continue
        weight = _number(row[weight_col])
        if weight is None or weight <= 0:
            continue
        if class_col is not None and class_col < len(row) and NON_EQUITY.search(row[class_col]):
            continue
        ticker = row[ticker_col].strip().upper() if ticker_col is not None and ticker_col < len(row) else ""
        name = row[name_col].strip() if name_col is not None and name_col < len(row) else ""
        if ticker in ("", "-", "--") and not name:
            continue
        out.append(Constituent(ticker=ticker if ticker not in ("-", "--") else "", name=name, weight=weight))
    out.sort(key=lambda c: -c.weight)
    return out[:KEEP]


# --- XLSX (SPDR, Vanguard) ------------------------------------------------------------------------------------

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_CELL = re.compile(r"([A-Z]+)(\d+)")


def _column(ref: str) -> int:
    letters = _CELL.match(ref).group(1)
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx(data: bytes) -> list[list[str]]:
    """Rows of the first sheet as text (shared and inline strings, numbers as written)."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ElementTree.fromstring(zf.read("xl/sharedStrings.xml"))
            shared = ["".join(t.text or "" for t in si.iter(f"{{{_NS['m']}}}t")) for si in root.findall("m:si", _NS)]
        sheets = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        if not sheets:
            raise ValueError("no worksheet in the file")
        root = ElementTree.fromstring(zf.read(sheets[0]))
    rows = []
    for row in root.iter(f"{{{_NS['m']}}}row"):
        cells: dict[int, str] = {}
        for c in row.findall("m:c", _NS):
            kind, value = c.get("t"), c.find("m:v", _NS)
            if kind == "s" and value is not None:
                text = shared[int(value.text)]
            elif kind == "inlineStr":
                text = "".join(t.text or "" for t in c.iter(f"{{{_NS['m']}}}t"))
            else:
                text = value.text if value is not None and value.text else ""
            cells[_column(c.get("r", "A1"))] = text
        rows.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
    return rows


# --- SEC N-PORT -----------------------------------------------------------------------------------------------

NPORT = "{http://www.sec.gov/edgar/nport}"
SEC_FUNDS = "https://www.sec.gov/files/company_tickers_mf.json"
SEC_COMPANIES = "https://www.sec.gov/files/company_tickers.json"
SEC_FILINGS = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={series}&type=NPORT-P&dateb=&owner=include"
               "&count=10&output=atom")
_SUFFIX = re.compile(r"\b(inc|corp|corporation|co|company|ltd|plc|the|class [a-z]|cl [a-z]|holdings?|group|sa|nv|ag|"
                     r"se|adr|reg|com|common|ord|shs)\b\.?", re.IGNORECASE)


def name_key(name: str) -> str:
    plain = re.sub(r"[^a-z0-9 ]", " ", _SUFFIX.sub(" ", name.lower().replace("/the", " ").replace("&", " and ")))
    return " ".join(plain.split())


def parse_nport(xml: bytes, tickers: dict[str, str] | None = None) -> list[Constituent]:
    """Equity positions of an N-PORT filing by weight; tickers by company name when a name list is given."""
    root = ElementTree.fromstring(xml)
    out = []
    for sec in root.iter(f"{NPORT}invstOrSec"):
        if (sec.findtext(f"{NPORT}assetCat") or "") not in ("EC", "EP"):
            continue
        weight = _number(sec.findtext(f"{NPORT}pctVal") or "")
        if weight is None or weight <= 0:
            continue
        name = (sec.findtext(f"{NPORT}name") or sec.findtext(f"{NPORT}title") or "").strip()
        ticker = (tickers or {}).get(name_key(name)) or (tickers or {}).get(name_key(sec.findtext(f"{NPORT}title") or ""), "")
        out.append(Constituent(ticker=ticker, name=name, weight=round(weight, 4)))
    out.sort(key=lambda c: -c.weight)
    return out[:KEEP]


async def _sec_json(client: httpx.AsyncClient, url: str) -> dict:
    response = await client.get(url)
    response.raise_for_status()
    return response.json()


async def fetch_nport(client: httpx.AsyncClient, fund_ticker: str) -> list[Constituent]:
    funds = await _sec_json(client, SEC_FUNDS)
    series = next((row[1] for row in funds["data"] if row[3] == fund_ticker.upper()), None)
    if series is None:
        raise ValueError(f"{fund_ticker}: not a US-registered fund in the SEC list")
    feed = await client.get(SEC_FILINGS.format(series=series))
    feed.raise_for_status()
    match = re.search(r"<filing-href>(https://www\.sec\.gov/Archives/edgar/data/\d+/\d+)/[^<]*</filing-href>", feed.text)
    if match is None:
        raise ValueError(f"{fund_ticker}: no N-PORT filing found")
    doc = await client.get(match.group(1) + "/primary_doc.xml")
    doc.raise_for_status()
    companies = await _sec_json(client, SEC_COMPANIES)
    tickers: dict[str, str] = {}
    for row in companies.values():
        tickers.setdefault(name_key(row["title"]), row["ticker"].upper())
    return parse_nport(doc.content, tickers)


async def fetch_holdings(client: httpx.AsyncClient, url: str) -> list[Constituent]:
    """A holdings source: an issuer's CSV or XLSX link, or nport:<US fund ticker>."""
    if url.lower().startswith("nport:"):
        return await fetch_nport(client, url.split(":", 1)[1].strip())
    response = await client.get(url)
    response.raise_for_status()
    if response.content[:2] == b"PK":  # XLSX is a zip
        return parse_holdings_rows(read_xlsx(response.content))
    return parse_holdings_csv(response.text)


def parse_manual(text: str) -> list[Constituent]:
    """"AAPL 4.5, MSFT 4.1, NVDA 3.9" -> constituents (bot command /etf X set ...)."""
    out = []
    for part in text.split(","):
        bits = part.split()
        if len(bits) < 2:
            raise ValueError(f"expected 'TICKER weight', got {part.strip()!r}")
        weight = _number(bits[-1])
        if weight is None or not 0 < weight <= 100:
            raise ValueError(f"bad weight in {part.strip()!r}")
        out.append(Constituent(ticker=bits[0].upper(), name=" ".join(bits[1:-1]), weight=weight))
    return sorted(out, key=lambda c: -c.weight)
