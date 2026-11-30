"""Measuring the market's reaction to an event against the normal background noise.

For an event at time T, an asset and a window W (5m, 1h, 1d):

    move  = price(T + W) / price(T) - 1          (or the difference, for yields)
    sigma = typical size of moves of the same length W that started at about the same time of day
            (±60 min for intraday windows, ±2 h for a day) on the previous N days, estimated
            robustly as 1.4826 × median(|move|) so that earlier news shocks do not inflate it
    z     = move / sigma

|z| >= threshold (2 by default) means the move is unlikely to be ordinary noise for that hour.
price(t) is the close of the last bar that finished by t; if that bar is too old the market was
closed, and intraday windows are not measured (the 1d window and 24/7 assets still are).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .prices import Bar, bar_ends, price_at

WINDOW_RE = re.compile(r"^(\d+)([mhd])$")
MIN_BASELINE_SAMPLES = 20


def parse_window(value: str) -> timedelta:
    match = WINDOW_RE.match(value.strip())
    if not match:
        raise ValueError(f"bad window {value!r}, expected e.g. 5m, 1h, 1d")
    n, unit = int(match.group(1)), match.group(2)
    return {"m": timedelta(minutes=n), "h": timedelta(hours=n), "d": timedelta(days=n)}[unit]


@dataclass(frozen=True)
class WindowPlan:
    """Which bars a window needs and how far back the baseline looks."""

    interval: str
    step: timedelta
    lookback_days: int
    tod_spread: timedelta
    max_staleness: timedelta


def plan_for(window: timedelta) -> WindowPlan:
    if window <= timedelta(minutes=15):
        return WindowPlan("1m", timedelta(minutes=1), 5, timedelta(minutes=60), timedelta(minutes=3))
    if window <= timedelta(hours=4):
        return WindowPlan("5m", timedelta(minutes=5), 20, timedelta(minutes=60), timedelta(minutes=15))
    return WindowPlan("1h", timedelta(hours=1), 60, timedelta(hours=2), timedelta(days=4))


@dataclass
class Reaction:
    status: str  # ok | closed | no_data | no_baseline
    move: float | None = None  # percent for pct assets, absolute units for diff assets
    sigma: float | None = None
    z: float | None = None
    samples: int = 0

    def impact(self, threshold: float) -> bool | None:
        if self.status != "ok" or self.z is None:
            return None
        return abs(self.z) >= threshold


def _change(p0: float, p1: float, measure: str) -> float:
    if measure == "diff":
        return p1 - p0
    return (p1 / p0 - 1.0) * 100.0


def measure_reaction(bars: list[Bar], event_time: datetime, window: timedelta, *, measure: str = "pct",
                     around_the_clock: bool = False) -> Reaction:
    if not bars:
        return Reaction("no_data")
    plan = plan_for(window)
    ends = bar_ends(bars, plan.step)
    # A day-long window tolerates a closed market at the start (weekend news is priced on Monday).
    staleness = plan.max_staleness
    start = price_at(bars, ends, event_time, plan.step, staleness)
    if start is None:
        return Reaction("closed" if ends[0] <= event_time else "no_data")
    finish = price_at(bars, ends, event_time + window, plan.step, staleness)
    if finish is None or finish[1] <= start[1]:
        return Reaction("closed" if not around_the_clock else "no_data")
    move = _change(start[0], finish[0], measure)

    samples: list[float] = []
    for day in range(1, plan.lookback_days + 1):
        centre = event_time - timedelta(days=day)
        offset = -plan.tod_spread
        while offset <= plan.tod_spread:
            t0 = centre + offset
            offset += plan.step
            a = price_at(bars, ends, t0, plan.step, staleness)
            b = price_at(bars, ends, t0 + window, plan.step, staleness)
            if a is None or b is None or b[1] <= a[1]:
                continue
            samples.append(_change(a[0], b[0], measure))
    if len(samples) < MIN_BASELINE_SAMPLES:
        return Reaction("no_baseline", move=move, samples=len(samples))
    sigma = robust_sigma(samples)
    if sigma <= 0:
        return Reaction("no_baseline", move=move, samples=len(samples))
    return Reaction("ok", move=move, sigma=sigma, z=move / sigma, samples=len(samples))


def robust_sigma(samples: list[float]) -> float:
    """Standard deviation of zero-mean noise from the median absolute move (ignores outliers)."""
    ordered = sorted(abs(s) for s in samples)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    return 1.4826 * median


def fetch_range(event_time: datetime, window: timedelta) -> tuple[datetime, datetime, str]:
    """(start, end, interval) of the bars needed to measure one window, baseline included."""
    plan = plan_for(window)
    start = event_time - timedelta(days=plan.lookback_days + 1) - plan.tod_spread - plan.step
    end = event_time + window + plan.step
    return start, end, plan.interval
