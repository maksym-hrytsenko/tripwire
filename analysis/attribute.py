"""Reverse analysis: for every sharp move, which news caused it, checked against random moments.

    python -m analysis.attribute --z 6

1. Candidates. Headlines around the onset (real-time sources from 60 min before to 45 min after it,
   Reddit posts up to 2 hours after it, as they lag the news) that are a cause category
   (analysis/causes.py) and are about the asset group, unless the category moves every market.
   Score = category weight x time proximity x relevance (x1.5 when the headline names the asset)
   x source (real-time 1.0, Reddit 0.6-0.9 by votes) x form (0.4 for "Official's name: quote" commentary,
   x0.6 for hedged wording such as "could" or "talks", x1.3 for a decision such as "imposes" or "resigns";
   scheduled data prints count only within 5 minutes of the onset).
   A headline's type is the bot's own rule type when its rules see an event ("tariff_shock"), otherwise
   the study's broad category ("other:war_geopolitics", weight x0.6).
2. Baseline. The same search at placebo moments: each onset moved to other days at the same clock time
   (no move nearby). lift = share at moves / share at placebo moments. A type with lift near 1 only
   coincides with moves (FinancialJuice posts war headlines all day, data prints come at the busy hours);
   lift >> 1 means it moves prices.
3. Cause = the candidate with the best score x min(lift, 4). "strong": score >= 0.5 and lift >= 1.5;
   "weak": score >= 0.25 and lift >= 1.2; otherwise "без явної новини" (nothing is invented).
   The share of placebo moments that would get a "strong" cause is the method's false attribution rate.
Manual corrections from a web search (analysis/manual_causes.json, with the source link) take precedence.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
from collections import Counter, defaultdict
from functools import lru_cache

from tripwire.urgent.events import EventClassifier

from . import causes, news
from .common import FJ_START, RESULTS, ROOT, STUDY_END, STUDY_START, write_json

BEFORE_MIN = 60
AFTER_FAST_MIN = 45
AFTER_SLOW_MIN = 120
RANDOM_SAMPLES = 4000
WEIGHT = {"hacks_exchanges": 1.0, "export_controls_china": 1.0, "tariffs_trade": 1.0, "crypto_policy": 1.0,
          "central_bank": 0.9, "leadership": 0.9, "macro_data": 0.9, "war_geopolitics": 0.7, "regulation": 0.7,
          "earnings_company": 0.8, "ai_sector": 0.6, "politics": 0.5}
STRONG, WEAK = 0.5, 0.25
MANUAL = ROOT / "analysis" / "manual_causes.json"
_WORD = re.compile(r"[a-z0-9]+")
# "Fed's Barkin: ...", "RBA's Gov. Bullock: ..." - commentary, rarely a market mover by itself
_SPEAKER = re.compile(r"^(?!(trump|white house|president trump|powell|fed|fomc|nvidia|binance|ustr|commerce)\s*:)"
                      r"[A-Z][\w'’.\- ]{1,45}:\s", re.I)
# an event that happened vs talk about one
_DECISIVE = re.compile(r"\b(impos\w+|announc\w+|signs?|signed|paus\w+|suspend\w*|lift\w*|cuts?|raises?|hikes?|"
                       r"approv\w+|bans?|banned|resign\w*|steps? down|reinstat\w+|ousted|fired|halt\w*|hack\w*|"
                       r"exploit\w*|stolen|drained|launch\w*|strikes?|attack\w*|invad\w+|declar\w+|agree\w*|deal reached|"
                       r"effective|orders?|ordered|blocks?|blocked|restrict\w*|delist\w*|files? for|collaps\w+)\b", re.I)
_HEDGED = re.compile(r"\b(could|may|might|considering|consider|weighs?|mulls?|talks?|update|watch live|plans?|"
                     r"expects?|expected|says? it is|hopes?|would|analy[sz]\w+|guess|outlook|preview|ahead of)\b|\?", re.I)
DECAY_MIN = {"fj": 12, "fed": 12, "wu": 30}  # how fast a real-time source reports after the onset
# "US CPI 3.1% vs 3.0% expected", "PMI at 48.9 vs 49.9": a scheduled release
_DATA_PRINT = re.compile(r"\d.*\b(vs\.?|forecast|previous|expected|est\.?|prior)\b.*\d|\bactual\b", re.I)


def relevant(title: str, cat: str, group: str) -> bool:
    if not cat.startswith("other:"):
        return True  # the bot's rules already checked which assets the event moves
    cat = cat.split(":", 1)[1]
    if causes.about(title, group):
        return True
    if cat in causes.MARKET_WIDE:
        return True
    return group == "nvda" and cat in {"export_controls_china", "ai_sector"}


_CLASSIFIER = EventClassifier.load()
_WATCHED = {"crypto": _CLASSIFIER.assets(["BTC", "ETH"]), "nvda": _CLASSIFIER.assets(["NVDA"])}


@lru_cache(maxsize=None)
def classify(title: str, group: str) -> str | None:
    """The bot's rule type when its rules see an event for the group's assets ("tariff_shock"),
    otherwise the study's broad category ("other:war_geopolitics"); None for no cause at all."""
    signal = _CLASSIFIER.classify(title, _WATCHED[group])
    if signal is not None and signal.type.id != "price_action" and signal.score >= _CLASSIFIER.important_threshold:
        return signal.type.id
    if _DATA_PRINT.search(title):
        return "other:macro_data"
    cat = causes.category(title)
    if cat is None or cat == "price_action":
        return cat
    return f"other:{cat}"


