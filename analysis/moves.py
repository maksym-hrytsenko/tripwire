"""Sharp price moves, both up and down, measured against the asset's normal volatility.

    python -m analysis.moves                 # all assets, writes results/moves.json and the threshold table
    python -m analysis.moves --z 5           # the event list uses |z| >= 5 (the table always shows several)

For every window the move is r = ln(P(t) / P(t - window)) and z = r / sigma, where sigma is the robust
volatility of moves of the same length in the trailing period before that day:
sigma = 1.4826 * median(|r|) (the median keeps earlier shocks from inflating the "normal" level).

- BTC, ETH: 1-minute closes; windows 15 min, 1 hour, 1 day; trailing 30 days (90 days for 1 day).
- NVDA, QQQ: 1-hour bars with pre- and after-market trading (the move of one bar, so a bar after the
  overnight break holds the overnight gap), sigma per hour of the US trading day over the previous 40 days;
  daily close-to-close moves against the previous 120 days (15-minute bars exist only for 60 days: not used).

Exceedances closer than CLUSTER_GAP form one event; its strength is the largest |z| of any window. The
onset is the last opposite extreme before the peak, so "when did the move start" is precise to a minute for
crypto and to a bar for NVDA. BTC and ETH events within one hour are joined into one crypto event.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np

from .archives import EPOCH
from .common import DATA, RESULTS, STUDY_END, STUDY_START, UTC, ensure_dirs, write_json

THRESHOLDS = (3, 4, 5, 6, 8, 10)
DEFAULT_Z = 5.0
CLUSTER_GAP = timedelta(minutes=90)
GROUP_ASSETS = {"crypto": ("BTC", "ETH"), "nvda": ("NVDA",)}
NY = ZoneInfo("America/New_York")


@dataclass
class Move:
    asset: str
    onset: int  # unix seconds, when the move started
    peak: int  # end of the window with the largest |z|
    window: str  # the window with the largest |z|
    z: float  # signed
    pct: float  # signed move over that window, %
    z_by_window: dict[str, float] = field(default_factory=dict)
    pct_by_window: dict[str, float] = field(default_factory=dict)

    @property
    def strength(self) -> float:
        return abs(self.z)


# --- crypto: minute series ----------------------------------------------------------------------------

CRYPTO_WINDOWS = {"15m": 15, "1h": 60, "1d": 1440}
CRYPTO_LOOKBACK_DAYS = {"15m": 30, "1h": 30, "1d": 90}
CRYPTO_STEP = {"15m": 15, "1h": 30, "1d": 240}  # sampling step (minutes) for the sigma estimate


def load_minutes(symbol: str) -> np.ndarray:
    return np.fromfile(DATA / f"{symbol}USDT-1m.f32", dtype=np.float32).astype(np.float64)


def crypto_z(closes: np.ndarray, minutes: int) -> tuple[np.ndarray, np.ndarray]:
    """(r, z) for every minute; z is NaN until the trailing period is filled."""
    logp = np.log(closes)
    r = np.full(len(closes), np.nan)
    r[minutes:] = logp[minutes:] - logp[:-minutes]
    name = next(k for k, v in CRYPTO_WINDOWS.items() if v == minutes)
    lookback = CRYPTO_LOOKBACK_DAYS[name] * 1440
    step = CRYPTO_STEP[name]
    days = len(closes) // 1440
    sigma = np.full(days + 1, np.nan)
    for d in range(days + 1):
        end = d * 1440
        start = end - lookback
        if start < minutes:
            continue
        sample = np.abs(r[start:end:step])
        sample = sample[np.isfinite(sample) & (sample > 0)]
        if len(sample) > 50:
            sigma[d] = 1.4826 * np.median(sample)
    day_index = np.arange(len(closes)) // 1440
    return r, r / sigma[day_index]


def crypto_moves(symbol: str, z_min: float) -> list[Move]:
    closes = load_minutes(symbol)
    per_window = {name: crypto_z(closes, m) for name, m in CRYPTO_WINDOWS.items()}
    hits: list[tuple[int, str]] = []
    for name, (_, z) in per_window.items():
        idx = np.nonzero(np.abs(np.nan_to_num(z)) >= z_min)[0]
        hits.extend((int(i), name) for i in idx)
    hits.sort()
    moves: list[Move] = []
    for cluster in _clusters(hits, CLUSTER_GAP.total_seconds() / 60):
        best_i, best_name, best_z = None, None, 0.0
        zs: dict[str, float] = {}
        pcts: dict[str, float] = {}
        for i, name in cluster:
            r, z = per_window[name]
            if abs(z[i]) > abs(zs.get(name, 0.0)):
                zs[name] = round(float(z[i]), 2)
                pcts[name] = round(float(np.expm1(r[i]) * 100), 2)
            if abs(z[i]) > abs(best_z):
                best_i, best_name, best_z = i, name, float(z[i])
        window = CRYPTO_WINDOWS[best_name]
        seg = closes[best_i - window:best_i + 1]
        # the move starts at the last opposite extreme before the peak
        onset_i = best_i - window + int(np.argmin(seg) if best_z > 0 else np.argmax(seg))
        moves.append(Move(symbol, _minute_ts(onset_i), _minute_ts(best_i), best_name, round(best_z, 2),
                          pcts[best_name], zs, pcts))
    return moves


def _minute_ts(i: int) -> int:
    return int((EPOCH + timedelta(minutes=i)).timestamp())


def _clusters(hits: list[tuple[int, str]], gap: float) -> list[list[tuple[int, str]]]:
    clusters: list[list[tuple[int, str]]] = []
    for hit in hits:
        if clusters and hit[0] - clusters[-1][-1][0] <= gap:
            clusters[-1].append(hit)
        else:
            clusters.append([hit])
    return clusters


# --- stocks: Yahoo bars -------------------------------------------------------------------------------


SPIKE = 0.03  # a bar 3% away from both neighbours in the same direction is a bad print, not a move


def despike(closes: np.ndarray) -> tuple[np.ndarray, int]:
    """Replaces isolated bad prints (thin after-hours trading in Yahoo bars) by the neighbours' mean."""
    c = closes.copy()
    fixed = 0
    for i in range(1, len(c) - 1):
        up, down = np.log(c[i] / c[i - 1]), np.log(c[i] / c[i + 1])
        if abs(up) > SPIKE and abs(down) > SPIKE and np.sign(up) == np.sign(down) and \
                abs(np.log(c[i + 1] / c[i - 1])) < SPIKE / 2:
            c[i] = (c[i - 1] + c[i + 1]) / 2
            fixed += 1
    return c, fixed


