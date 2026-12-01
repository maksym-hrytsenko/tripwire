"""Macro data surprises: which "ACTUAL … (FORECAST …)" prints move BTC, ETH or NVDA, and from what size.

    python -m analysis.macro            # writes results/macro.json and src/tripwire/data/macro_surprise.json

FinancialJuice posts every scheduled release as "US CPI YOY ACTUAL 3.1% (FORECAST 3.0%, PREVIOUS 2.9%)". A print
is urgent only when the number misses the forecast by much more than usual for that indicator:

    surprise = actual - forecast
    z = |surprise| / scale,   scale = max(1.4826 * median(|past surprises|), the indicator's reporting step)

(the step keeps an indicator that usually hits the forecast exactly, such as core CPI to 0.1 pp, from turning
every 0.1 miss into a shock). For every print the script checks whether a sharp move (analysis/moves.py,
|z| >= 6) starts from 5 minutes before to 30 minutes after it, and compares big surprises with small ones of the
same indicator: the time of day is the same for both, so a difference comes from the number, not the clock.
Indicators and the threshold are chosen from that comparison (docs/URGENT_STUDY.md, "Сюрприз у макроданих").
"""

from __future__ import annotations

import json
import re
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from tripwire.urgent.macro import parse_print, step_of

from .common import DATA, FJ_START, RESULTS, ROOT, STUDY_END, read_jsonl, write_json

BEFORE, AFTER = 5 * 60, 30 * 60
Z_MOVE = 6.0
MOVE_LEVELS = (4.0, 5.0, 6.0)
Z_MIN = 3.0
MIN_PRINTS = 12  # an indicator needs this many prints with a forecast to have a scale
# The releases markets watch, chosen in advance (not by how often prices moved next to them, which would bias
# the comparison): inflation, the labour market, spending, growth, business surveys.
TIER1 = ("US CPI MOM", "US CPI YOY", "US CORE CPI MOM", "US CORE CPI YOY", "US NONFARM PAYROLLS",
         "US UNEMPLOYMENT RATE", "US AVERAGE EARNINGS MOM", "US PCE PRICE INDEX MOM", "US PCE PRICE INDEX YOY",
         "US CORE PCE PRICE INDEX MOM", "US CORE PCE PRICE INDEX YOY", "US RETAIL SALES MOM", "US CORE RETAIL SALES MOM",
         "US GDP GROWTH RATE QOQ ADV", "US GDP GROWTH RATE QOQ 2ND EST", "US GDP GROWTH RATE QOQ FINAL",
         "US ISM MANUFACTURING PMI", "US ISM SERVICES PMI", "US INITIAL JOBLESS CLAIMS", "US PPI MOM", "US CORE PPI MOM",
         "US JOLTS JOB OPENINGS", "US ADP EMPLOYMENT CHANGE")
OUT = ROOT / "src" / "tripwire" / "data" / "macro_surprise.json"
THRESHOLDS = (1.0, 1.5, 2.0, 2.5, 3.0, 4.0)


@dataclass
class Print:
    t: int
    key: str
    actual: float
    forecast: float
    step: float

    @property
    def surprise(self) -> float:
        return self.actual - self.forecast