def score(n: news.News, cat: str, group: str, anchor: int) -> float:
    lag = (n.t - anchor) / 60
    if cat in ("other:macro_data", "macro_data") and abs(lag) > 5:
        return 0.0
    if n.fast:
        proximity = math.exp(-abs(lag) / 25) if lag < 0 else math.exp(-lag / DECAY_MIN.get(n.source, 15))
        source = 1.0
    else:  # a Reddit post comes after the news: center the window a little after the onset
        if n.score < 20:
            return 0.0
        proximity = math.exp(-abs(lag - 20) / 45)
        source = min(0.9, 0.5 + math.log10(n.score) / 10)
    form = 0.4 if _SPEAKER.match(n.title) else 1.0
    if _HEDGED.search(n.title):
        form *= 0.6
    elif _DECISIVE.search(n.title):
        form *= 1.3
    boost = 1.5 if causes.about(n.title, group) else 1.0
    weight = 1.0 if not cat.startswith("other:") else 0.6 * WEIGHT.get(cat.split(":", 1)[1], 0.3)
    return weight * proximity * source * form * boost


def candidates(group: str, onset: int, end: int) -> list[tuple[float, str, news.News]]:
    out = []
    for n in news.between(onset - BEFORE_MIN * 60, end + AFTER_SLOW_MIN * 60):
        if n.fast and n.t > end + AFTER_FAST_MIN * 60:
            continue
        cat = classify(n.title, group)
        if cat is None or cat == "price_action" or not relevant(n.title, cat, group):
            continue
        anchor = onset if n.t <= onset or group != "nvda" else min(n.t, end)
        s = score(n, cat, group, anchor)
        if s >= 0.1:
            out.append((s, cat, n))
    return sorted(out, key=lambda c: -c[0])


def presence(cands: list[tuple[float, str, news.News]]) -> dict[str, float]:
    """Best score per category in one window."""
    best: dict[str, float] = {}
    for s, cat, _ in cands:
        best[cat] = max(best.get(cat, 0.0), s)
    return best


def window_of(e: dict) -> tuple[int, int]:
    lead = max((m for m in e["moves"] if m["asset"] != "QQQ"), key=lambda m: abs(m["z"]))
    end = max(e["onset"], lead["peak"]) if e["group"] == "nvda" else e["onset"]
    return e["onset"], end