def load_bars(symbol: str, interval: str) -> tuple[np.ndarray, np.ndarray]:
    data = json.loads((DATA / f"yahoo-{symbol}-{interval}.json").read_text())
    bars = np.array(data["bars"], dtype=np.float64)
    if interval != "1d":  # the last bar of the file can be the current, unfinished one
        bars = bars[bars[:, 0] < STUDY_END.timestamp()]
    closes, _ = despike(bars[:, 1])
    return bars[:, 0].astype(np.int64), closes


def bar_z(times: np.ndarray, closes: np.ndarray, *, slot_of, lookback_days: int) -> tuple[np.ndarray, np.ndarray]:
    """Move of one bar against the robust sigma of the same slot (hour of the day) in the trailing days."""
    r = np.full(len(closes), np.nan)
    r[1:] = np.log(closes[1:] / closes[:-1])
    z = np.full(len(closes), np.nan)
    slots = np.array([slot_of(t) for t in times])
    history: dict[object, list[tuple[int, float]]] = defaultdict(list)
    for i in range(1, len(closes)):
        slot = slots[i]
        past = [v for t, v in history[slot] if t >= times[i] - lookback_days * 86400]
        history[slot] = [(t, v) for t, v in history[slot] if t >= times[i] - lookback_days * 86400]
        if len(past) >= 15:
            sigma = 1.4826 * float(np.median(past))
            if sigma > 0:
                z[i] = r[i] / sigma
        if np.isfinite(r[i]) and r[i] != 0:
            history[slot].append((int(times[i]), abs(float(r[i]))))
    return r, z


def _ny_hour(t: int) -> int:
    return datetime.fromtimestamp(int(t), NY).hour


def stock_moves(symbol: str, z_min: float) -> list[Move]:
    series = {}
    t1h, c1h = load_bars(symbol, "1h")
    series["1h"] = (t1h, c1h, *bar_z(t1h, c1h, slot_of=_ny_hour, lookback_days=40), 3600)
    t1d, c1d = load_bars(symbol, "1d")
    series["1d"] = (t1d, c1d, *bar_z(t1d, c1d, slot_of=lambda t: 0, lookback_days=120), 86400)
    # Yahoo keeps 15-minute bars only for 60 days: using them would make the last two months
    # incomparable with the rest of the period, so NVDA events come from 1-hour and daily bars.
    hits: list[tuple[int, str, int]] = []  # (bar start, window, index)
    for name, (times, _, _, z, _) in series.items():
        for i in np.nonzero(np.abs(np.nan_to_num(z)) >= z_min)[0]:
            hits.append((int(times[i]), name, int(i)))
    hits.sort()
    moves: list[Move] = []
    groups: list[list[tuple[int, str, int]]] = []
    for hit in hits:
        # a daily bar spans the whole day: join it with intraday hits of the same date
        if groups and hit[0] - groups[-1][-1][0] <= max(CLUSTER_GAP.total_seconds(), 20 * 3600 if hit[1] == "1d"
                                                         or groups[-1][-1][1] == "1d" else 0):
            groups[-1].append(hit)
        else:
            groups.append([hit])
    for group in groups:
        zs: dict[str, float] = {}
        pcts: dict[str, float] = {}
        best = None
        for start, name, i in group:
            times, _, r, z, _ = series[name]
            if abs(z[i]) > abs(zs.get(name, 0.0)):
                zs[name] = round(float(z[i]), 2)
                pcts[name] = round(float(np.expm1(r[i]) * 100), 2)
            # prefer intraday bars for the onset: they say when the move happened
            rank = (name != "1d", abs(float(z[i])))
            if best is None or rank > best[0]:
                best = (rank, start, name, i)
        _, start, name, i = best
        times = series[name][0]
        onset = int(times[i - 1]) + (series[name][4] if name != "1d" else 0) if i > 0 else start
        onset = min(onset, start)  # the bar's move began after the previous bar closed
        if name == "1d":
            onset = start
        peak = start + series[name][4]
        best_z = max(((n, v) for n, v in zs.items()), key=lambda kv: abs(kv[1]))
        moves.append(Move(symbol, onset, peak, best_z[0], best_z[1], pcts[best_z[0]], zs, pcts))
    return moves


