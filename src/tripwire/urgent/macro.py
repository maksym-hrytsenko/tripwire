"""Macro data surprises: a scheduled print far from its forecast moves markets, an ordinary one does not.

FinancialJuice posts every release as "US CPI YOY ACTUAL 3.4% (FORECAST 3.0%, PREVIOUS 2.9%)". For the
indicators the market watches, the surprise is measured against the usual miss of that indicator:

    z = |actual - forecast| / scale        (scale per indicator from analysis/macro.py)

and only z >= z_min makes the print urgent (type macro_surprise in data/urgent.toml). The indicators, scales and
z_min come from the study (data/macro_surprise.json, docs/URGENT_STUDY.md).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

_NUMBER = r"[-+−]?\d[\d,]*(?:\.\d+)?\s*[%KMBT]?"
PRINT = re.compile(
    rf"^(?:breaking:\s*)?(?P<name>[A-Z0-9][^\n]*?)\s+ACTUAL\s+(?P<actual>{_NUMBER})\s*"
    rf"\(\s*FORECAST\s+(?P<forecast>{_NUMBER}|-)\s*(?:,\s*PREVIOUS\s+(?P<previous>{_NUMBER}|-))?", re.I)
_MULT = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}


@dataclass(frozen=True)
class MacroPrint:
    key: str  # "US CPI YOY"
    actual: float
    forecast: float | None
    previous: float | None
    raw_actual: str
    raw_forecast: str


def number(raw: str) -> float | None:
    raw = raw.strip().replace("−", "-").replace(",", "")
    if raw in ("", "-"):
        return None
    mult = 1.0
    if raw[-1:].upper() in _MULT:
        mult, raw = _MULT[raw[-1].upper()], raw[:-1]
    raw = raw.rstrip("%").strip()
    try:
        return float(raw) * mult
    except ValueError:
        return None


def step_of(raw_actual: str, raw_forecast: str = "") -> float:
    """The reporting resolution of a print: 0.1 for "3.1%", 1 000 for "189K", 1 000 for "1.697M"."""
    raw = raw_actual.strip().replace(",", "")
    mult = _MULT.get(raw[-1:].upper(), 1.0)
    digits = raw.rstrip("%KMBTkmbt").strip()
    decimals = len(digits.split(".")[1]) if "." in digits else 0
    return round(mult * 10 ** -decimals, 12)


def parse_print(line: str) -> MacroPrint | None:
    m = PRINT.match(line.strip())
    if not m:
        return None
    actual = number(m["actual"])
    if actual is None:
        return None
    key = re.sub(r"\s+", " ", m["name"]).strip().upper()
    return MacroPrint(key, actual, number(m["forecast"]), number(m["previous"] or ""), m["actual"].strip(),
                      m["forecast"].strip())


@dataclass(frozen=True)
class Surprise:
    key: str
    actual: str
    forecast: str
    z: float

    @property
    def above(self) -> bool:
        return (number(self.actual) or 0) > (number(self.forecast) or 0)

    def describe(self) -> str:
        side = "вище" if self.above else "нижче"
        return f"{self.key}: {self.actual} проти прогнозу {self.forecast} ({side}, у {self.z:.1f} раза більше звичайного промаху)"


class MacroSurprise:
    def __init__(self, data: dict):
        self.z_min = float(data.get("z_min", 2.5))
        self.indicators: dict[str, dict] = data.get("indicators", {})

    @classmethod
    def load(cls, path: Path | None = None) -> "MacroSurprise":
        try:
            text = path.read_text(encoding="utf-8") if path else \
                resources.files("tripwire.data").joinpath("macro_surprise.json").read_text(encoding="utf-8")
        except FileNotFoundError:
            return cls({})
        return cls(json.loads(text))

    def __len__(self) -> int:
        return len(self.indicators)

    def check(self, title: str) -> Surprise | None:
        p = parse_print(title)
        if p is None or p.forecast is None or p.key not in self.indicators:
            return None
        z = abs(p.actual - p.forecast) / float(self.indicators[p.key]["scale"])
        return Surprise(p.key, p.raw_actual, p.raw_forecast, round(z, 2)) if z >= self.z_min else None
