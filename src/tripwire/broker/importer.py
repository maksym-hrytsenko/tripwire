"""Two-step import: stage a file (parse, compare with what is stored, cross-check) and, after the owner
confirms, commit it. Everything personal stays in the encrypted store; the original file is kept as an
encrypted copy in DATA_DIR/files/.

Idempotency: every operation carries the broker's id (order id + time for trades); an operation
already stored, or the same trade from another file format (same ticker, day and quantity), is a
duplicate. Re-sending a file or overlapping periods adds nothing twice.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..portfolio.models import Holding
from ..portfolio.positions import positions
from ..private import PrivateStore
from ..tax import czech
from ..tax.models import Dividend, Lot, Sale, Split
from .formats import parse_file
from .models import CashMove, ImportBatch

PENDING_TTL = timedelta(hours=24)
QTY_EPS = Decimal("0.000001")
SECTIONS = {"lots": Lot, "sales": Sale, "splits": Split, "dividends": Dividend, "cash": CashMove}


@dataclass
class Preview:
    pending_id: str
    file_name: str
    batch: ImportBatch
    new: dict[str, int]
    duplicates: dict[str, int]
    already_imported: bool
    gaps: list[tuple[date, date]] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)  # broker's positions vs our lots at period end
    unmatched_sales: list[str] = field(default_factory=list)
    new_tickers: list[str] = field(default_factory=list)
    missing_before: date | None = None  # the records hold less than the broker: purchases before this day are unknown

    @property
    def total_new(self) -> int:
        return sum(self.new.values())


@dataclass
class CommitResult:
    added: dict[str, int]
    holdings_added: list[str]
    weights_updated: bool
    coverage: list[tuple[date, date]]
    missing_before: date | None = None  # purchases before this day are still missing (see BrokerImporter.missing_before)


def _dedupe_key(kind: str, item: Any) -> tuple | None:
    """Same trade seen through another file format (no shared id): ticker, day and quantity."""
    if kind == "lots":
        return ("lots", item.ticker, item.acquired, item.quantity.quantize(QTY_EPS))
    if kind == "sales":
        return ("sales", item.ticker, item.sold, item.quantity.quantize(QTY_EPS))
    if kind == "dividends":
        return ("dividends", item.ticker, item.paid, item.gross.quantize(QTY_EPS))
    if kind == "splits":
        return ("splits", item.ticker, item.day)
    return None


def price_symbol(ticker: str, isin: str) -> str:
    """Yahoo symbol: Irish/Luxembourg UCITS funds trade on the London exchange."""
    return f"{ticker}.L" if isin[:2] in ("IE", "LU") else ""


class BrokerImporter:
    def __init__(self, store: PrivateStore, *, files_dir: Path | None = None, portfolio=None):
        self.store = store
        self.files_dir = files_dir
        self.portfolio = portfolio  # PortfolioService or None

    # --- stored data --------------------------------------------------------------------

    def stored(self, section: str) -> list:
        return [SECTIONS[section].from_dict(d) for d in self.store.get(section, [])]

    def coverage(self) -> list[tuple[date, date]]:
        spans = sorted((date.fromisoformat(c["start"]), date.fromisoformat(c["end"]))
                       for c in self.store.get("coverage", []) if c.get("start") and c.get("end"))
        merged: list[tuple[date, date]] = []
        for start, end in spans:
            if merged and start <= merged[-1][1] + timedelta(days=1):
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        return merged

    def last_import(self) -> datetime | None:
        stamps = [datetime.fromisoformat(c["imported_at"]) for c in self.store.get("coverage", [])]
        return max(stamps) if stamps else None

    def missing_before(self) -> date | None:
        """The first covered day, while the broker's latest positions are larger than the recorded purchases give:
        the statements from before that day were never imported. None when everything matches."""
        saved = self.store.get("broker_positions")
        spans = self.coverage()
        if not saved or not spans:
            return None
        reported = {t: Decimal(q) for t, q in saved["quantities"].items()}
        pairs = differences(reported, date.fromisoformat(saved["end"]), self.stored("lots"), self.stored("sales"),
                            self.stored("splits"))
        return spans[0][0] if any(theirs > ours for _, theirs, ours in pairs) else None

    def remember_positions(self, batch: ImportBatch) -> None:
        """Keep the broker's newest positions, so the history can be checked again after older statements arrive."""
        saved = self.store.get("broker_positions")
        if batch.positions and batch.period_end and (not saved or batch.period_end.isoformat() >= saved["end"]):
            self.store.set("broker_positions", {"end": batch.period_end.isoformat(),
                                                "quantities": {p.ticker: str(p.quantity) for p in batch.positions}})

    # --- staging -------------------------------------------------------------------------

    def stage(self, data: bytes, file_name: str = "", *, now: datetime | None = None) -> Preview:
        now = now or datetime.now(timezone.utc)
        batch = parse_file(data, file_name)
        sha = hashlib.sha256(data).hexdigest()
        already = any(f["sha256"] == sha for f in self.store.get("files", []))

        new_batch = ImportBatch(**{**batch.__dict__, "lots": [], "sales": [], "splits": [], "dividends": [], "cash": []})
        new, dups = {}, {}
        for section in SECTIONS:
            existing = self.stored(section)
            refs = {x.ref for x in existing if x.ref}
            keys = {_dedupe_key(section, x) for x in existing} - {None}
            fresh = []
            for item in getattr(batch, section):
                key = _dedupe_key(section, item)
                if (item.ref and item.ref in refs) or (key is not None and key in keys):
                    continue
                fresh.append(item)
                refs.add(item.ref)
                if key is not None:
                    keys.add(key)
            setattr(new_batch, section, fresh)
            new[section] = len(fresh)
            dups[section] = len(getattr(batch, section)) - len(fresh)

        preview = Preview(pending_id=uuid.uuid4().hex[:10], file_name=file_name, batch=new_batch, new=new,
                          duplicates=dups, already_imported=already)
        self._cross_check(preview, batch)
        known = {h.ticker for h in self.portfolio.portfolio().holdings} if self.portfolio else set()
        preview.new_tickers = sorted({p.ticker for p in batch.positions} - known) if batch.positions else \
            sorted({l.ticker for l in new_batch.lots} - known)

        pending = {k: v for k, v in self.store.get("pending_imports", {}).items()
                   if datetime.fromisoformat(v["created"]) > now - PENDING_TTL}
        pending[preview.pending_id] = {"created": now.isoformat(), "file_name": file_name, "sha256": sha,
                                       "batch": new_batch.to_dict(), "positions_batch_end":
                                       batch.period_end.isoformat() if batch.period_end else None}
        self.store.set("pending_imports", pending)
        self._save_file(sha, data, file_name, batch, now)
        return preview

    def _cross_check(self, preview: Preview, full: ImportBatch) -> None:
        lots = [*self.stored("lots"), *preview.batch.lots]
        sales = [*self.stored("sales"), *preview.batch.sales]
        splits = [*self.stored("splits"), *preview.batch.splits]
        # Gaps: periods not covered by any statement between the first and the last one.
        spans = self.coverage()
        if full.period_start and full.period_end:
            spans = sorted([*spans, (full.period_start, full.period_end)])
        merged: list[tuple[date, date]] = []
        for start, end in spans:
            if merged and start <= merged[-1][1] + timedelta(days=1):
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                if merged:
                    preview.gaps.append((merged[-1][1] + timedelta(days=1), start - timedelta(days=1)))
                merged.append((start, end))
        # Sales that find no lot: purchases are missing.
        results, _ = czech.replay(lots, sales, lambda c, d: Decimal(1), splits)
        preview.unmatched_sales = sorted({f"{r.sale.ticker} {r.sale.sold.isoformat()}" for r in results if r.unmatched > QTY_EPS})
        # Broker's open positions at the end of the statement vs what our records give.
        if full.positions and full.period_end:
            pairs = differences({p.ticker: p.quantity for p in full.positions}, full.period_end, lots, sales, splits)
            preview.mismatches = [f"{t}: у виписці {_q(theirs)}, за операціями {_q(ours)}" for t, theirs, ours in pairs]
            if pairs and all(theirs > ours for _, theirs, ours in pairs):
                preview.missing_before = spans[0][0]

    # --- commit ---------------------------------------------------------------------------

    def commit(self, pending_id: str, *, now: datetime | None = None) -> CommitResult:
        now = now or datetime.now(timezone.utc)
        pending = self.store.get("pending_imports", {})
        entry = pending.pop(pending_id, None)
        if entry is None:
            raise ValueError("цей імпорт уже записано, скасовано або застарів; надішліть файл ще раз")
        batch = ImportBatch.from_dict(entry["batch"])
        added = {}
        for section in SECTIONS:
            items = getattr(batch, section)
            existing = self.store.get(section, [])
            refs = {d.get("ref") for d in existing if d.get("ref")}
            fresh = [i.to_dict() for i in items if not i.ref or i.ref not in refs]  # in case of a double tap
            added[section] = len(fresh)
            if fresh:
                self.store.set(section, [*existing, *fresh])
        coverage = self.store.get("coverage", [])
        coverage.append({"start": batch.period_start.isoformat() if batch.period_start else None,
                         "end": batch.period_end.isoformat() if batch.period_end else None,
                         "source": batch.source, "sha256": entry["sha256"], "imported_at": now.isoformat()})
        self.store.set("coverage", coverage)
        self.store.set("pending_imports", pending)
        self.remember_positions(batch)
        holdings_added, weights = self._sync_portfolio(batch)
        return CommitResult(added, holdings_added, weights, self.coverage(), self.missing_before())

    def cancel(self, pending_id: str) -> bool:
        pending = self.store.get("pending_imports", {})
        found = pending.pop(pending_id, None) is not None
        self.store.set("pending_imports", pending)
        return found

    def _sync_portfolio(self, batch: ImportBatch) -> tuple[list[str], bool]:
        """New tickers join the portfolio; a statement that is the newest one also refreshes the weights."""
        if self.portfolio is None:
            return [], False
        current = {h.ticker for h in self.portfolio.portfolio().holdings}
        tickers = [p.ticker for p in batch.positions] or sorted({l.ticker for l in batch.lots})
        added = []
        for ticker in tickers:
            if ticker in current:
                continue
            isin = batch.isins.get(ticker, "")
            kind = "etf" if isin[:2] in ("IE", "LU") else "stock"
            self.portfolio.add(Holding(ticker=ticker, kind=kind, price_symbol=price_symbol(ticker, isin),
                                       name=batch.names.get(ticker, "") if batch.names.get(ticker) != ticker else ""))
            added.append(ticker)
        newest = max((e for _, e in self.coverage()), default=None)
        if not batch.positions or not batch.period_end or (newest and batch.period_end < newest):
            return added, False
        total = sum((p.value_account or Decimal(0) for p in batch.positions), Decimal(0))
        if total <= 0:
            return added, False
        weights = {p.ticker: float(round((p.value_account or Decimal(0)) / total * 100, 2)) for p in batch.positions}

        def edit(portfolio) -> None:
            for h in portfolio.holdings:
                h.weight = weights.get(h.ticker) or None

        self.portfolio.change(edit)
        return added, True

    # --- encrypted copies of the files ------------------------------------------------------

    def _save_file(self, sha: str, data: bytes, file_name: str, batch: ImportBatch, now: datetime) -> None:
        files = self.store.get("files", [])
        if any(f["sha256"] == sha for f in files):
            return
        if self.files_dir is not None:
            self.files_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.files_dir, 0o700)
            path = self.files_dir / f"{sha[:16]}.enc"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(self.store.encrypt(data))
        files.append({"sha256": sha, "name": file_name[:120], "received": now.isoformat(), "source": batch.source,
                      "start": batch.period_start.isoformat() if batch.period_start else None,
                      "end": batch.period_end.isoformat() if batch.period_end else None, "size": len(data)})
        self.store.set("files", files)

    def read_file(self, sha: str) -> bytes:
        if self.files_dir is None:
            raise FileNotFoundError(sha)
        return self.store.decrypt((self.files_dir / f"{sha[:16]}.enc").read_bytes())


def differences(reported: dict[str, Decimal], end: date, lots: list[Lot], sales: list[Sale],
                splits: list[Split]) -> list[tuple[str, Decimal, Decimal]]:
    """(ticker, broker's quantity, ours) where the broker's positions on `end` differ from the recorded operations."""
    held = positions([l for l in lots if l.acquired <= end], [s for s in sales if s.sold <= end],
                     [s for s in splits if s.day <= end])
    out = []
    for ticker in sorted(set(reported) | {t for t, p in held.items() if p.quantity > QTY_EPS}):
        ours = held[ticker].quantity if ticker in held else Decimal(0)
        theirs = reported.get(ticker, Decimal(0))
        if abs(ours - theirs) > Decimal("0.0001"):
            out.append((ticker, theirs, ours))
    return out


def _q(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text
