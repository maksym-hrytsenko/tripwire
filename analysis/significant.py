"""Significant moves by an absolute threshold: what a holder notices, not what a volatility model flags.

    python -m analysis.significant                    # BTC/ETH 5 %, NVDA its own threshold; writes results/significant.json
    python -m analysis.significant --table            # only the table "threshold -> moves" (3, 5, 7, 10 %)

A move is a change of at least T % from a local extreme to the opposite extreme, reached within at most 7 days:

1. Zigzag with reversal T on 15-minute closes (crypto) or hourly bars with pre- and after-market trading (NVDA):
   a swing ends only when the price turns back by T % from its extreme, so wiggles below T never count.
2. A leg longer than 7 days is a trend, not a reaction: its strongest 7-day stretches of at least T % are kept as
   moves, one after another, the rest of the trend is dropped.
3. For every move: the anchor, the change at 15 min, 1 h, 4 h, 24 h, 3 days and 7 days after it, the time until
   the change first reaches T ("speed"), and
      - reaction type: "instant" when the move has a jump of at least T within 4 hours (anchor = start of the
        jump, to the minute for crypto), "drift" otherwise (anchor = start of the move, it takes up to 7 days);
      - the extreme within 7 days and whether the move held: "reverted" when within 7 days after the extreme the
        price gives back at least half of the move, "full" when it returns to the level before the onset.
4. BTC and ETH moves in the same direction with onsets within 4 hours are one crypto event (the larger leads).
"""

from __future__ import annotations

import argparse
import json
from array import array
from collections import Counter, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

import numpy as np

from .archives import EPOCH
from .common import DATA, RESULTS, STUDY_END, STUDY_START, UTC, ensure_dirs, write_json
from .moves import despike

THRESHOLDS = (3.0, 5.0, 7.0, 10.0)
# NVDA: 7 %, the crypto 5 % scaled by the daily volatility of the study period (NVDA 3.16 %, BTC 2.34 %):
# the same rarity in standard deviations (docs/MOVES_STUDY.md).
DEFAULT_T = {"BTC": 5.0, "ETH": 5.0, "NVDA": 7.0}
MAX_LEG = 7 * 86400
INSTANT = 4 * 3600
WINDOWS = {"15m": 900, "1h": 3600, "4h": 4 * 3600, "24h": 86400, "3d": 3 * 86400, "7d": 7 * 86400}
JOIN = 4 * 3600


@dataclass
class Move:
    asset: str
    onset: int  # the anchor: start of the jump (instant) or of the leg (drift); news must come before it
    end: int  # the opposite extreme
    pct: float  # onset -> end, %
    direction: str
    reach: int  # seconds from the onset until |change| >= T
    reaction: str  # instant | drift
    windows: dict[str, float] = field(default_factory=dict)  # change from the onset at each window, %
    extreme_7d: float = 0.0  # the largest change in the move's direction within 7 days, %
    giveback: float = 0.0  # share of the move given back within 7 days after the extreme
    outcome: str = "held"  # held | reverted | full
    trend: bool = False  # a 7-day stretch of a longer trend
    leg_start: int = 0  # the extreme the whole leg starts from (onset is the jump's start for instant moves)
    jump: float = 0.0  # the largest change within 4 hours inside the leg, %

    @property
    def size(self) -> float:
        return abs(self.pct)


# --- series ---------------------------------------------------------------------------------------------------


