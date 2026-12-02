"""Reverse study on significant moves (analysis/significant.py): which news come before moves of >= T %.

    python -m analysis.impact_study               # causes, tables, known cases, backtest; results/impact-study.json

1. Candidates. Headlines before the move, in a window that fits its speed: an instant move (T within 4 hours) looks
   6 hours back and 1 hour into the move; a drift looks 48 hours back and up to 48 hours into the move, because a
   slide over days can follow news of the day before. The headline's type is the bot's rule type, else the broad
   category (analysis/causes.py). Score = weight x time proximity (hours for instant moves, half a day for drifts)
   x wording (commentary 0.4, hedged 0.6, decisive 1.3) x 1.5 when it names the asset.
2. Placebo. The same windows at random moments with no significant move of the group within a day: the share of
   windows with each type at moves / at placebo moments = lift. FinancialJuice posts all day, so over 48 hours most
   types are present anywhere; only types that are clearly more frequent before moves count.
3. Cause: best score x min(lift, 4); "strong" for score >= 0.5 and lift >= 1.5, "weak" for >= 0.25 and lift >= 1.2,
   otherwise "без явної новини". Nothing is invented.
4. Backtest of the bot's filter (levels 1-2) on the live stream: a push is a hit when a significant move of a pushed
   asset starts within 24 hours after it, or has started but not yet reached the threshold; a move is caught when a
   push comes between 24 hours before its onset and the moment it reaches the threshold.
"""

from __future__ import annotations

import json
import math
import random
import statistics
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from . import attribute, causes, news
from .backtest import ASSETS, groups_of, live_items, make_filter, run_filter
from .archives import EPOCH
from .common import FJ_START, RESULTS, STUDY_END, STUDY_START, UTC, write_json

WINDOW = {"instant": (6 * 3600, 2 * 3600), "drift": (48 * 3600, 48 * 3600)}  # before onset, into the move
TAU = {"instant": 1.5 * 3600, "drift": 12 * 3600}
PLACEBO = 3000
KNOWN = [  # the user's examples and the cases the earlier study confirmed
    ("2025-04-02 20:00", "crypto", "мита «Дня визволення» (2 квітня 2025)"),
    ("2025-04-09 17:00", "crypto", "пауза мит на 90 днів"),
    ("2025-10-10 21:00", "crypto", "мита 100 % на Китай"),
    ("2026-10-29 20:00", "crypto", "злам Binance на $6,3 млрд"),
    ("2025-04-03 13:30", "nvda", "мита «Дня визволення» (NVDA)"),
    ("2025-04-09 17:30", "nvda", "пауза мит (NVDA)"),
    ("2026-11-11 22:00", "nvda", "публікація NYT про Хуанга"),
    ("2026-11-12 14:30", "nvda", "Хуанг іде у відставку"),
    ("2026-11-23 14:00", "nvda", "Хуанга повернули на посаду"),
]


def load_events() -> list[dict]:
    return json.loads((RESULTS / "significant.json").read_text())["events"]


def score(n: news.News, cat: str, group: str, onset: int, reaction: str) -> float:
    lag = n.t - onset
    if cat in ("other:macro_data", "macro_data", "macro_surprise") and abs(lag) > 3600 and reaction == "instant":
        return 0.0
    tau = TAU[reaction]
    proximity = math.exp(-abs(lag) / tau) if lag <= 0 else math.exp(-lag / (tau / 2))
    if n.fast:
        source = 1.0
    else:
        if n.score < 20:
            return 0.0
        source = min(0.9, 0.5 + math.log10(n.score) / 10)
    form = 0.4 if attribute._SPEAKER.match(n.title) else 1.0
    if attribute._HEDGED.search(n.title):
        form *= 0.6
    elif attribute._DECISIVE.search(n.title):
        form *= 1.3
    boost = 1.5 if causes.about(n.title, group) else 1.0
    weight = 1.0 if not cat.startswith("other:") else 0.6 * attribute.WEIGHT.get(cat.split(":", 1)[1], 0.3)
    return weight * proximity * source * form * boost


def candidates(group: str, onset: int, reaction: str) -> list[tuple[float, str, news.News]]:
    before, into = WINDOW[reaction]
    out = []
    for n in news.between(onset - before, onset + into):
        cat = attribute.classify(n.title, group)
        if cat is None or cat == "price_action" or not attribute.relevant(n.title, cat, group):
            continue
        s = score(n, cat, group, onset, reaction)
        if s >= 0.1:
            out.append((s, cat, n))
    return sorted(out, key=lambda c: -c[0])


