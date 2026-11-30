"""Simulated news source for testing filters and message format without touching real sources."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any

import httpx

from ..models import RawItem
from .base import FetchResult, SourceInfo, SourceState


@dataclass(frozen=True)
class Scenario:
    item: RawItem
    expect: str  # expected minimum outcome: ignore | info | important | urgent | duplicate
    market: dict[str, float] = field(default_factory=dict)  # simulated price shock, % per asset id


def load_scenarios(path: Path | None = None) -> list[Scenario]:
    if path is None:
        text = resources.files("tripwire.data").joinpath("scenarios.json").read_text(encoding="utf-8")
    else:
        text = path.read_text(encoding="utf-8")
    raw: list[dict[str, Any]] = json.loads(text)
    scenarios = []
    for i, row in enumerate(raw):
        scenarios.append(
            Scenario(
                item=RawItem(
                    source_id=row.get("source_id", "sim"),
                    source_name=row.get("source_name", "Simulator"),
                    title=row["title"],
                    url=row.get("url", f"https://example.com/sim/{i}"),
                    summary=row.get("summary", ""),
                    published_at=None,
                    external_id=row.get("id", f"sim-{i}"),
                    official=bool(row.get("official", False)),
                    weight=float(row.get("weight", 1.0)),
                    tickers=tuple(row.get("tickers", [])),
                    event_hint=row.get("event_hint", ""),
                ),
                expect=row.get("expect", "info"),
                market={k: float(v) for k, v in row.get("market", {}).items()},
            )
        )
    return scenarios


class SimulatorSource:
    """Emits `per_tick` scenarios on every poll, stamped with the current time, then stops."""

    def __init__(self, scenarios: list[Scenario], per_tick: int = 2, interval: float = 15):
        self.info = SourceInfo(id="simulator", name="Simulator", kind="simulator", interval=interval)
        self._scenarios = scenarios
        self._per_tick = per_tick
        self._pos = 0

    @property
    def exhausted(self) -> bool:
        return self._pos >= len(self._scenarios)

    async def fetch(self, client: httpx.AsyncClient | None, state: SourceState) -> FetchResult:
        batch = self._scenarios[self._pos : self._pos + self._per_tick]
        self._pos += len(batch)
        now = datetime.now(timezone.utc)
        items = [
            RawItem(**{**s.item.__dict__, "published_at": now}) for s in batch
        ]
        return FetchResult(items=items, state=state)