def crypto_series(symbol: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(15-minute times, 15-minute closes, 1-minute closes) from the minute archive."""
    minutes = np.fromfile(DATA / f"{symbol}USDT-1m.f32", dtype=np.float32).astype(np.float64)
    base = int(EPOCH.timestamp())
    start = (int(STUDY_START.timestamp()) - 30 * 86400 - base) // 60
    end = min(len(minutes), (int(STUDY_END.timestamp()) + 14 * 86400 - base) // 60)
    idx = np.arange(start + 14, end, 15)  # the close of each 15-minute bar
    return base + (idx - 14) * 60, minutes[idx], minutes


def stock_series(symbol: str) -> tuple[np.ndarray, np.ndarray]:
    bars = json.loads((DATA / f"yahoo-{symbol}-1h.json").read_text())["bars"]
    t = np.array([b[0] for b in bars], dtype=np.int64)
    c, _ = despike(np.array([b[1] for b in bars], dtype=np.float64))
    keep = (t >= STUDY_START.timestamp() - 30 * 86400) & (t < STUDY_END.timestamp() + 14 * 86400)
    return t[keep], c[keep]


# --- zigzag ---------------------------------------------------------------------------------------------------


def zigzag(closes, threshold: float) -> list[int]:
    """Indexes of swing extremes: every leg between two of them changes by at least `threshold` (a fraction).
    The last point is the current, not yet confirmed extreme."""
    n = len(closes)
    if n < 2:
        return []
    hi = lo = 0
    swings: list[int] = []
    trend, ext = 0, 0
    for i in range(1, n):
        p = closes[i]
        if trend == 0:  # until the first move of `threshold`, track both extremes
            if p > closes[hi]:
                hi = i
            if p < closes[lo]:
                lo = i
            if hi > lo and closes[hi] / closes[lo] - 1 >= threshold:
                swings, trend, ext = [lo], 1, hi
            elif lo > hi and closes[lo] / closes[hi] - 1 <= -threshold:
                swings, trend, ext = [hi], -1, lo
            continue
        if trend == 1:
            if p > closes[ext]:
                ext = i
            elif p / closes[ext] - 1 <= -threshold:
                swings.append(ext)
                trend, ext = -1, i
        else:
            if p < closes[ext]:
                ext = i
            elif p / closes[ext] - 1 >= threshold:
                swings.append(ext)
                trend, ext = 1, i
    if trend:
        swings.append(ext)
    return swings


def strongest_stretches(times: np.ndarray, closes: np.ndarray, a: int, b: int, up: bool,
                        threshold: float) -> list[tuple[int, int]]:
    """Non-overlapping stretches of at most 7 days inside [a, b] moving by >= threshold in the leg's direction."""
    best = None
    lo = deque()  # sliding extreme (min for an up leg, max for a down leg) over the last 7 days
    for j in range(a, b + 1):
        while lo and times[j] - times[lo[0]] > MAX_LEG:
            lo.popleft()
        while lo and ((closes[lo[-1]] >= closes[j]) if up else (closes[lo[-1]] <= closes[j])):
            lo.pop()
        lo.append(j)
        i = lo[0]
        change = closes[j] / closes[i] - 1
        if (up and change >= threshold or not up and change <= -threshold) and \
                (best is None or abs(change) > abs(best[2])):
            best = (i, j, change)
    if best is None:
        return []
    i, j, _ = best
    return strongest_stretches(times, closes, a, i, up, threshold) + [(i, j)] + \
        strongest_stretches(times, closes, j, b, up, threshold)


def _at(times: np.ndarray, closes: np.ndarray, t: float) -> float | None:
    k = int(np.searchsorted(times, t, side="right")) - 1
    return float(closes[k]) if 0 <= k < len(closes) else None


def burst(times: np.ndarray, closes: np.ndarray, i: int, j: int, up: bool) -> tuple[int, int, float]:
    """The largest change in the leg's direction within at most 4 hours: (start index, end index, change)."""
    best = (i, i, 0.0)
    start = i
    for k in range(i + 1, j + 1):
        while times[k] - times[start] > INSTANT:
            start += 1
        seg = closes[start:k]
        if not len(seg):
            continue
        m = start + int(np.argmin(seg) if up else np.argmax(seg))
        change = closes[k] / closes[m] - 1
        if (change > best[2]) if up else (change < best[2]):
            best = (m, k, change)
    return best


def _minute_extreme(minutes: np.ndarray, t: int, up: bool) -> tuple[int, float] | None:
    """The low (before a rise) or high (before a fall) to the minute, within the 15-minute bars around t."""
    base_minute = int(EPOCH.timestamp())
    k0 = (t - base_minute) // 60 - 15
    seg = minutes[max(0, k0):k0 + 31]
    if not len(seg):
        return None
    k = int(np.argmin(seg) if up else np.argmax(seg))
    return base_minute + (max(0, k0) + k) * 60, float(seg[k])


def describe(asset: str, times: np.ndarray, closes: np.ndarray, i: int, j: int, threshold: float,
             trend: bool, minutes: np.ndarray | None = None) -> Move:
    """A leg i -> j. Its anchor (the moment news would have to precede) is the start of a jump when the leg has
    one of at least the threshold within 4 hours ("instant"), else the start of the leg ("drift")."""
    up = closes[j] > closes[i]
    onset, start_price = int(times[i]), float(closes[i])
    if minutes is not None:
        found = _minute_extreme(minutes, onset, up)
        if found:
            onset, start_price = found
    bi, bj, jump = burst(times, closes, i, j, up)
    instant = abs(jump) >= threshold
    if instant:  # the jump starts at the last bar before a quarter of it is done, not at an earlier flat extreme
        q = bi
        while q < bj and abs(closes[q + 1] / closes[bi] - 1) < 0.25 * abs(jump):
            q += 1
        bi = q
    a = bi if instant else i
    anchor, base = (int(times[a]), float(closes[a])) if instant else (onset, start_price)
    if instant and minutes is not None:
        found = _minute_extreme(minutes, anchor, up)
        if found:
            anchor, base = found
    end_t = int(times[j])
    pct = (float(closes[j]) / start_price - 1) * 100
    k = a
    while k <= j and abs(closes[k] / base - 1) < threshold:  # speed: first time the change reaches the threshold
        k += 1
    reach = max(0, int(times[min(k, j)]) - anchor)
    windows = {}
    for name, w in WINDOWS.items():
        p = _at(times, closes, anchor + w)
        if p is not None and anchor + w <= times[-1]:
            windows[name] = round((p / base - 1) * 100, 2)
    stop = int(np.searchsorted(times, anchor + MAX_LEG, side="right"))
    seg = closes[a:stop]
    extreme = (float(seg.max()) if up else float(seg.min())) if len(seg) else float(closes[j])
    # Held or reverted, seen from the anchor (the news): how much of the largest move within 7 days is still there
    # at 7 days (or at the latest price for a recent move). "full": back at or beyond the level before it.
    ext_pct = (extreme / base - 1) * 100
    last = windows.get("7d", windows[max(windows, key=lambda w: WINDOWS[w])] if windows else ext_pct)
    kept = last / ext_pct if ext_pct else 0.0
    outcome = "full" if kept <= 0 else ("reverted" if kept < 0.5 else "held")
    return Move(asset, anchor, end_t, round(pct, 2), "up" if up else "down", reach,
                "instant" if instant else "drift", windows, round(ext_pct, 2), round(max(0.0, 1 - kept), 2),
                outcome, trend, leg_start=onset, jump=round(jump * 100, 2))


def moves(asset: str, threshold_pct: float) -> list[Move]:
    t = threshold_pct / 100
    if asset in ("BTC", "ETH"):
        times, closes, minutes = crypto_series(asset)
    else:
        (times, closes), minutes = stock_series(asset), None
    swings = zigzag(closes, t)
    out = []
    for a, b in zip(swings, swings[1:]):
        up = closes[b] > closes[a]
        if times[b] - times[a] <= MAX_LEG:
            out.append(describe(asset, times, closes, a, b, t, False, minutes))
        else:
            out += [describe(asset, times, closes, i, j, t, True, minutes)
                    for i, j in strongest_stretches(times, closes, a, b, up, t)]
    lo, hi = STUDY_START.timestamp(), STUDY_END.timestamp()
    return [m for m in out if lo <= m.onset < hi and m.size >= threshold_pct]


def events(found: dict[str, list[Move]]) -> list[dict]:
    """One event per crypto move (BTC and ETH joined) and per NVDA move."""
    out = []
    crypto = sorted(found.get("BTC", []) + found.get("ETH", []), key=lambda m: m.onset)
    groups: list[list[Move]] = []
    for m in crypto:
        g = groups[-1] if groups else None
        if g and m.onset - g[0].onset <= JOIN and m.direction == g[0].direction and m.asset not in {x.asset for x in g}:
            g.append(m)
        else:
            groups.append([m])
    for group, ms in [("crypto", g) for g in groups] + [("nvda", [m]) for m in found.get("NVDA", [])]:
        lead = max(ms, key=lambda m: m.size)
        out.append({"id": f"{group}-{datetime.fromtimestamp(lead.onset, UTC):%Y%m%d-%H%M}", "group": group,
                    "onset": min(m.onset for m in ms), "end": lead.end, "lead": lead.asset, "pct": lead.pct,
                    "direction": lead.direction, "reaction": lead.reaction, "reach": lead.reach,
                    "outcome": lead.outcome, "trend": lead.trend, "assets": [m.asset for m in ms],
                    "moves": {m.asset: asdict(m) for m in ms}})
    return sorted(out, key=lambda e: e["onset"])


def daily_vol(asset: str) -> float:
    if asset in ("BTC", "ETH"):
        times, closes, _ = crypto_series(asset)
        step = 96
    else:
        times, closes = stock_series(asset)
        days = json.loads((DATA / f"yahoo-{asset}-1d.json").read_text())["bars"]
        c = np.array([b[1] for b in days if STUDY_START.timestamp() <= b[0] < STUDY_END.timestamp()])
        return float(np.std(np.diff(np.log(c))) * 100)
    c = closes[::step]
    return float(np.std(np.diff(np.log(c))) * 100)


def table() -> list[dict]:
    rows = []
    months = (STUDY_END - STUDY_START).days / 30.44
    for asset in ("BTC", "ETH", "NVDA"):
        vol = daily_vol(asset)
        for t in THRESHOLDS:
            ms = moves(asset, t)
            c = Counter(m.reaction for m in ms)
            o = Counter(m.outcome for m in ms)
            rows.append({"asset": asset, "threshold": t, "daily_vol": round(vol, 2), "moves": len(ms),
                         "per_month": round(len(ms) / months, 1), "instant": c["instant"], "drift": c["drift"],
                         "held": o["held"], "reverted": o["reverted"] + o["full"],
                         "median_reach_h": round(float(np.median([m.reach for m in ms])) / 3600, 1) if ms else None})
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--table", action="store_true")
    args = ap.parse_args()
    ensure_dirs()
    rows = table()
    print(f"{'asset':5} {'T%':>4} {'σ day':>6} {'moves':>6} {'/mo':>5} {'inst':>5} {'drift':>6} {'held':>5} "
          f"{'revert':>7} {'reach h':>8}")
    for r in rows:
        print(f"{r['asset']:5} {r['threshold']:>4} {r['daily_vol']:>6} {r['moves']:>6} {r['per_month']:>5} "
              f"{r['instant']:>5} {r['drift']:>6} {r['held']:>5} {r['reverted']:>7} {r['median_reach_h']:>8}")
    write_json(RESULTS / "significant-thresholds.json", rows)
    if args.table:
        return
    found = {a: moves(a, t) for a, t in DEFAULT_T.items()}
    write_json(RESULTS / "significant.json", {"thresholds": DEFAULT_T, "events": events(found)})
    print({a: len(v) for a, v in found.items()})


if __name__ == "__main__":
    main()
