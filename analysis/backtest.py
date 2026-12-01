"""Backtest of the bot's urgent filter (levels 1-2 and the gate) on the archive of its own live sources.

    python -m analysis.backtest                       # default thresholds, writes results/backtest.json
    python -m analysis.backtest --sweep               # thresholds 60..90: pushes, precision, recall

Stream: every headline of FinancialJuice, WuBlockchain and the Fed (the sources the bot reads live), in time
order, through the bot's UrgentFilter with the assets BTC, ETH, NVDA, then the bot's merging of one event
(UrgentGate, 6 hours). Level 3 (the model) is not run: no real API calls in development.

- hit: a sharp move (|z| >= --z-crypto for BTC/ETH, --z-nvda for NVDA, analysis/moves.py) of a pushed
  asset starts between 60 minutes before and 60 minutes after the push (for NVDA also while the push falls
  inside the bar that moved, e.g. overnight);
- precision = pushes with a hit / pushes; random = the same share for pushes at random moments
  (what precision luck alone would give);
- recall = moves with a push nearby / moves; "explained" counts only moves the reverse study found a cause for
  (a news filter cannot catch a move without news);
- leave-one-out: exemplars from the same days as a headline are hidden while it is scored;
- out of sample: exemplars from the first months only, scores on the last 12 months.
"""

from __future__ import annotations

import argparse
import json
import random
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from tripwire.models import RawItem
from tripwire.pipeline.gate import UrgentGate
from tripwire.pipeline.normalize import normalize
from tripwire.storage.db import Database
from tripwire.urgent.events import EventClassifier
from tripwire.urgent.filter import SimilaritySettings, UrgentFilter
from tripwire.urgent.similarity import ExemplarIndex

from . import news
from .build_filter import build
from .common import FJ_START, RESULTS, STUDY_END, UTC, write_json

ASSETS = ["BTC", "ETH", "NVDA"]
LIVE = {"fj", "wu", "fed"}
SPLIT = datetime(2025, 12, 1, tzinfo=UTC).timestamp()  # train before, test from here
WINDOW_BEFORE, WINDOW_AFTER = 3600, 3600


@dataclass
class Push:
    t: int
    title: str
    source: str
    type: str
    score: int
    assets: list[str]
    similarity: float
    hit: dict | None = None


def stream_start() -> int:
    return int(FJ_START.timestamp())


class LeaveOutIndex(ExemplarIndex):
    """Exemplars from the same days as the headline are hidden: a headline must not match itself."""

    now: int = 0

    def nearest(self, text, types=None):
        day = datetime.fromtimestamp(self.now, UTC).date()
        keep = [i for i, e in enumerate(self.exemplars)
                if not e.when or abs((datetime.fromisoformat(e.when).date() - day).days) > 1]
        if len(keep) == len(self.exemplars):
            return super().nearest(text, types)
        full, vectors = self.exemplars, self._vectors
        self.exemplars, self._vectors = [full[i] for i in keep], [vectors[i] for i in keep]
        try:
            return super().nearest(text, types)
        finally:
            self.exemplars, self._vectors = full, vectors


def make_filter(index_data: dict | None, use_similarity: bool = True) -> UrgentFilter:
    import tomllib
    from importlib import resources

    data = tomllib.loads(resources.files("tripwire.data").joinpath("urgent.toml").read_text(encoding="utf-8"))
    index = LeaveOutIndex.from_dict(index_data) if (index_data and use_similarity) else None
    from tripwire.urgent.macro import MacroSurprise

    return UrgentFilter(EventClassifier(data), index, SimilaritySettings.from_dict(data.get("similarity", {})),
                        MacroSurprise.load())


def run_filter(flt: UrgentFilter, items: list[news.News], threshold: int, merge_hours: int = 6) -> list[Push]:
    db = Database(":memory:")
    gate = UrgentGate(db)
    pushes = []
    for n in items:
        if flt.index is not None:
            flt.index.now = n.t
        signal = flt.evaluate(n.title, n.title, ASSETS, official=n.source == "fed")
        if signal is None or not signal.can_be_urgent(threshold):
            continue
        when = datetime.fromtimestamp(n.t, UTC)
        item = normalize(RawItem(source_id=n.source, source_name=n.source, title=n.title, url="", published_at=when),
                         when)
        decision = gate.admit(item_id=item.id, key=signal.key, event_type=signal.event_type, coins=signal.assets,
                              tokens=item.tokens, line=n.title, now=when, merge_window=timedelta(hours=merge_hours))
        if decision.action == "push":
            pushes.append(Push(n.t, n.title, n.source, signal.type.id, signal.score, signal.assets, signal.similarity))
    db.close()
    return pushes