# --- joining and tables -------------------------------------------------------------------------------


@dataclass
class Event:
    """One market event: moves of one or several assets around the same moment."""

    id: str
    group: str  # crypto | nvda
    onset: int
    moves: list[Move]

    @property
    def own(self) -> list[Move]:
        """Moves of the group's assets (QQQ next to NVDA is only the market reference)."""
        return [m for m in self.moves if m.asset in GROUP_ASSETS[self.group]]

    @property
    def strength(self) -> float:
        return max(m.strength for m in self.own)

    @property
    def lead(self) -> Move:
        return max(self.own, key=lambda m: m.strength)

    def to_json(self) -> dict:
        lead = self.lead
        return {"id": self.id, "group": self.group, "onset": self.onset,
                "onset_utc": datetime.fromtimestamp(self.onset, UTC).strftime("%Y-%m-%d %H:%M"),
                "strength": round(self.strength, 2), "direction": "up" if lead.z > 0 else "down",
                "window": lead.window, "pct": lead.pct, "moves": [asdict(m) for m in self.moves]}


def join(moves: list[Move], group: str, gap: timedelta) -> list[Event]:
    events: list[Event] = []
    for move in sorted(moves, key=lambda m: m.onset):
        if events and move.onset - events[-1].onset <= gap.total_seconds() and \
                move.asset not in {m.asset for m in events[-1].moves}:
            events[-1].moves.append(move)
            events[-1].onset = min(events[-1].onset, move.onset)
        else:
            events.append(Event("", group, move.onset, [move]))
    for e in events:
        e.id = f"{group}-{datetime.fromtimestamp(e.onset, UTC):%Y%m%d-%H%M}"
    return events


def detect(z_min: float) -> dict[str, list[Event]]:
    crypto = crypto_moves("BTC", z_min) + crypto_moves("ETH", z_min)
    nvda = stock_moves("NVDA", z_min)
    qqq = stock_moves("QQQ", z_min)
    nvda_events = join(nvda, "nvda", timedelta(hours=3))
    # QQQ is only the market reference: does the NVDA move come with a market-wide move?
    for e in nvda_events:
        near = [m for m in qqq if abs(m.onset - e.onset) <= 3 * 3600]
        if near:
            e.moves.append(max(near, key=lambda m: m.strength))
    return {"crypto": join(crypto, "crypto", timedelta(hours=1)), "nvda": nvda_events}


def threshold_table(base: dict[str, list[Event]]) -> list[dict]:
    """How many events each |z| threshold gives, per asset group and window, in the study period."""
    rows = []
    start, end = STUDY_START.timestamp(), STUDY_END.timestamp()
    for group, events in base.items():
        assets = GROUP_ASSETS[group]
        for threshold in THRESHOLDS:
            row = {"group": group, "z": threshold}
            chosen = [e for e in events if start <= e.onset < end and
                      any(m.asset in assets and m.strength >= threshold for m in e.moves)]
            row["events"] = len(chosen)
            row["per_month"] = round(len(chosen) / 24, 1)
            for w in ("15m", "1h", "1d"):
                row[w] = sum(1 for e in chosen if any(m.asset in assets and abs(m.z_by_window.get(w, 0)) >= threshold
                                                      for m in e.moves))
            rows.append(row)
    return rows


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--z", type=float, default=min(THRESHOLDS), help="lowest |z| kept in moves.json")
    args = ap.parse_args(argv)
    ensure_dirs()
    base = detect(args.z)
    table = threshold_table(base)
    out = {"z_min": args.z, "events": [e.to_json() for events in base.values() for e in events]}
    write_json(RESULTS / "moves.json", out)
    write_json(RESULTS / "thresholds.json", table)
    print(f"{'group':7} {'|z|>=':>5} {'events':>7} {'/month':>7} {'15m':>5} {'1h':>5} {'1d':>5}")
    for row in table:
        print(f"{row['group']:7} {row['z']:>5} {row['events']:>7} {row['per_month']:>7} "
              f"{row['15m']:>5} {row['1h']:>5} {row['1d']:>5}")


if __name__ == "__main__":
    main()
