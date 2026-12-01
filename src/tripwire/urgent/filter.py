"""Urgent filter, levels 1 and 2: rules, then similarity to headlines that moved prices.

Level 3 (the model confirms the event and writes a short version) runs in the pipeline, only for the
candidates this filter lets through (pipeline/ai.py, `verify_urgent`).

    score = rule score (events.py)
          + bonus when the headline is close to a past mover of the same type
          - penalty when an urgent market-wide type (tariffs, central banks, war) has nothing similar
            among the past movers; company and sector types (leadership, results, export controls) are
            precise by their rules and have few exemplars, so they get no penalty
    rescue: no rule matched, but the headline is very close to a past mover -> that mover's type

All numbers are in data/urgent.toml [similarity] and come from the backtest (docs/URGENT_STUDY.md).
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, replace
from importlib import resources
from pathlib import Path
from typing import Any

from .events import EventClassifier, EventSignal, TypeHistory, WatchedAsset
from .macro import MacroSurprise
from .similarity import ExemplarIndex


@dataclass(frozen=True)
class SimilaritySettings:
    high: float = 0.5
    mid: float = 0.35
    low: float = 0.15
    bonus_high: int = 10
    bonus_mid: int = 5
    penalty_unlike: int = 10
    rescue: float = 0.6  # similarity that makes a candidate without a rule match

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SimilaritySettings":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


class UrgentFilter:
    def __init__(self, classifier: EventClassifier, index: ExemplarIndex | None = None,
                 settings: SimilaritySettings | None = None, macro: MacroSurprise | None = None):
        self.classifier = classifier
        self.index = index
        self.settings = settings or SimilaritySettings()
        self.macro = macro

    @classmethod
    def load(cls, path: Path | None = None) -> "UrgentFilter":
        """The built-in data/urgent.toml (or an own copy) and the exemplars of the study."""
        if path is None:
            data = tomllib.loads(resources.files("tripwire.data").joinpath("urgent.toml").read_text(encoding="utf-8"))
        else:
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        classifier, index = EventClassifier(data), ExemplarIndex.load()
        for type_id, st in index.stats.items():  # the study's numbers for `/urgent types`
            if type_id in classifier.types:
                classifier.types[type_id] = replace(classifier.types[type_id], history=TypeHistory(
                    int(st.get("moves", 0)), float(st.get("median_move", 0.0)), str(st.get("period", ""))))
        return cls(classifier, index, SimilaritySettings.from_dict(data.get("similarity", {})), MacroSurprise.load())

    @property
    def types(self):
        return self.classifier.types

    @property
    def important_threshold(self) -> int:
        return self.classifier.important_threshold

    def watched(self, specs: list[str]) -> list[WatchedAsset]:
        return self.classifier.assets(specs)

    def macro_signal(self, title: str, watched: list[WatchedAsset]) -> EventSignal | None:
        """A scheduled release far from its forecast (data/macro_surprise.json)."""
        etype = self.classifier.types.get("macro_surprise")
        surprise = self.macro.check(title) if (self.macro is not None and etype is not None) else None
        if surprise is None or not watched:
            return None
        signal = EventSignal(etype, etype.base, [a.symbol for a in watched], entity=surprise.key.lower(),
                             reasons=[f"macro surprise {surprise.z:.1f} >= {self.macro.z_min} -> macro_surprise "
                                      f"+{etype.base}"])
        signal.surprise = surprise.describe()
        return signal

    def evaluate(self, text: str, title: str, assets: list[str], *, official: bool = False) -> EventSignal | None:
        watched = self.classifier.assets(assets)
        macro = self.macro_signal(title, watched)
        if macro is not None:
            return macro
        signal = self.classifier.classify(text, watched, official=official)
        if self.index is None or not len(self.index):
            return signal
        s = self.settings
        if signal is None:
            match = self.index.nearest(title)
            etype = self.classifier.types.get(match.exemplar.type) if match else None
            if match is None or etype is None or match.score < s.rescue:
                return None
            affected = self.classifier.affected(etype, text, watched)
            if not affected or (etype.scope == "crypto" and not self.classifier.is_crypto(text)):
                return None
            signal = EventSignal(etype, min(100, etype.base + s.bonus_high), affected,
                                 reasons=[f"no rule, similar ({match.score:.2f}) to «{match.exemplar.title[:60]}» "
                                          f"-> {etype.id} +{etype.base + s.bonus_high}"])
            signal.similarity, signal.exemplar = match.score, match.exemplar.title
            return signal
        match = self.index.nearest(title, {signal.type.id})
        score = match.score if match else 0.0
        if score >= s.high:
            signal.score = min(100, signal.score + s.bonus_high)
            signal.reasons.append(f"similar {score:.2f} +{s.bonus_high}")
        elif score >= s.mid:
            signal.score = min(100, signal.score + s.bonus_mid)
            signal.reasons.append(f"similar {score:.2f} +{s.bonus_mid}")
        elif signal.type.urgent and signal.type.scope == "market" and score < s.low:
            # only broad market types: their rules also catch chatter; company types are precise already
            signal.score = max(0, signal.score - s.penalty_unlike)
            signal.reasons.append(f"unlike past movers {score:.2f} -{s.penalty_unlike}")
        if match is not None:
            signal.similarity, signal.exemplar = match.score, match.exemplar.title
        return signal