class Moves:
    def __init__(self, z_crypto: float, z_nvda: float, explained: set[str]):
        events = json.loads((RESULTS / "moves.json").read_text())["events"]
        self.by_group: dict[str, list[dict]] = defaultdict(list)
        for e in events:
            own = [m for m in e["moves"] if m["asset"] != "QQQ"]
            z = max(abs(m["z"]) for m in own)
            if z >= (z_crypto if e["group"] == "crypto" else z_nvda):
                peak = max(own, key=lambda m: abs(m["z"]))["peak"]
                self.by_group[e["group"]].append({**e, "peak": peak, "explained": e["id"] in explained})
        for g in self.by_group.values():
            g.sort(key=lambda e: e["onset"])
        self.onsets = {g: [e["onset"] for e in v] for g, v in self.by_group.items()}

    def near(self, group: str, t: int) -> dict | None:
        events, onsets = self.by_group.get(group, []), self.onsets.get(group, [])
        i = bisect_left(onsets, t - WINDOW_BEFORE - 12 * 3600)
        best = None
        for e in events[i:]:
            if e["onset"] > t + WINDOW_AFTER:
                break
            inside = e["onset"] <= t <= e["peak"] if group == "nvda" else False
            if t - WINDOW_BEFORE <= e["onset"] <= t + WINDOW_AFTER or inside:
                if best is None or e["strength"] > best["strength"]:
                    best = e
        return best

    def in_period(self, group: str, start: int, end: int) -> list[dict]:
        return [e for e in self.by_group.get(group, []) if start <= e["onset"] < end]


def groups_of(assets: list[str]) -> set[str]:
    return {"nvda" if a == "NVDA" else "crypto" for a in assets}


def score_pushes(pushes: list[Push], moves: Moves) -> None:
    for p in pushes:
        hits = [m for g in groups_of(p.assets) if (m := moves.near(g, p.t))]
        p.hit = max(hits, key=lambda m: m["strength"]) if hits else None


def recall(pushes: list[Push], moves: Moves, start: int, end: int) -> dict[str, dict]:
    out = {}
    for group in ("crypto", "nvda"):
        times = sorted(p.t for p in pushes if group in groups_of(p.assets))
        evs = moves.in_period(group, start, end)

        def caught(e: dict) -> bool:
            i = bisect_left(times, e["onset"] - WINDOW_AFTER)
            return any(t <= e["onset"] + WINDOW_BEFORE or (group == "nvda" and e["onset"] <= t <= e["peak"])
                       for t in times[i:i + 50])

        explained = [e for e in evs if e["explained"]]
        out[group] = {"moves": len(evs), "caught": sum(caught(e) for e in evs),
                      "explained": len(explained), "explained_caught": sum(caught(e) for e in explained)}
    return out


def random_precision(pushes: list[Push], moves: Moves, start: int, end: int, seed: int = 5) -> float:
    """The hit rate of the same pushes moved to random moments: what luck alone gives."""
    rng = random.Random(seed)
    hits = total = 0
    for _ in range(20):
        for p in pushes:
            t = rng.randrange(start, end)
            total += 1
            hits += any(moves.near(g, t) for g in groups_of(p.assets))
    return hits / total if total else 0.0


def summarize(pushes: list[Push], moves: Moves, start: int, end: int) -> dict:
    period = [p for p in pushes if start <= p.t < end]
    months = (end - start) / (30.44 * 86400)
    hits = sum(1 for p in period if p.hit)
    rec = recall(period, moves, start, end)
    by_type = defaultdict(lambda: [0, 0])
    for p in period:
        by_type[p.type][0] += 1
        by_type[p.type][1] += bool(p.hit)
    return {"pushes": len(period), "per_month": round(len(period) / months, 1), "hits": hits,
            "precision": round(hits / len(period), 3) if period else 0.0,
            "random_precision": round(random_precision(period, moves, start, end), 3),
            "recall": rec, "by_type": {k: {"pushes": v[0], "hits": v[1]} for k, v in by_type.items()}}


def explained_ids() -> set[str]:
    rows = json.loads((RESULTS / "attribution.json").read_text())
    return {r["id"] for r in rows if r["confidence"] != "none"}


