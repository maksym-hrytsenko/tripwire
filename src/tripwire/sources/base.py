"""Source abstraction and the registry that builds sources from config/sources.toml.

Adding a new kind of source = one class with `fetch()` + one entry in SOURCE_KINDS.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

import httpx

from ..config import Settings
from ..models import RawItem


@dataclass
class SourceState:
    """Per-source cursor data persisted between polls (conditional GET headers, last ids)."""

    etag: str | None = None
    last_modified: str | None = None
    cursor: str | None = None


@dataclass
class FetchResult:
    items: list[RawItem] = field(default_factory=list)
    state: SourceState = field(default_factory=SourceState)
    not_modified: bool = False


@dataclass(frozen=True)
class SourceInfo:
    id: str
    name: str
    kind: str
    interval: float
    official: bool = False
    weight: float = 1.0
    enabled: bool = True
    group: str = "news"


class Source(Protocol):
    info: SourceInfo

    async def fetch(self, client: httpx.AsyncClient, state: SourceState) -> FetchResult: ...


class SourceConfigError(ValueError):
    pass


Factory = Callable[[SourceInfo, dict[str, Any], Settings], Source | None]
SOURCE_KINDS: dict[str, Factory] = {}


def register(kind: str) -> Callable[[Factory], Factory]:
    def deco(factory: Factory) -> Factory:
        SOURCE_KINDS[kind] = factory
        return factory

    return deco


def load_source_configs(path: Path) -> list[tuple[SourceInfo, dict[str, Any]]]:
    if not path.is_file():
        raise SourceConfigError(f"sources file not found: {path}")
    with path.open("rb") as fh:
        raw = tomllib.load(fh)
    configs: list[tuple[SourceInfo, dict[str, Any]]] = []
    seen: set[str] = set()
    for entry in raw.get("source", []):
        try:
            info = SourceInfo(
                id=entry["id"],
                name=entry.get("name", entry["id"]),
                kind=entry["kind"],
                interval=float(entry.get("interval", 60)),
                official=bool(entry.get("official", False)),
                weight=float(entry.get("weight", 1.0)),
                enabled=bool(entry.get("enabled", True)),
                group=entry.get("group", "news"),
            )
        except KeyError as exc:
            raise SourceConfigError(f"source entry missing {exc}: {entry}") from exc
        if info.id in seen:
            raise SourceConfigError(f"duplicate source id: {info.id}")
        if info.interval < 10:
            raise SourceConfigError(f"{info.id}: interval below 10s is impolite to the source")
        seen.add(info.id)
        configs.append((info, entry))
    return configs


def build_sources(path: Path, settings: Settings) -> tuple[list[Source], list[str]]:
    """Returns (sources, warnings). Sources needing a missing API key are skipped with a warning."""
    # Import implementations so they register themselves.
    from . import finnhub, rss, telegram_web  # noqa: F401

    sources: list[Source] = []
    warnings: list[str] = []
    for info, entry in load_source_configs(path):
        if not info.enabled:
            continue
        factory = SOURCE_KINDS.get(info.kind)
        if factory is None:
            raise SourceConfigError(f"{info.id}: unknown kind {info.kind!r}")
        source = factory(info, entry, settings)
        if source is None:
            warnings.append(f"{info.id}: skipped (missing credentials or settings)")
            continue
        sources.append(source)
    return sources, warnings
