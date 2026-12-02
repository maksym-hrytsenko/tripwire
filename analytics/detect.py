"""Sharp moves in pure Python: the method of analysis/moves.py for the server, which has no numpy.

The same rules, so new events continue the study's list without a seam (docs/URGENT_STUDY.md):

- BTC, ETH: 1-minute closes; r = ln(P(t) / P(t - window)) for 15 min, 1 hour, 1 day; z = r / sigma with
  sigma = 1.4826 * median(|r|) over the trailing 30 days (90 for 1 day), sampled every 15/30/240 minutes, fixed per
  UTC day. Exceedances closer than 90 minutes form one move; onset = the last opposite extreme before the peak.
  BTC and ETH moves within one hour are one event.
- NVDA (QQQ as the market reference): 1-hour bars with pre- and after-market trading against the same hour of
  the trailing 40 days, daily bars against the trailing 120 days; isolated bad prints are smoothed first.

tests/test_analytics.py checks this module against the study's own numbers on the same data.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from statistics import median
from typing import Callable, Sequence
from zoneinfo import ZoneInfo

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
CRYPTO_WINDOWS = {"15m": 15, "1h": 60, "1d": 1440}
CRYPTO_LOOKBACK_DAYS = {"15m": 30, "1h": 30, "1d": 90}
CRYPTO_STEP = {"15m": 15, "1h": 30, "1d": 240}
CLUSTER_GAP_MIN = 90
DETECT_Z = 3.0  # clusters are formed from |z| >= 3 hits, as in the study; events are kept from EVENT_Z
EVENT_Z = 6.0
SPIKE = 0.03
GROUP_ASSETS = {"crypto": ("BTC", "ETH"), "nvda": ("NVDA",)}


@dataclass
class Move:
    asset: str
    onset: int
    peak: int
    window: str
    z: float
    pct: float
    z_by_window: dict[str, float] = field(default_factory=dict)
    pct_by_window: dict[str, float] = field(default_factory=dict)

    @property
    def strength(self) -> float:
        return abs(self.z)


@dataclass
class Event:
    id: str
    group: str
    onset: int
    moves: list[Move]

    @property
    def own(self) -> list[Move]:
        return [m for m in self.moves if m.asset in GROUP_ASSETS[self.group]]

    @property
    def lead(self) -> Move:
        return max(self.own, key=lambda m: m.strength)

    @property
    def strength(self) -> float:
        return max(m.strength for m in self.own)

    def to_record(self) -> dict:
        lead = self.lead
        market = [m for m in self.moves if m.asset not in GROUP_ASSETS[self.group]]
        return {
            "id": self.id, "group": self.group, "onset": self.onset, "peak": lead.peak,
            "direction": "up" if lead.z > 0 else "down", "strength": round(self.strength, 2), "pct": lead.pct,
            "lead": lead.asset, "assets": [m.asset for m in self.own],
            "moves": {m.asset: {"onset": m.onset, "peak": m.peak, "window": m.window, "z": m.z_by_window,
                                "pct": m.pct_by_window} for m in self.moves},
            "market_z": market[0].z if market else None,
        }


# --- crypto ---------------------------------------------------------------------------------------------------


@dataclass
class MinuteSeries:
    """Close of every minute from `start` (unix seconds, a UTC midnight); gaps carry the previous close."""

    start: int
    closes: list[float]

    @classmethod
    def from_candles(cls, candles: Sequence[Sequence[float]], start: int) -> "MinuteSeries":
        closes: list[float] = []
        prev = None
        expected = start
        for row in candles:
            t, c = int(row[0]), float(row[4])
            if t < start:
                prev = c
                continue
            while expected < t and prev is not None:
                closes.append(prev)
                expected += 60
            if expected < t:  # nothing before the first candle: start there
                expected = t
                start = t if not closes else start
            closes.append(c)
            prev = c
            expected = t + 60
        return cls(start, closes)

    def ts(self, i: int) -> int:
        return self.start + 60 * i


def crypto_z(series: MinuteSeries, minutes: int, name: str, scan_from: int) -> tuple[list[float], list[float]]:
    """r and z for every minute index >= scan_from (NaN before)."""
    closes = series.closes
    n = len(closes)
    logp = [math.log(c) if c > 0 else float("nan") for c in closes]
    r = [float("nan")] * n
    for i in range(minutes, n):
        r[i] = logp[i] - logp[i - minutes]
    z = [float("nan")] * n
    lookback = CRYPTO_LOOKBACK_DAYS[name] * 1440
    step = CRYPTO_STEP[name]
    base_minute = series.start // 60
    sigma_by_day: dict[int, float] = {}
    for i in range(max(scan_from, minutes), n):
        day = (base_minute + i) // 1440
        if day not in sigma_by_day:
            end = day * 1440 - base_minute  # index of the day's first minute
            begin = end - lookback
            sigma = float("nan")
            if begin >= minutes:
                first = begin + (-(base_minute + begin)) % step
                sample = [abs(r[j]) for j in range(first, end, step) if r[j] == r[j] and r[j] != 0]
                if len(sample) > 50:
                    sigma = 1.4826 * median(sample)
            sigma_by_day[day] = sigma
        sigma = sigma_by_day[day]
        if sigma == sigma and sigma > 0 and r[i] == r[i]:
            z[i] = r[i] / sigma
    return r, z


def _clusters(hits: list[tuple], gap: float) -> list[list[tuple]]:
    clusters: list[list[tuple]] = []
    for hit in hits:
        if clusters and hit[0] - clusters[-1][-1][0] <= gap:
            clusters[-1].append(hit)
        else:
            clusters.append([hit])
    return clusters


def crypto_moves(asset: str, series: MinuteSeries, scan_from: int, z_min: float = DETECT_Z) -> list[Move]:
    """Moves whose hits fall at minute index >= scan_from."""
    per_window = {name: crypto_z(series, m, name, scan_from) for name, m in CRYPTO_WINDOWS.items()}
    hits: list[tuple[int, str]] = []
    for name, (_, z) in per_window.items():
        hits.extend((i, name) for i in range(scan_from, len(z)) if z[i] == z[i] and abs(z[i]) >= z_min)
    hits.sort()
    closes = series.closes
    moves = []
    for cluster in _clusters(hits, CLUSTER_GAP_MIN):
        best_i, best_name, best_z = -1, "", 0.0
        zs: dict[str, float] = {}
        pcts: dict[str, float] = {}
        for i, name in cluster:
            r, z = per_window[name]
            if abs(z[i]) > abs(zs.get(name, 0.0)):
                zs[name] = round(z[i], 2)
                pcts[name] = round(math.expm1(r[i]) * 100, 2)
            if abs(z[i]) > abs(best_z):
                best_i, best_name, best_z = i, name, z[i]
        window = CRYPTO_WINDOWS[best_name]
        seg = closes[best_i - window:best_i + 1]
        extreme = min(seg) if best_z > 0 else max(seg)
        onset_i = best_i - window + seg.index(extreme)
        moves.append(Move(asset, series.ts(onset_i), series.ts(best_i), best_name, round(best_z, 2),
                          pcts[best_name], zs, pcts))
    return moves


# --- stocks ---------------------------------------------------------------------------------------------------


def despike(closes: list[float]) -> list[float]:
    c = list(closes)
    for i in range(1, len(c) - 1):
        up, down = math.log(c[i] / c[i - 1]), math.log(c[i] / c[i + 1])
        if abs(up) > SPIKE and abs(down) > SPIKE and (up > 0) == (down > 0) and \
                abs(math.log(c[i + 1] / c[i - 1])) < SPIKE / 2:
            c[i] = (c[i - 1] + c[i + 1]) / 2
    return c


def bar_z(times: list[int], closes: list[float], *, slot_of: Callable[[int], object],
          lookback_days: int) -> tuple[list[float], list[float]]:
    n = len(closes)
    r = [float("nan")] * n
    for i in range(1, n):
        r[i] = math.log(closes[i] / closes[i - 1])
    z = [float("nan")] * n
    history: dict[object, list[tuple[int, float]]] = defaultdict(list)
    for i in range(1, n):
        slot = slot_of(times[i])
        cutoff = times[i] - lookback_days * 86400
        history[slot] = [(t, v) for t, v in history[slot] if t >= cutoff]
        past = [v for _, v in history[slot]]
        if len(past) >= 15:
            sigma = 1.4826 * median(past)
            if sigma > 0:
                z[i] = r[i] / sigma
        if r[i] == r[i] and r[i] != 0:
            history[slot].append((times[i], abs(r[i])))
    return r, z


def _ny_hour(t: int) -> int:
    return datetime.fromtimestamp(t, NY).hour


def stock_moves(symbol: str, hourly: Sequence[Sequence[float]], daily: Sequence[Sequence[float]],
                since: int, z_min: float = DETECT_Z) -> list[Move]:
    """Moves from bars (t, close); only hits of bars starting at or after `since`."""
    series = {}
    for name, bars, slot_of, lookback, length in (("1h", hourly, _ny_hour, 40, 3600),
                                                  ("1d", daily, lambda t: 0, 120, 86400)):
        times = [int(b[0]) for b in bars]
        closes = despike([float(b[1]) for b in bars])
        series[name] = (times, closes, *bar_z(times, closes, slot_of=slot_of, lookback_days=lookback), length)
    hits: list[tuple[int, str, int]] = []
    for name, (times, _, _, z, _) in series.items():
        hits.extend((times[i], name, i) for i in range(len(z))
                    if times[i] >= since and z[i] == z[i] and abs(z[i]) >= z_min)
    hits.sort()
    groups: list[list[tuple[int, str, int]]] = []
    gap = CLUSTER_GAP_MIN * 60
    for hit in hits:
        if groups and hit[0] - groups[-1][-1][0] <= max(gap, 20 * 3600 if hit[1] == "1d"
                                                        or groups[-1][-1][1] == "1d" else 0):
            groups[-1].append(hit)
        else:
            groups.append([hit])
    moves = []
    for group in groups:
        zs: dict[str, float] = {}
        pcts: dict[str, float] = {}
        best = None
        for start, name, i in group:
            _, _, r, z, _ = series[name]
            if abs(z[i]) > abs(zs.get(name, 0.0)):
                zs[name] = round(z[i], 2)
                pcts[name] = round(math.expm1(r[i]) * 100, 2)
            rank = (name != "1d", abs(z[i]))
            if best is None or rank > best[0]:
                best = (rank, start, name, i)
        _, start, name, i = best
        times, length = series[name][0], series[name][4]
        onset = (times[i - 1] + (length if name != "1d" else 0)) if i > 0 else start
        onset = min(onset, start)
        if name == "1d":
            onset = start
        peak = start + length
        best_name, best_z = max(zs.items(), key=lambda kv: abs(kv[1]))
        moves.append(Move(symbol, onset, peak, best_name, best_z, pcts[best_name], zs, pcts))
    return moves


# --- events ---------------------------------------------------------------------------------------------------


def join(moves: list[Move], group: str, gap: int) -> list[Event]:
    events: list[Event] = []
    for move in sorted(moves, key=lambda m: m.onset):
        if events and move.onset - events[-1].onset <= gap and move.asset not in {m.asset for m in events[-1].moves}:
            events[-1].moves.append(move)
            events[-1].onset = min(events[-1].onset, move.onset)
        else:
            events.append(Event("", group, move.onset, [move]))
    for e in events:
        e.id = f"{group}-{datetime.fromtimestamp(e.onset, UTC):%Y%m%d-%H%M}"
    return events


def crypto_events(series: dict[str, MinuteSeries], scan_from_ts: int, z_event: float = EVENT_Z) -> list[Event]:
    moves: list[Move] = []
    for asset, s in series.items():
        moves += crypto_moves(asset, s, max(0, (scan_from_ts - s.start) // 60))
    return [e for e in join(moves, "crypto", 3600) if e.strength >= z_event]


def nvda_events(nvda: tuple[list, list], qqq: tuple[list, list] | None, since: int,
                z_event: float = EVENT_Z) -> list[Event]:
    events = join(stock_moves("NVDA", *nvda, since), "nvda", 3 * 3600)
    market = stock_moves("QQQ", *qqq, since - 6 * 3600) if qqq else []
    for e in events:
        near = [m for m in market if abs(m.onset - e.onset) <= 3 * 3600]
        if near:
            e.moves.append(max(near, key=lambda m: m.strength))
    return [e for e in events if e.strength >= z_event]


# --- significant moves by an absolute threshold (analysis/significant.py, docs/MOVES_STUDY.md) -------------------

MAX_LEG = 7 * 86400
INSTANT_S = 4 * 3600
SIG_WINDOWS = {"15m": 900, "1h": 3600, "4h": 4 * 3600, "24h": 86400, "3d": 3 * 86400, "7d": 7 * 86400}
SIG_JOIN = 4 * 3600
DEFAULT_THRESHOLDS = {"BTC": 5.0, "ETH": 5.0, "NVDA": 7.0}


def zigzag(closes: Sequence[float], threshold: float) -> list[int]:
    n = len(closes)
    if n < 2:
        return []
    hi = lo = 0
    swings: list[int] = []
    trend, ext = 0, 0
    for i in range(1, n):
        p = closes[i]
        if trend == 0:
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


def strongest_stretches(times, closes, a: int, b: int, up: bool, threshold: float) -> list[tuple[int, int]]:
    from collections import deque

    best = None
    window: deque = deque()
    for j in range(a, b + 1):
        while window and times[j] - times[window[0]] > MAX_LEG:
            window.popleft()
        while window and ((closes[window[-1]] >= closes[j]) if up else (closes[window[-1]] <= closes[j])):
            window.pop()
        window.append(j)
        i = window[0]
        change = closes[j] / closes[i] - 1
        if (up and change >= threshold or not up and change <= -threshold) and \
                (best is None or abs(change) > abs(best[2])):
            best = (i, j, change)
    if best is None:
        return []
    i, j, _ = best
    return strongest_stretches(times, closes, a, i, up, threshold) + [(i, j)] + \
        strongest_stretches(times, closes, j, b, up, threshold)


def burst(times, closes, i: int, j: int, up: bool) -> tuple[int, int, float]:
    best = (i, i, 0.0)
    start = i
    for k in range(i + 1, j + 1):
        while times[k] - times[start] > INSTANT_S:
            start += 1
        if start >= k:
            continue
        seg = closes[start:k]
        m = start + (seg.index(min(seg)) if up else seg.index(max(seg)))
        change = closes[k] / closes[m] - 1
        if (change > best[2]) if up else (change < best[2]):
            best = (m, k, change)
    return best


def _value_at(times, closes, t: float) -> float | None:
    from bisect import bisect_right

    k = bisect_right(times, t) - 1
    return closes[k] if 0 <= k < len(closes) else None


def describe_move(asset: str, times, closes, i: int, j: int, threshold: float, trend: bool,
                  minute: Callable[[int, bool], tuple[int, float] | None] | None = None) -> dict:
    """The same fields as analysis/significant.py Move (see there for the meaning)."""
    from bisect import bisect_right

    up = closes[j] > closes[i]
    onset, start_price = int(times[i]), float(closes[i])
    if minute is not None:
        found = minute(onset, up)
        if found:
            onset, start_price = found
    bi, bj, jump = burst(times, closes, i, j, up)
    instant = abs(jump) >= threshold
    if instant:
        q = bi
        while q < bj and abs(closes[q + 1] / closes[bi] - 1) < 0.25 * abs(jump):
            q += 1
        bi = q
    a = bi if instant else i
    anchor, base = (int(times[a]), float(closes[a])) if instant else (onset, start_price)
    if instant and minute is not None:
        found = minute(anchor, up)
        if found:
            anchor, base = found
    end_t = int(times[j])
    pct = (float(closes[j]) / start_price - 1) * 100
    k = a
    while k <= j and abs(closes[k] / base - 1) < threshold:
        k += 1
    reach = max(0, int(times[min(k, j)]) - anchor)
    windows = {}
    for name, w in SIG_WINDOWS.items():
        p = _value_at(times, closes, anchor + w)
        if p is not None and anchor + w <= times[-1]:
            windows[name] = round((p / base - 1) * 100, 2)
    stop = bisect_right(times, anchor + MAX_LEG)
    seg = closes[a:stop]
    extreme = (max(seg) if up else min(seg)) if seg else float(closes[j])
    ext_pct = (extreme / base - 1) * 100
    last = windows.get("7d", windows[max(windows, key=lambda w: SIG_WINDOWS[w])] if windows else ext_pct)
    kept = last / ext_pct if ext_pct else 0.0
    outcome = "full" if kept <= 0 else ("reverted" if kept < 0.5 else "held")
    return {"asset": asset, "onset": anchor, "end": end_t, "pct": round(pct, 2), "direction": "up" if up else "down",
            "reach": reach, "reaction": "instant" if instant else "drift", "windows": windows,
            "extreme_7d": round(ext_pct, 2), "giveback": round(max(0.0, 1 - kept), 2), "outcome": outcome,
            "trend": trend, "leg_start": onset, "jump": round(jump * 100, 2)}


def significant_moves(asset: str, times, closes, threshold_pct: float,
                      minute: Callable[[int, bool], tuple[int, float] | None] | None = None) -> list[dict]:
    t = threshold_pct / 100
    swings = zigzag(closes, t)
    out = []
    for a, b in zip(swings, swings[1:]):
        up = closes[b] > closes[a]
        if times[b] - times[a] <= MAX_LEG:
            out.append(describe_move(asset, times, closes, a, b, t, False, minute))
        else:
            out += [describe_move(asset, times, closes, i, j, t, True, minute)
                    for i, j in strongest_stretches(times, closes, a, b, up, t)]
    return [m for m in out if abs(m["pct"]) >= threshold_pct]


def significant_events(found: dict[str, list[dict]]) -> list[dict]:
    """BTC and ETH moves of one direction within 4 hours are one crypto event; NVDA moves are events of their own."""
    out = []
    crypto = sorted(found.get("BTC", []) + found.get("ETH", []), key=lambda m: m["onset"])
    groups: list[list[dict]] = []
    for m in crypto:
        g = groups[-1] if groups else None
        if g and m["onset"] - g[0]["onset"] <= SIG_JOIN and m["direction"] == g[0]["direction"] \
                and m["asset"] not in {x["asset"] for x in g}:
            g.append(m)
        else:
            groups.append([m])
    for group, ms in [("crypto", g) for g in groups] + [("nvda", [m]) for m in found.get("NVDA", [])]:
        lead = max(ms, key=lambda m: abs(m["pct"]))
        out.append({"id": f"{group}-{datetime.fromtimestamp(lead['onset'], UTC):%Y%m%d-%H%M}", "group": group,
                    "onset": min(m["onset"] for m in ms), "end": lead["end"], "lead": lead["asset"],
                    "pct": lead["pct"], "direction": lead["direction"], "reaction": lead["reaction"],
                    "reach": lead["reach"], "outcome": lead["outcome"], "trend": lead["trend"],
                    "assets": [m["asset"] for m in ms], "moves": {m["asset"]: m for m in ms}})
    return sorted(out, key=lambda e: e["onset"])