def live_items(start: int, end: int) -> list[news.News]:
    return [n for n in news.load(False) if n.source in LIVE and start <= n.t < end]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--threshold", type=int, default=75)
    ap.add_argument("--z-crypto", type=float, default=8.0)
    ap.add_argument("--z-nvda", type=float, default=6.0)
    ap.add_argument("--sweep", action="store_true")
    args = ap.parse_args()
    rows = json.loads((RESULTS / "attribution.json").read_text())
    full_index = json.loads((RESULTS / "exemplars.json").read_text()) if (RESULTS / "exemplars.json").exists() \
        else build(rows)
    moves = Moves(args.z_crypto, args.z_nvda, explained_ids())
    start, end = stream_start(), int(STUDY_END.timestamp())
    items = live_items(start, end)
    print(f"stream: {len(items)} headlines from {datetime.fromtimestamp(start, UTC):%Y-%m-%d} "
          f"({Counter(n.source for n in items)})")

    if args.sweep:
        rows_out = []
        for label, index in (("rules only", None), ("rules + similarity", full_index)):
            flt = make_filter(index, use_similarity=index is not None)
            for threshold in (60, 65, 70, 75, 80, 85, 90):
                pushes = run_filter(flt, items, threshold)
                score_pushes(pushes, moves)
                s = summarize(pushes, moves, start, end)
                rows_out.append({"filter": label, "threshold": threshold, **s})
                r = s["recall"]
                print(f"{label:20} {threshold:3} pushes {s['pushes']:4} ({s['per_month']:4}/mo) precision "
                      f"{s['precision']:.0%} (random {s['random_precision']:.0%}) recall crypto "
                      f"{r['crypto']['caught']}/{r['crypto']['moves']} expl {r['crypto']['explained_caught']}/"
                      f"{r['crypto']['explained']} · nvda {r['nvda']['caught']}/{r['nvda']['moves']} expl "
                      f"{r['nvda']['explained_caught']}/{r['nvda']['explained']}")
        write_json(RESULTS / "backtest-sweep.json", rows_out)
        return

    flt = make_filter(full_index)
    pushes = run_filter(flt, items, args.threshold)
    score_pushes(pushes, moves)
    periods = {}
    for months in (3, 6, 12, 24):
        p_start = max(start, end - int(months * 30.44 * 86400))
        periods[f"{months}m"] = {"from": datetime.fromtimestamp(p_start, UTC).strftime("%Y-%m-%d"),
                                 **summarize(pushes, moves, p_start, end)}
    # out of sample: exemplars from the first months only, scored on the last 12 months
    train_index = build(rows, until=SPLIT)
    oos = run_filter(make_filter(train_index), [n for n in items if n.t >= SPLIT], args.threshold)
    score_pushes(oos, moves)
    result = {"threshold": args.threshold, "z_crypto": args.z_crypto, "z_nvda": args.z_nvda, "periods": periods,
              "out_of_sample": summarize(oos, moves, int(SPLIT), end),
              "pushes": [{"utc": datetime.fromtimestamp(p.t, UTC).strftime("%Y-%m-%d %H:%M"), "type": p.type,
                          "score": p.score, "assets": p.assets, "source": p.source, "title": p.title,
                          "similarity": p.similarity,
                          "hit": ({"onset": p.hit["onset_utc"], "group": p.hit["group"], "pct": p.hit["pct"],
                                   "z": p.hit["strength"]} if p.hit else None)} for p in pushes]}
    write_json(RESULTS / "backtest.json", result)
    for name, s in periods.items():
        r = s["recall"]
        print(f"{name:>3} from {s['from']}: pushes {s['pushes']} ({s['per_month']}/mo), precision {s['precision']:.0%} "
              f"(random {s['random_precision']:.0%}), recall crypto {r['crypto']['caught']}/{r['crypto']['moves']} "
              f"(explained {r['crypto']['explained_caught']}/{r['crypto']['explained']}), nvda "
              f"{r['nvda']['caught']}/{r['nvda']['moves']} (explained {r['nvda']['explained_caught']}/"
              f"{r['nvda']['explained']})")
    o = result["out_of_sample"]
    print(f"out of sample (from {datetime.fromtimestamp(SPLIT, UTC):%Y-%m-%d}): pushes {o['pushes']}, "
          f"precision {o['precision']:.0%} (random {o['random_precision']:.0%}), recall {o['recall']}")
    print("by type (24m):", periods["24m"]["by_type"])


if __name__ == "__main__":
    main()
