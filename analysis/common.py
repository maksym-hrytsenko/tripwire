"""Shared paths, cache helpers and HTTP settings for the analysis scripts.

Everything downloaded or computed is cached under data/research (not committed), so a rerun reads the
cache instead of the network. Delete a file to fetch or compute it again.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

import httpx

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("RESEARCH_DIR", ROOT / "data" / "research"))
RESULTS = DATA / "results"
USER_AGENT = "tripwire-research/2.0 (personal news filter study)"
UTC = timezone.utc

# The study period for news attribution: the last 24 full months before the study date. The quarterly review
# (python -m analysis.refresh, make study-refresh) moves the end with STUDY_END=YYYY-MM-DD.
STUDY_END = datetime.fromisoformat(os.environ.get("STUDY_END", "2026-12-01")).replace(tzinfo=UTC)
STUDY_START = STUDY_END.replace(year=STUDY_END.year - 2)
# The public FinancialJuice archive (t.me/s) starts here; before it the headline stream is much thinner.
FJ_START = datetime(2025, 3, 6, tzinfo=UTC)


def ensure_dirs() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    RESULTS.mkdir(parents=True, exist_ok=True)


def client(timeout: float = 30.0) -> httpx.Client:
    return httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT}, follow_redirects=True)


def get(http: httpx.Client, url: str, *, params: dict | None = None, tries: int = 5,
        pause: float = 2.0) -> httpx.Response:
    """GET with polite retries on 429/5xx and network errors."""
    for attempt in range(tries):
        try:
            response = http.get(url, params=params)
        except httpx.HTTPError:
            if attempt == tries - 1:
                raise
            time.sleep(pause * (attempt + 1))
            continue
        if response.status_code in (429, 500, 502, 503, 504, 522):
            time.sleep(pause * (2 ** attempt))
            continue
        return response
    return response


def read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def append_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> int:
    n = 0
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            n += 1
    return n


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


def read_json(path: Path, default: Any = None) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def ts(when: datetime) -> int:
    return int(when.timestamp())


def from_ts(value: float) -> datetime:
    return datetime.fromtimestamp(value, UTC)