def load_prints() -> list[Print]:
    seen: set[tuple[str, int]] = set()
    out = []
    for path in sorted(DATA.glob("tg-financialjuice*.jsonl")):
        for r in read_jsonl(path):
            for line in r["text"].split("\n"):
                p = parse_print(line)
                if p is None or p.forecast is None or (p.key, int(r["t"]) // 3600) in seen:
                    continue  # FinancialJuice repeats a print in later digests
                seen.add((p.key, int(r["t"]) // 3600))
                out.append(Print(int(r["t"]), p.key, p.actual, p.forecast, step_of(p.raw_actual, p.raw_forecast)))
    return sorted(out, key=lambda p: p.t)


def move_onsets(z: float = Z_MOVE) -> list[int]:
    events = json.loads((RESULTS / "moves.json").read_text())["events"]
    return sorted(e["onset"] for e in events if e["strength"] >= z)


def moved(onsets: list[int], t: int) -> bool:
    i = bisect_left(onsets, t - BEFORE)
    return i < len(onsets) and onsets[i] <= t + AFTER


def scales(prints: list[Print]) -> dict[str, dict]:
    by_key: dict[str, list[Print]] = defaultdict(list)
    for p in prints:
        by_key[p.key].append(p)
    out = {}
    for key, ps in by_key.items():
        if len(ps) < MIN_PRINTS:
            continue
        steps = sorted(p.step for p in ps)
        step = steps[len(steps) // 2]  # the usual reporting step; a stray "2.828571%" must not set it
        scale = max(1.4826 * median(abs(p.surprise) for p in ps), step)
        out[key] = {"scale": round(scale, 6), "step": step, "prints": len(ps)}
    return out


def main() -> None:
    prints = [p for p in load_prints() if FJ_START.timestamp() <= p.t < STUDY_END.timestamp()]
    onsets = move_onsets()
    table = scales(prints)
    rows = []
    for p in prints:
        if p.key not in table:
            continue
        z = abs(p.surprise) / table[p.key]["scale"]
        rows.append({"t": p.t, "key": p.key, "z": round(z, 2), "moved": moved(onsets, p.t)})
    per_key: dict[str, dict] = {}
    for key in table:
        ks = [r for r in rows if r["key"] == key]
        big = [r for r in ks if r["z"] >= 2.0]
        small = [r for r in ks if r["z"] < 1.0]
        per_key[key] = {**table[key], "move_rate": round(sum(r["moved"] for r in ks) / len(ks), 3),
                        "big": len(big), "big_moved": sum(r["moved"] for r in big),
                        "small": len(small), "small_moved": sum(r["moved"] for r in small)}
    watched = [k for k in TIER1 if k in per_key]
    sweep = []
    small_rates = {}
    for level in MOVE_LEVELS:
        level_onsets = move_onsets(level)
        flags = {(r["key"], r["t"]): moved(level_onsets, r["t"]) for r in rows if r["key"] in watched}
        small = [k for k, r in zip(flags, (r for r in rows if r["key"] in watched)) if r["z"] < 1.0]
        small_rates[level] = sum(flags[k] for k in small) / max(1, len(small))
        for threshold in THRESHOLDS:
            chosen = [(r["key"], r["t"]) for r in rows if r["key"] in watched and r["z"] >= threshold]
            hits = sum(flags[k] for k in chosen)
            rate = hits / max(1, len(chosen))
            sweep.append({"move_z": level, "z": threshold, "prints": len(chosen), "moved": hits, "rate": round(rate, 3),
                          "lift_vs_small": round(rate / small_rates[level], 2) if small_rates[level] else None,
                          "per_month": round(len(chosen) / 21, 1)})
    small_rate = small_rates[Z_MOVE]
    # Big surprises come with a sharp move 1.8-3x as often as small ones of the same releases, but only a handful
    # of prints are that big in 21 months: too few to tune a threshold. Fixed: only extreme surprises (z >= 3).
    z_min = Z_MIN
    write_json(RESULTS / "macro.json", {"per_indicator": per_key, "watched": watched, "small_rate": round(small_rate, 3),
                                        "sweep": sweep, "z_min": z_min})
    OUT.write_text(json.dumps({
        "_about": "Generated by python -m analysis.macro from the FinancialJuice archive; see docs/URGENT_STUDY.md.",
        "z_min": z_min, "window_min": [-BEFORE // 60, AFTER // 60],
        "indicators": {k: {"scale": per_key[k]["scale"], "step": per_key[k]["step"], "prints": per_key[k]["prints"],
                           "move_rate": per_key[k]["move_rate"]} for k in watched},
    }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"prints with a forecast: {len(prints)}, indicators with a scale: {len(table)}, watched: {len(watched)}")
    print("small surprises (z < 1): move rate " + ", ".join(f"|z|>={k}: {v:.0%}" for k, v in small_rates.items()))
    for s in sweep:
        print(f"move |z| >= {s['move_z']}: surprise z >= {s['z']}: {s['prints']} prints ({s['per_month']}/month), "
              f"moved {s['moved']} = {s['rate']:.0%}, x{s['lift_vs_small']} vs small")
    print("z_min:", z_min)
    for k in watched:
        v = per_key[k]
        print(f"  {k}: scale {v['scale']}, prints {v['prints']}, move rate {v['move_rate']:.0%}, "
              f"big {v['big_moved']}/{v['big']}, small {v['small_moved']}/{v['small']}")


if __name__ == "__main__":
    main()
