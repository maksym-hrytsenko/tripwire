"""Exemplars for level 2 of the urgent filter: the headlines that caused sharp moves.

    python -m analysis.build_filter                   # writes src/tripwire/data/urgent_exemplars.json

From results/attribution.json every move with a strong or manually checked cause gives its cause headline
and the bot's event type (the bot's own rules must recognise the headline; manual causes use the study category),
the asset group and the size of the move. Word weights (IDF) come from the whole news stream, so the
similarity favours specific words. `stats` holds per-type numbers shown by `/urgent types`.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
from collections import Counter, defaultdict
from datetime import datetime

from tripwire.urgent.events import EventClassifier
from tripwire.urgent.similarity import tokens

from . import news
from .common import RESULTS, ROOT, STUDY_END, STUDY_START, UTC, write_json

OUT = ROOT / "src" / "tripwire" / "data" / "urgent_exemplars.json"
# study category -> bot event type, when the bot's rules do not classify the cause headline
CATEGORY_TYPE = {"tariffs_trade": "tariff_shock", "central_bank": "central_bank_decision", "macro_data": "macro_data",
                 "war_geopolitics": "war_escalation", "leadership": "leadership_change",
                 "export_controls_china": "export_controls", "earnings_company": "earnings_results",
                 "hacks_exchanges": "exchange_hack", "crypto_policy": "crypto_policy", "ai_sector": "ai_sector_shock",
                 "regulation": "enforcement"}
ASSETS = ["BTC", "ETH", "NVDA"]


def exemplars(rows: list[dict], classifier: EventClassifier, *, until: float | None = None) -> list[dict]:
    watched = classifier.assets(ASSETS)
    out, seen = [], set()
    for r in rows:
        if r["confidence"] not in ("strong", "manual") or not r["cause"] or (until is not None and r["onset"] >= until):
            continue
        title = r["cause"]["title"]
        key = " ".join(sorted(set(tokens(title))))
        if key in seen:
            continue
        signal = classifier.classify(title, watched)
        if signal is not None and signal.type.id != "price_action":
            etype = signal.type.id
        elif r["confidence"] == "manual":  # a cause checked by hand counts even when the rules miss it
            etype = CATEGORY_TYPE.get(r["category"] or "")
        else:
            continue  # a headline the rules do not see as an event is a coincidence more often than a cause
        if etype is None or etype not in classifier.types:
            continue
        seen.add(key)
        out.append({"title": title, "type": etype, "group": r["group"], "move": abs(r["pct"]),
                    "when": r["onset_utc"][:10], "confidence": r["confidence"]})
    return out


def idf_table(vocabulary: set[str]) -> tuple[dict[str, float], float]:
    """IDF of the exemplars' tokens over every headline of the stream (the bot's live sources)."""
    docs = [n.title for n in news.stream()]
    df: Counter[str] = Counter()
    for title in docs:
        df.update(set(tokens(title)) & vocabulary)
    n = len(docs)
    return {t: round(math.log((n + 1) / (df[t] + 1)) + 1, 3) for t in vocabulary}, round(math.log(n + 1) + 1, 3)


def type_stats(rows: list[dict], classifier: EventClassifier, ex: list[dict]) -> dict[str, dict]:
    by_type: dict[str, list[float]] = defaultdict(list)
    titles = {e["title"]: e["type"] for e in ex}
    for r in rows:
        if r["cause"] and r["cause"]["title"] in titles:
            by_type[titles[r["cause"]["title"]]].append(abs(r["pct"]))
    period = f"{STUDY_START:%m.%Y}–{datetime.fromtimestamp(STUDY_END.timestamp() - 1, UTC):%m.%Y}"
    return {t: {"moves": len(v), "median_move": round(statistics.median(v), 2), "period": period}
            for t, v in by_type.items()}


def build(rows: list[dict], *, until: float | None = None) -> dict:
    classifier = EventClassifier.load()
    ex = exemplars(rows, classifier, until=until)
    vocab = {t for e in ex for t in tokens(e["title"])}
    idf, default = idf_table(vocab)
    return {"built": f"{STUDY_END:%Y-%m-%d}", "source": "analysis/build_filter.py (docs/URGENT_STUDY.md)",
            "exemplars": ex, "idf": idf, "default_idf": default, "stats": type_stats(rows, classifier, ex)}


def main() -> None:
    argparse.ArgumentParser().parse_args()
    rows = json.loads((RESULTS / "attribution.json").read_text())
    data = build(rows)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=0, sort_keys=False) + "\n", encoding="utf-8")
    write_json(RESULTS / "exemplars.json", data)
    counts = Counter(e["type"] for e in data["exemplars"])
    print(f"{len(data['exemplars'])} exemplars -> {OUT.relative_to(ROOT)}: {dict(counts.most_common())}")


if __name__ == "__main__":
    main()
