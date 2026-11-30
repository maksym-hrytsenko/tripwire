"""Historical impact statistics: which event types and sources really move markets.

An event counts as *measured* when at least one of its watched assets has an `ok` reaction in a
primary (intraday) window without another event overlapping it, and as *impactful* when any such
reaction has |z| >= threshold.

Score adjustment for a new item (event type T, source S):

    rate_g   = impactful / measured over all events (the background rate)
    adj(X)   = max_adjust * n/(n + prior_events) * clamp((rate_X - rate_g) / 0.5, -1, 1)
    adjust   = clamp(round(0.6 * adj(T) + 0.4 * adj(S)), ±max_adjust)

With little data n/(n + prior_events) is close to 0, so the current rules dominate; the
statistics take over smoothly as events accumulate.
"""

from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field

from ..storage.db import Database
from .reaction import parse_window

MIN_EVENTS_TOTAL = 5
MIN_HINT_EVENTS = 3


@dataclass
class GroupStats:
    key: str
    measured: int = 0
    impactful: int = 0
    abs_z_sum: float = 0.0

    @property
    def rate(self) -> float:
        return self.impactful / self.measured if self.measured else 0.0

    @property
    def mean_abs_z(self) -> float:
        return self.abs_z_sum / self.measured if self.measured else 0.0


@dataclass
class HistoryHint:
    event_type: str
    asset_label: str
    measure: str
    window: str
    mean_abs_move: float
    events: int
    impactful: int

    def move_text(self) -> str:
        if self.measure == "diff":
            return f"±{self.mean_abs_move * 100:.0f} б.п."
        return f"±{self.mean_abs_move:.2f}%"


@dataclass
class Snapshot:
    by_type: dict[str, GroupStats] = field(default_factory=dict)
    by_source: dict[str, GroupStats] = field(default_factory=dict)
    total: GroupStats = field(default_factory=lambda: GroupStats("all"))
    # (event_type, asset_label, measure, window) -> list of (move, z)
    moves: dict[tuple[str, str, str, str], list[tuple[float, float]]] = field(default_factory=dict)
    pending: int = 0
    overlapped: int = 0


class ImpactStats:
    def __init__(self, db: Database, *, windows: list[str], z_threshold: float = 2.0, max_adjust: int = 15,
                 prior_events: int = 10, ttl_seconds: float = 300.0):
        self.db = db
        intraday = [w for w in windows if parse_window(w).total_seconds() <= 4 * 3600]
        self.primary_windows = intraday or list(windows)
        self.hint_window = max(self.primary_windows, key=lambda w: parse_window(w))
        self.z_threshold = z_threshold
        self.max_adjust = max_adjust
        self.prior_events = prior_events
        self.ttl = ttl_seconds
        self._snapshot: Snapshot | None = None
        self._loaded_at = 0.0

    # --- loading ---------------------------------------------------------------

    def invalidate(self) -> None:
        self._snapshot = None

    def snapshot(self) -> Snapshot:
        if self._snapshot is None or time.monotonic() - self._loaded_at > self.ttl:
            self._snapshot = self._load()
            self._loaded_at = time.monotonic()
        return self._snapshot

    def _load(self) -> Snapshot:
        snap = Snapshot()
        try:
            rows = self.db.query(
                "SELECT item_id, event_type, source_id, asset_label, measure, win, status, move, z, overlap"
                " FROM reactions"
            )
        except Exception:  # table not created yet (tracking disabled)
            return snap
        events: dict[str, dict] = {}
        for row in rows:
            if row["status"] == "pending":
                snap.pending += 1
                continue
            if row["status"] != "ok" or row["win"] not in self.primary_windows and row["win"] != self.hint_window:
                continue
            if row["overlap"]:
                snap.overlapped += 1
                continue
            ev = events.setdefault(row["item_id"], {"type": row["event_type"], "source": row["source_id"], "zmax": 0.0})
            if row["win"] in self.primary_windows:
                ev["zmax"] = max(ev["zmax"], abs(row["z"]))
                ev["measured"] = True
            if row["win"] == self.hint_window:
                key = (row["event_type"], row["asset_label"], row["measure"], row["win"])
                snap.moves.setdefault(key, []).append((row["move"], row["z"]))

        by_type: dict[str, GroupStats] = defaultdict(lambda: GroupStats(""))
        by_source: dict[str, GroupStats] = defaultdict(lambda: GroupStats(""))
        for ev in events.values():
            if not ev.get("measured"):
                continue
            hit = ev["zmax"] >= self.z_threshold
            for group, key in ((by_type, ev["type"]), (by_source, ev["source"]), (None, None)):
                stats = snap.total if group is None else group[key]
                stats.key = stats.key or (key or "all")
                stats.measured += 1
                stats.impactful += hit
                stats.abs_z_sum += ev["zmax"]
        snap.by_type, snap.by_source = dict(by_type), dict(by_source)
        return snap

    # --- use -------------------------------------------------------------------------

    def _group_adjust(self, stats: GroupStats | None, global_rate: float) -> float:
        if stats is None or not stats.measured:
            return 0.0
        shrink = stats.measured / (stats.measured + self.prior_events)
        delta = max(-1.0, min(1.0, (stats.rate - global_rate) / 0.5))
        return self.max_adjust * shrink * delta

    def adjustment(self, event_type: str, source_id: str) -> tuple[int, str]:
        snap = self.snapshot()
        if snap.total.measured < MIN_EVENTS_TOTAL:
            return 0, ""
        rate_g = snap.total.rate
        a_type = self._group_adjust(snap.by_type.get(event_type), rate_g)
        a_src = self._group_adjust(snap.by_source.get(source_id), rate_g)
        adjust = int(max(-self.max_adjust, min(self.max_adjust, round(0.6 * a_type + 0.4 * a_src))))
        if not adjust:
            return 0, ""
        t = snap.by_type.get(event_type)
        s = snap.by_source.get(source_id)
        parts = []
        if t:
            parts.append(f"type {event_type} {t.impactful}/{t.measured}")
        if s:
            parts.append(f"source {source_id} {s.impactful}/{s.measured}")
        return adjust, f"market history {adjust:+d} ({', '.join(parts)} vs {rate_g:.0%} overall)"

    def hint(self, event_type: str) -> HistoryHint | None:
        snap = self.snapshot()
        best: HistoryHint | None = None
        best_z = -1.0
        for (etype, label, measure, window), values in snap.moves.items():
            if etype != event_type or len(values) < MIN_HINT_EVENTS:
                continue
            mean_abs_z = sum(abs(z) for _, z in values) / len(values)
            if mean_abs_z > best_z:
                best_z = mean_abs_z
                best = HistoryHint(
                    event_type=etype,
                    asset_label=label,
                    measure=measure,
                    window=window,
                    mean_abs_move=sum(abs(m) for m, _ in values) / len(values),
                    events=len(values),
                    impactful=sum(abs(z) >= self.z_threshold for _, z in values),
                )
        return best

    def adjustments_table(self) -> list[tuple[str, GroupStats, int]]:
        """Rows for the report: ("type"/"source", stats, the adjustment this group alone contributes)."""
        snap = self.snapshot()
        rate_g = snap.total.rate
        enough = snap.total.measured >= MIN_EVENTS_TOTAL
        rows = []
        for kind, groups, weight in (("type", snap.by_type, 0.6), ("source", snap.by_source, 0.4)):
            for stats in sorted(groups.values(), key=lambda g: (-g.rate, -g.measured)):
                adj = round(weight * self._group_adjust(stats, rate_g)) if enough else 0
                rows.append((kind, stats, adj))
        return rows