def baseline(group: str, events: list[dict], seed: int = 11) -> list[dict[str, float]]:
    """Placebo moments: the onset time of every move moved to other days (same clock time, 1-21 days away,
    no move of the group within 3 hours). Controls for the time of day: scheduled releases and the US open
    are both busy for news and volatile, which plain random moments would credit to the news."""
    rng = random.Random(seed)
    busy = sorted(e["onset"] for e in events)
    start, stop = int(FJ_START.timestamp()), int(STUDY_END.timestamp())
    out = []
    per_event = max(1, RANDOM_SAMPLES // max(1, len(events)))
    for e in events:
        onset, end = window_of(e)
        tries = 0
        made = 0
        while made < per_event and tries < 40:
            tries += 1
            shift = rng.choice([-1, 1]) * rng.randint(1, 21) * 86400
            t = onset + shift
            if not start <= t < stop - 3600:
                continue
            i = _bisect(busy, t)
            if any(abs(t - b) < 3 * 3600 for b in busy[max(0, i - 1):i + 1]):
                continue
            out.append(presence(candidates(group, t, end + shift)))
            made += 1
    return out


def _bisect(values: list[int], x: int) -> int:
    from bisect import bisect_left

    return bisect_left(values, x)


def lifts(group: str, at_moves: list[dict[str, float]], at_random: list[dict[str, float]],
          level: float = WEAK) -> dict[str, dict]:
    out = {}
    cats = {c for p in at_moves + at_random for c in p}
    for cat in sorted(cats):
        o = sum(1 for p in at_moves if p.get(cat, 0) >= level) / max(1, len(at_moves))
        b = sum(1 for p in at_random if p.get(cat, 0) >= level) / max(1, len(at_random))
        out[cat] = {"moves": round(o, 3), "random": round(b, 3), "lift": round(o / b, 2) if b else (9.9 if o else 0.0)}
    return out


def decide(cands, lift: dict[str, dict]) -> tuple[str, tuple | None]:
    best, best_value = None, 0.0
    for c in cands:
        value = c[0] * min(lift.get(c[1], {}).get("lift", 1.0), 4.0)
        if value > best_value:
            best, best_value = c, value
    if best is None:
        return "none", None
    s, cat, _ = best
    l = lift.get(cat, {}).get("lift", 1.0)
    if s >= STRONG and l >= 1.5:
        return "strong", best
    if s >= WEAK and l >= 1.2:
        return "weak", best
    return "none", None


def load_manual() -> dict[str, dict]:
    if not MANUAL.exists():
        return {}
    return {row["id"]: row for row in json.loads(MANUAL.read_text(encoding="utf-8"))}


def run(z_min: float) -> tuple[list[dict], dict]:
    events = [e for e in json.loads((RESULTS / "moves.json").read_text())["events"]
              if STUDY_START.timestamp() <= e["onset"] < STUDY_END.timestamp() and e["strength"] >= z_min]
    manual = load_manual()
    rows, stats = [], {}
    for group in ("crypto", "nvda"):
        group_events = [e for e in events if e["group"] == group]
        cands = {e["id"]: candidates(group, *window_of(e)) for e in group_events}
        at_moves = [presence(c) for c in cands.values()]
        at_random = baseline(group, group_events)
        lift = lifts(group, at_moves, at_random)
        false_strong = sum(1 for p in at_random if decide(
            [(s, c, None) for c, s in p.items()], lift)[0] == "strong") / len(at_random)
        false_any = sum(1 for p in at_random if decide([(s, c, None) for c, s in p.items()], lift)[0] != "none") \
            / len(at_random)
        stats[group] = {"lift": lift, "random_strong": round(false_strong, 3), "random_any": round(false_any, 3),
                        "events": len(group_events), "random_samples": len(at_random)}
        for e in group_events:
            confidence, best = decide(cands[e["id"]], lift)
            lead = max((m for m in e["moves"] if m["asset"] != "QQQ"), key=lambda m: abs(m["z"]))
            row = {**{k: e[k] for k in ("id", "group", "onset", "onset_utc", "strength", "direction", "window", "pct")},
                   "assets": sorted({m["asset"] for m in e["moves"] if m["asset"] != "QQQ"}),
                   "lead_asset": lead["asset"], "peak": lead["peak"],
                   "market_z": next((m["z"] for m in e["moves"] if m["asset"] == "QQQ"), None),
                   "confidence": confidence, "category": best[1] if best else None,
                   "cause": ({"title": best[2].title, "source": best[2].source, "t": best[2].t,
                              "lag_min": round((best[2].t - e["onset"]) / 60, 1), "score": round(best[0], 3)}
                             if best else None),
                   "candidates": [{"title": n.title, "source": n.source, "lag_min": round((n.t - e["onset"]) / 60, 1),
                                   "category": c, "score": round(s, 3)} for s, c, n in cands[e["id"]][:4]]}
            if e["id"] in manual:
                m = manual[e["id"]]
                row["auto"] = {"category": row["category"], "title": (row["cause"] or {}).get("title")}
                row["manual_note"] = m.get("note", "")
                if m.get("category"):
                    row["category"], row["confidence"] = m["category"], "manual"
                    row["cause"] = {"title": m["title"], "source": m.get("source", "web"), "url": m.get("url"),
                                    "lag_min": m.get("lag_min"), "t": None}
                else:  # checked by hand: no news found
                    row["category"], row["confidence"], row["cause"] = None, "none", None
            rows.append(row)
    return rows, stats


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--z", type=float, default=6.0)
    args = ap.parse_args()
    rows, stats = run(args.z)
    write_json(RESULTS / "attribution.json", rows)
    write_json(RESULTS / "attribution-stats.json", stats)
    for group in ("crypto", "nvda"):
        sub = [r for r in rows if r["group"] == group]
        st = stats[group]
        print(f"\n{group}: {len(sub)} moves, {dict(Counter(r['confidence'] for r in sub))}; random moments: "
              f"strong {st['random_strong']:.0%}, any {st['random_any']:.0%}")
        print(f"  {'category':24} {'moves':>6} {'random':>7} {'lift':>5} {'attributed':>10}")
        attributed = Counter(r["category"] for r in sub if r["confidence"] != "none")
        for cat, v in sorted(st["lift"].items(), key=lambda kv: -kv[1]["lift"]):
            print(f"  {cat:24} {v['moves']:>6.1%} {v['random']:>7.1%} {v['lift']:>5} {attributed.get(cat, 0):>10}")


if __name__ == "__main__":
    main()