def placebo(group: str, events: list[dict], seed: int = 7) -> dict[str, list[dict[str, float]]]:
    rng = random.Random(seed)
    onsets = sorted(e["onset"] for e in events if e["group"] == group)
    lo, hi = max(STUDY_START.timestamp(), FJ_START.timestamp()), STUDY_END.timestamp() - 3 * 86400
    out: dict[str, list] = {"instant": [], "drift": []}
    for reaction in out:
        while len(out[reaction]) < PLACEBO // 2:
            t = int(rng.uniform(lo, hi))
            i = bisect_left(onsets, t - 86400)
            if i < len(onsets) and onsets[i] <= t + 86400:
                continue
            out[reaction].append(attribute.presence(candidates(group, t, reaction)))
    return out


def lifts(at_moves: list[dict[str, float]], at_random: list[dict[str, float]]) -> dict[str, dict]:
    cats = {c for p in at_moves for c in p}
    out = {}
    for c in cats:
        m = sum(1 for p in at_moves if p.get(c, 0) >= 0.25) / max(1, len(at_moves))
        r = sum(1 for p in at_random if p.get(c, 0) >= 0.25) / max(1, len(at_random))
        out[c] = {"moves": round(m, 3), "random": round(r, 3), "lift": round(m / r, 2) if r else (9.9 if m else 0.0)}
    return out


def attribute_all(events: list[dict]) -> tuple[list[dict], dict]:
    rows, stats = [], {}
    for group in ("crypto", "nvda"):
        evs = [e for e in events if e["group"] == group and e["onset"] >= FJ_START.timestamp()]
        cands = {e["id"]: candidates(group, e["onset"], e["reaction"]) for e in evs}
        rand = placebo(group, events)
        lift = {}
        for reaction in ("instant", "drift"):
            at = [attribute.presence(cands[e["id"]]) for e in evs if e["reaction"] == reaction]
            lift[reaction] = lifts(at, rand[reaction])
        stats[group] = {"lift": lift, "events": len(evs)}
        for e in evs:
            confidence, best = attribute.decide(cands[e["id"]], lift[e["reaction"]])
            row = {**e, "confidence": confidence, "category": best[1] if best else None,
                   "cause": ({"title": best[2].title, "source": best[2].source, "t": best[2].t,
                              "lag_h": round((best[2].t - e["onset"]) / 3600, 2), "score": round(best[0], 3)}
                             if best else None),
                   "candidates": [{"title": n.title, "source": n.source, "t": n.t, "category": c, "score": round(s, 3),
                                   "lag_h": round((n.t - e["onset"]) / 3600, 2)} for s, c, n in cands[e["id"]][:8]]}
            rows.append(row)
    return rows, stats


def cause_label(cat: str | None) -> str:
    if not cat:
        return "без явної новини"
    if cat.startswith("other:"):
        return causes.label(cat.split(":", 1)[1])
    from tripwire.urgent.filter import UrgentFilter

    t = UrgentFilter.load().types.get(cat)
    return t.label_uk if t else cat


def cause_table(rows: list[dict], group: str) -> list[dict]:
    by: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r["group"] == group:
            by[cause_label(r["category"] if r["confidence"] != "none" else None)].append(r)
    out = []
    for label, rs in sorted(by.items(), key=lambda kv: (kv[0] == "без явної новини", -len(kv[1]))):
        size = [abs(r["pct"]) for r in rs]
        lags = [r["cause"]["lag_h"] for r in rs if r.get("cause")]
        out.append({"cause": label, "moves": len(rs), "mean": round(statistics.mean(size), 1),
                    "median": round(statistics.median(size), 1),
                    "instant": sum(r["reaction"] == "instant" for r in rs),
                    "drift": sum(r["reaction"] == "drift" for r in rs),
                    "held": sum(r["outcome"] == "held" for r in rs),
                    "reverted": sum(r["outcome"] != "held" for r in rs),
                    "reach_h": round(statistics.median(r["reach"] for r in rs) / 3600, 1),
                    "news_before_h": round(-statistics.median(lags), 1) if lags else None})
    return out


