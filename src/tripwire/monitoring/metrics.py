"""In-process counters exposed at /metrics (Prometheus text format)."""

from __future__ import annotations

import time
from collections import defaultdict


class Metrics:
    def __init__(self) -> None:
        self.started_at = time.time()
        self._counters: dict[str, float] = defaultdict(float)
        self._gauges: dict[str, float] = {}
        self._timestamps: dict[str, float] = {}

    def inc(self, name: str, value: float = 1.0) -> None:
        self._counters[name] += value

    def set(self, name: str, value: float) -> None:
        self._gauges[name] = value

    def touch(self, name: str) -> None:
        self._timestamps[name] = time.time()

    def age(self, name: str) -> float | None:
        ts = self._timestamps.get(name)
        return None if ts is None else time.time() - ts

    def get(self, name: str) -> float:
        return self._counters.get(name, 0.0)

    def snapshot(self) -> dict[str, float]:
        return {**self._counters, **self._gauges}

    def render(self) -> str:
        lines = [f"tripwire_uptime_seconds {time.time() - self.started_at:.0f}"]
        for name, value in sorted(self._counters.items()):
            lines.append(f"tripwire_{name}_total {value:g}")
        for name, value in sorted(self._gauges.items()):
            lines.append(f"tripwire_{name} {value:g}")
        for name, ts in sorted(self._timestamps.items()):
            lines.append(f"tripwire_{name}_timestamp_seconds {ts:.0f}")
        return "\n".join(lines) + "\n"
