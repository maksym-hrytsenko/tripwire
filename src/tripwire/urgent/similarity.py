"""Level 2 of the urgent filter: similarity to headlines that really moved prices (data/urgent_exemplars.json).

The exemplars and the word weights come from the reverse study (analysis/build_filter.py): every sharp move
of BTC, ETH or NVDA with a found cause gives its headline, type and move. A new headline is compared with
them by TF-IDF cosine similarity over words and word pairs; the IDF is computed on the whole news stream,
so common words ("says", "market") weigh little and specific ones ("tariff", "withdrawals") a lot.

Pure Python: a few hundred exemplars, well under a millisecond per headline, no model in memory.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

_WORD = re.compile(r"[a-z][a-z0-9'&.-]*[a-z0-9]|[a-z]|\d+(?:[.,]\d+)?%?")
STOPWORDS = frozenset(
    "a an the and or of to in on for at by with from as is are was were be been it its this that these those "
    "has have had will would can could may might into over after before about than says said say new more "
    "us u.s. not no up down out amid via per vs".split())


def tokens(text: str) -> list[str]:
    """Words (numbers collapse into "#" and "#%") and adjacent word pairs."""
    words = []
    for w in _WORD.findall(text.lower()):
        w = re.sub(r"['’]s$", "", w).strip(".'")
        if not w or w in STOPWORDS:
            continue
        if w[0].isdigit():
            w = "#%" if w.endswith("%") else "#"
        words.append(w)
    return words + [f"{a} {b}" for a, b in zip(words, words[1:])]


@dataclass(frozen=True)
class Exemplar:
    title: str
    type: str  # event type id in urgent.toml
    group: str  # crypto | nvda | market
    move: float  # |move| of the lead asset, %
    when: str  # UTC date


@dataclass(frozen=True)
class Match:
    score: float
    exemplar: Exemplar


class ExemplarIndex:
    def __init__(self, exemplars: list[Exemplar], idf: dict[str, float], default_idf: float,
                 stats: dict[str, dict] | None = None):
        self.exemplars = exemplars
        self.stats = stats or {}  # per event type: moves explained and their median size (the study)
        self.idf = idf
        self.default_idf = default_idf
        self._vectors = [self.vector(e.title) for e in exemplars]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ExemplarIndex":
        exemplars = [Exemplar(e["title"], e["type"], e.get("group", "market"), float(e.get("move", 0.0)),
                              e.get("when", "")) for e in data.get("exemplars", [])]
        return cls(exemplars, {k: float(v) for k, v in data.get("idf", {}).items()},
                   float(data.get("default_idf", 8.0)), data.get("stats", {}))

    @classmethod
    def load(cls, path: Path | None = None) -> "ExemplarIndex":
        if path is None:
            text = resources.files("tripwire.data").joinpath("urgent_exemplars.json").read_text(encoding="utf-8")
        else:
            text = path.read_text(encoding="utf-8")
        return cls.from_dict(json.loads(text))

    def vector(self, text: str) -> dict[str, float]:
        counts: dict[str, int] = {}
        for t in tokens(text):
            counts[t] = counts.get(t, 0) + 1
        vec = {t: (1 + math.log(c)) * self.idf.get(t, self.default_idf) for t, c in counts.items()}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {t: v / norm for t, v in vec.items()}

    def nearest(self, text: str, types: set[str] | None = None) -> Match | None:
        """The most similar exemplar (optionally only of the given types); None when nothing shares a word."""
        query = self.vector(text)
        best: Match | None = None
        for exemplar, vec in zip(self.exemplars, self._vectors):
            if types is not None and exemplar.type not in types:
                continue
            small, large = (query, vec) if len(query) < len(vec) else (vec, query)
            score = sum(v * large.get(t, 0.0) for t, v in small.items())
            if score > 0 and (best is None or score > best.score):
                best = Match(round(score, 3), exemplar)
        return best

    def add(self, exemplars: list[Exemplar]) -> None:
        """Live exemplars (urgent/learning.py) next to the study's; the same IDF, so scores stay comparable."""
        have = {e.title for e in self.exemplars}
        for e in exemplars:
            if e.title not in have:
                self.exemplars.append(e)
                self._vectors.append(self.vector(e.title))
                have.add(e.title)

    def remove_title(self, title: str) -> None:
        keep = [i for i, e in enumerate(self.exemplars) if e.title != title]
        self.exemplars = [self.exemplars[i] for i in keep]
        self._vectors = [self._vectors[i] for i in keep]

    def __len__(self) -> int:
        return len(self.exemplars)