def known_cases(rows: list[dict], events: list[dict]) -> list[dict]:
    out = []
    for when, group, label in KNOWN:
        t = int(datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=UTC).timestamp())
        near = [e for e in events if e["group"] == group and abs(e["onset"] - t) <= 2 * 86400]
        e = min(near, key=lambda e: abs(e["onset"] - t)) if near else None
        r = next((r for r in rows if e and r["id"] == e["id"]), None)
        out.append({"case": label, "at": when, "event": e["id"] if e else None, "pct": e["pct"] if e else None,
                    "reaction": e["reaction"] if e else None, "outcome": e["outcome"] if e else None,
                    "cause": cause_label(r["category"]) if r and r["confidence"] != "none" else
                    ("без явної новини" if r else None),
                    "title": (r["cause"] or {}).get("title") if r else None})
    return out


# --- backtest --------------------------------------------------------------------------------------------------

HORIZONS = {"4h": 4 * 3600, "24h": 86400, "7d": 7 * 86400}
RANDOM_DRAWS = 20


class Prices:
    """Excursion from the price at a moment: the largest |change| within a horizon, per asset."""

    def __init__(self):
        import numpy as np

        from .significant import crypto_series, stock_series

        self.np = np
        self.series = {}
        for asset in ("BTC", "ETH"):
            _, _, minutes = crypto_series(asset)
            base = int(EPOCH.timestamp())
            self.series[asset] = (base, minutes)
        self.nvda = stock_series("NVDA")

    def excursion(self, asset: str, t: int, horizon: int) -> float | None:
        np = self.np
        if asset in self.series:
            base, minutes = self.series[asset]
            k = (t - base) // 60
            if k < 1 or k + horizon // 60 >= len(minutes):
                return None
            p0 = minutes[k - 1]
            seg = minutes[k:k + horizon // 60]
        elif asset == "NVDA":
            times, closes = self.nvda
            k = int(np.searchsorted(times, t, side="right"))
            if k < 1 or k >= len(times) or t + horizon > times[-1]:
                return None
            p0 = closes[k - 1]
            seg = closes[k:int(np.searchsorted(times, t + horizon, side="right"))]
        else:
            return None
        if not len(seg):
            return 0.0
        up, down = float(seg.max()) / p0 - 1, float(seg.min()) / p0 - 1
        return (up if abs(up) >= abs(down) else down) * 100

    def moved(self, assets: list[str], t: int, thresholds: dict[str, float]) -> dict[str, bool] | None:
        out = {}
        for h, w in HORIZONS.items():
            values = [(a, self.excursion(a, t, w)) for a in assets if a in thresholds]
            values = [(a, v) for a, v in values if v is not None]
            if not values:
                return None
            out[h] = any(abs(v) >= thresholds[a] for a, v in values)
        return out


def backtest(events: list[dict], threshold: int = 75, flt=None, prices: Prices | None = None,
             thresholds: dict[str, float] | None = None) -> dict:
    """Precision: share of pushes after which a pushed asset moved by its threshold within 4 h / 24 h / 7 days,
    against the same share at random moments with the same assets (a 5 % move within a week happens almost any
    time, so only the difference to random means something). Recall: significant moves with a push before them."""
    from .significant import DEFAULT_T

    thresholds = thresholds or DEFAULT_T
    prices = prices or Prices()
    items = live_items(int(FJ_START.timestamp()), int(STUDY_END.timestamp()))
    flt = flt or make_filter(json.loads((attribute.ROOT / "src/tripwire/data/urgent_exemplars.json").read_text()))
    pushes = run_filter(flt, items, threshold)
    rng = random.Random(3)
    lo, hi = FJ_START.timestamp(), STUDY_END.timestamp() - 7 * 86400
    rows = []
    for p in pushes:
        assets = [a for a in p.assets if a in thresholds]
        hit = prices.moved(assets, p.t, thresholds)
        if hit is None:
            continue
        draws = []  # 20 random moments with the same assets: a stable baseline even for types with few pushes
        while len(draws) < RANDOM_DRAWS:
            r = prices.moved(assets, int(rng.uniform(lo, hi)), thresholds)
            if r is not None:
                draws.append(r)
        rand = {h: sum(d[h] for d in draws) / len(draws) for h in HORIZONS}
        rows.append({"t": p.t, "title": p.title, "type": p.type, "assets": assets, "hit": hit, "random": rand})
    by_group = {g: [e for e in events if e["group"] == g] for g in ("crypto", "nvda")}

    def caught(times: list[int], e: dict) -> bool:
        before = 3600 if e["reaction"] == "instant" else 86400
        i = bisect_left(times, e["onset"] - before)
        return i < len(times) and times[i] <= e["onset"] + min(e["reach"], 86400)

    out = {"periods": {}, "by_type": {}}
    end = STUDY_END.timestamp()
    for months in (3, 6, 12, 24):
        start = max(end - months * 30.44 * 86400, FJ_START.timestamp())
        ps = [r for r in rows if start <= r["t"] < end]
        prec = {h: round(sum(r["hit"][h] for r in ps) / len(ps), 3) if ps else 0.0 for h in HORIZONS}
        rand = {h: round(sum(r["random"][h] for r in ps) / len(ps), 3) if ps else 0.0 for h in HORIZONS}
        rec = {}
        for g in ("crypto", "nvda"):
            times = sorted(r["t"] for r in rows if g in groups_of(r["assets"]))
            fake = sorted(rng.uniform(start, end) for _ in times if start <= _ < end)
            evs = [e for e in by_group[g] if start <= e["onset"] < end]
            inst = [e for e in evs if e["reaction"] == "instant"]
            rec[g] = {"moves": len(evs), "caught": sum(caught(times, e) for e in evs),
                      "random_caught": sum(caught(fake, e) for e in evs),
                      "instant": len(inst), "instant_caught": sum(caught(times, e) for e in inst),
                      "instant_random": sum(caught(fake, e) for e in inst)}
        out["periods"][f"{months}m"] = {"from": datetime.fromtimestamp(start, UTC).strftime("%Y-%m-%d"),
                                        "pushes": len(ps),
                                        "per_month": round(len(ps) / ((end - start) / 86400 / 30.44), 1),
                                        "precision": prec, "random": rand, "recall": rec}
    types: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        types[r["type"]].append(r)
    for t, rs in types.items():
        out["by_type"][t] = {"pushes": len(rs), **{f"hit_{h}": round(sum(r["hit"][h] for r in rs) / len(rs), 2)
                                                  for h in HORIZONS},
                             **{f"random_{h}": round(sum(r["random"][h] for r in rs) / len(rs), 2) for h in HORIZONS}}
    out["rows"] = rows
    return out


def main() -> None:
    events = load_events()
    rows, stats = attribute_all(events)
    tables = {g: cause_table(rows, g) for g in ("crypto", "nvda")}
    known = known_cases(rows, events)
    bt = backtest(events)
    write_json(RESULTS / "impact-study.json", {"rows": rows, "stats": stats, "tables": tables, "known": known,
                                              "backtest": {k: v for k, v in bt.items() if k != "rows"}})
    write_json(RESULTS / "impact-pushes.json", bt["rows"])
    for g, t in tables.items():
        print(f"\n== {g}: cause, moves, mean%, median%, instant/drift, held/reverted, reach h, news before h")
        for r in t:
            print(f"{r['cause'][:44]:44} {r['moves']:4} {r['mean']:5} {r['median']:5}  {r['instant']}/{r['drift']}"
                  f"  {r['held']}/{r['reverted']}  {r['reach_h']}  {r['news_before_h']}")
    print("\n== known cases")
    for k in known:
        print(k["at"], k["case"][:34], k["event"], k["pct"], k["reaction"], k["outcome"], "|", k["cause"], "|",
              (k["title"] or "")[:70])
    print("\n== backtest: precision 4h/24h/7d (random), recall caught/moves (random), instant")
    for name, s_ in bt["periods"].items():
        r = s_["recall"]
        pr = " ".join(f"{h} {s_['precision'][h]:.0%} ({s_['random'][h]:.0%})" for h in HORIZONS)
        print(name, s_["from"], s_["pushes"], f"{s_['per_month']}/mo", pr,
              "| crypto", f"{r['crypto']['caught']}/{r['crypto']['moves']} ({r['crypto']['random_caught']})",
              f"inst {r['crypto']['instant_caught']}/{r['crypto']['instant']} ({r['crypto']['instant_random']})",
              "| nvda", f"{r['nvda']['caught']}/{r['nvda']['moves']} ({r['nvda']['random_caught']})",
              f"inst {r['nvda']['instant_caught']}/{r['nvda']['instant']} ({r['nvda']['instant_random']})")
    for t, v in sorted(bt["by_type"].items(), key=lambda kv: -kv[1]["pushes"]):
        print(f"  {t:24} {v['pushes']:4}  4h {v['hit_4h']:.0%} ({v['random_4h']:.0%})  24h {v['hit_24h']:.0%} "
              f"({v['random_24h']:.0%})  7d {v['hit_7d']:.0%} ({v['random_7d']:.0%})")


if __name__ == "__main__":
    main()
