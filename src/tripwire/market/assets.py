"""Catalog of market assets and which of them to watch for each event type."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

KINDS = ("index", "stock", "etf", "fx", "commodity", "bond", "crypto")


@dataclass(frozen=True)
class Asset:
    id: str
    label: str
    provider: str
    symbol: str
    kind: str = "index"
    measure: str = "pct"  # pct | diff
    delay_minutes: int = 2
    around_the_clock: bool = False

    def format_move(self, value: float) -> str:
        if self.measure == "diff":
            return f"{value * 100:+.0f} б.п."  # yields quoted in percent -> basis points
        return f"{value:+.2f}%"

    def format_abs_move(self, value: float) -> str:
        if self.measure == "diff":
            return f"±{abs(value) * 100:.0f} б.п."
        return f"±{abs(value):.2f}%"


@dataclass
class AssetCatalog:
    assets: dict[str, Asset]
    watch: dict[str, list[str]] = field(default_factory=dict)
    max_assets: int = 3

    @classmethod
    def load(cls, path: Path | None = None) -> "AssetCatalog":
        if path is None:
            text = resources.files("tripwire.data").joinpath("assets.toml").read_text(encoding="utf-8")
            data = tomllib.loads(text)
        else:
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AssetCatalog":
        assets: dict[str, Asset] = {}
        for asset_id, spec in data.get("assets", {}).items():
            kind = spec.get("kind", "index")
            if kind not in KINDS:
                raise ValueError(f"asset {asset_id}: unknown kind {kind!r}")
            assets[asset_id] = Asset(
                id=asset_id,
                label=spec.get("label", asset_id),
                provider=spec.get("provider", "yahoo"),
                symbol=spec["symbol"],
                kind=kind,
                measure=spec.get("measure", "pct"),
                delay_minutes=int(spec.get("delay", 2)),
                around_the_clock=spec.get("hours", "session") == "24h",
            )
        watch_raw = dict(data.get("watch", {}))
        max_assets = int(watch_raw.pop("max_assets", 3))
        watch = {k: list(v) for k, v in watch_raw.items()}
        for event_type, ids in watch.items():
            unknown = [i for i in ids if i not in assets]
            if unknown:
                raise ValueError(f"watch.{event_type}: unknown assets {unknown}")
        return cls(assets=assets, watch=watch, max_assets=max_assets)

    def for_event(self, event_type: str, extra: list[Asset] | None = None) -> list[Asset]:
        """Assets to watch after an event: the event's own instruments first, then the topic's proxies."""
        chosen: list[Asset] = list(extra or [])
        ids = self.watch.get(event_type) or self.watch.get("default", [])
        for asset_id in ids:
            if len(chosen) >= self.max_assets + len(extra or []):
                break
            asset = self.assets[asset_id]
            if all(a.id != asset.id for a in chosen):
                chosen.append(asset)
        return chosen

    def get(self, asset_id: str) -> Asset | None:
        return self.assets.get(asset_id)
