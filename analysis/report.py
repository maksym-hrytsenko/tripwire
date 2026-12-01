"""Summary tables of the study for docs/URGENT_STUDY.md (results/report.md).

    python -m analysis.report
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from datetime import datetime

from . import causes, news
from .common import FJ_START, RESULTS, STUDY_END, UTC

FINE_TO_CAUSE = {
    "tariff_shock": "tariffs_trade", "central_bank_decision": "central_bank", "central_bank_emergency": "central_bank",
    "fed_independence": "central_bank", "war_major": "war_geopolitics", "war_escalation": "war_geopolitics",
    "macro_data": "macro_data", "macro_shock": "macro_data", "leadership_change": "leadership",
    "export_controls": "export_controls_china", "earnings_results": "earnings_company", "company_deal": "earnings_company",
    "adoption": "earnings_company", "large_transfer": "earnings_company", "exchange_hack": "hacks_exchanges",
    "exchange_failure": "hacks_exchanges", "stablecoin_depeg": "hacks_exchanges", "crypto_policy": "crypto_policy",
    "etf_decision": "crypto_policy", "enforcement": "regulation", "ai_sector_shock": "ai_sector",
}
EXTRA_LABELS = {"crypto_policy": "державна політика щодо крипти"}


def cause_of(row: dict) -> str | None:
    cat = row.get("category")
    if cat is None or row["confidence"] == "none":
        return None
    if cat.startswith("other:"):
        return cat.split(":", 1)[1]
    return FINE_TO_CAUSE.get(cat, cat)


def label(cat: str | None) -> str:
    return causes.label(cat) if cat in causes.CATEGORIES else EXTRA_LABELS.get(cat, cat or "без явної новини")


def fmt_minutes(values: list[float]) -> str:
    return f"{statistics.median(values):+.0f}" if values else "—"


def cause_table(rows: list[dict], group: str) -> list[str]:
    by: dict[str | None, list[dict]] = defaultdict(list)
    for r in rows:
        if r["group"] == group:
            by[cause_of(r)].append(r)
    out = ["| Тип причини | Подій | Середній \\|рух\\|, % | Медіанний \\|рух\\|, % | ↑ / ↓ | Новина відносно початку руху, хв (медіана) | Від початку до піку, хв (медіана) |",
           "|---|---|---|---|---|---|---|"]
    for cat, rs in sorted(by.items(), key=lambda kv: (kv[0] is None, -len(kv[1]))):
        moves = [abs(r["pct"]) for r in rs]
        up = sum(r["direction"] == "up" for r in rs)
        lags = [r["cause"]["lag_min"] for r in rs if r.get("cause") and r["cause"].get("lag_min") is not None]
        to_peak = [(r["peak"] - r["onset"]) / 60 for r in rs if r.get("peak")]
        out.append(f"| {label(cat)} | {len(rs)} | {statistics.mean(moves):.2f} | {statistics.median(moves):.2f} | "
                   f"{up} / {len(rs) - up} | {fmt_minutes(lags)} | {fmt_minutes(to_peak)} |")
    return out


def lift_table(stats: dict, group: str, top: int = 14) -> list[str]:
    lift = stats[group]["lift"]
    out = ["| Тип заголовка (правило бота або загальна категорія) | Біля різких рухів | У плацебо-моменти | Підйом |",
           "|---|---|---|---|"]
    rows = sorted(lift.items(), key=lambda kv: -kv[1]["lift"])
    for cat, v in rows[:top]:
        if v["moves"] == 0:
            continue
        out.append(f"| {cat} | {v['moves']:.1%} | {v['random']:.1%} | ×{v['lift']:.1f} |")
    return out


def counts(moves: list[dict]) -> list[str]:
    end = STUDY_END.timestamp()
    out = ["| Період | BTC/ETH \\|z\\| ≥ 6 | BTC/ETH \\|z\\| ≥ 8 | BTC/ETH \\|z\\| ≥ 10 | NVDA \\|z\\| ≥ 5 | NVDA \\|z\\| ≥ 6 | NVDA \\|z\\| ≥ 8 |",
           "|---|---|---|---|---|---|---|"]
    for months in (3, 6, 12, 24):
        start = end - months * 30.44 * 86400
        sub = [e for e in moves if start <= e["onset"] < end]

        def n(group: str, z: float) -> int:
            return sum(1 for e in sub if e["group"] == group and e["strength"] >= z)

        out.append(f"| {months} міс. | {n('crypto', 6)} | {n('crypto', 8)} | {n('crypto', 10)} | {n('nvda', 5)} | "
                   f"{n('nvda', 6)} | {n('nvda', 8)} |")
    return out


def examples(rows: list[dict], group: str, top: int = 15) -> list[str]:
    out = ["| Початок (UTC) | Актив | Рух, % | \\|z\\| | Причина | Заголовок | Джерело, затримка |", "|---|---|---|---|---|---|---|"]
    for r in sorted((r for r in rows if r["group"] == group), key=lambda r: -r["strength"])[:top]:
        c = r.get("cause") or {}
        title = (c.get("title") or "—").replace("|", "/")[:110]
        src = f"{c.get('source', '')} {c.get('lag_min', '')}".strip() if c else "—"
        out.append(f"| {r['onset_utc']} | {r['lead_asset']} | {r['pct']:+.1f} | {r['strength']:.0f} | "
                   f"{label(cause_of(r))} ({r['confidence']}) | {title} | {src} |")
    return out


def nvda_focus(rows: list[dict]) -> list[str]:
    keep = {"leadership", "war_geopolitics", "export_controls_china", "tariffs_trade", "ai_sector"}
    out = ["| Початок (UTC) | Рух NVDA, % | QQQ z | Тип | Заголовок |", "|---|---|---|---|---|"]
    for r in sorted((r for r in rows if r["group"] == "nvda" and cause_of(r) in keep), key=lambda r: r["onset"]):
        c = r.get("cause") or {}
        qqq = f"{r['market_z']:+.0f}" if r.get("market_z") is not None else "—"
        out.append(f"| {r['onset_utc']} | {r['pct']:+.1f} | {qqq} | {label(cause_of(r))} | "
                   f"{(c.get('title') or '').replace('|', '/')[:110]} |")
    return out


def backtest_tables(bt: dict) -> list[str]:
    out = ["| Період | Від | Сповіщень | На місяць | Точність | Випадково | Повнота BTC/ETH (усі / з причиною) | Повнота NVDA (усі / з причиною) |",
           "|---|---|---|---|---|---|---|---|"]
    for name, s in bt["periods"].items():
        r = s["recall"]
        out.append(f"| {name.replace('m', ' міс.')} | {s['from']} | {s['pushes']} | {s['per_month']} | {s['precision']:.0%} | "
                   f"{s['random_precision']:.0%} | {r['crypto']['caught']}/{r['crypto']['moves']} · "
                   f"{r['crypto']['explained_caught']}/{r['crypto']['explained']} | {r['nvda']['caught']}/{r['nvda']['moves']} · "
                   f"{r['nvda']['explained_caught']}/{r['nvda']['explained']} |")
    o = bt["out_of_sample"]
    r = o["recall"]
    out.append(f"| поза вибіркою | 2025-12-01 | {o['pushes']} | {o['per_month']} | {o['precision']:.0%} | "
               f"{o['random_precision']:.0%} | {r['crypto']['caught']}/{r['crypto']['moves']} · "
               f"{r['crypto']['explained_caught']}/{r['crypto']['explained']} | {r['nvda']['caught']}/{r['nvda']['moves']} · "
               f"{r['nvda']['explained_caught']}/{r['nvda']['explained']} |")
    out += ["", "| Тип | Сповіщень (21 міс.) | Збіглися з різким рухом |", "|---|---|---|"]
    for t, v in sorted(bt["periods"]["24m"]["by_type"].items(), key=lambda kv: -kv[1]["pushes"]):
        out.append(f"| {t} | {v['pushes']} | {v['hits']} ({v['hits'] / v['pushes']:.0%}) |")
    return out


def coverage() -> list[str]:
    names = {"fj": "Telegram @financialjuice", "wu": "Telegram @wublockchainenglish", "reddit": "Reddit r/CryptoCurrency (новини)",
             "fed": "ФРС (пресрелізи)", "r/Bitcoin": "Reddit r/Bitcoin (вікна навколо рухів)",
             "r/NVDA_Stock": "Reddit r/NVDA_Stock (вікна навколо рухів)", "r/stocks": "Reddit r/stocks (вікна)"}
    out = ["| Джерело | Заголовків | З | По |", "|---|---|---|---|"]
    for src, (n, first, last) in sorted(news.coverage().items(), key=lambda kv: -kv[1][0]):
        out.append(f"| {names.get(src, src)} | {n} | {datetime.fromtimestamp(first, UTC):%Y-%m-%d} | "
                   f"{datetime.fromtimestamp(last, UTC):%Y-%m-%d} |")
    return out


def main() -> None:
    rows = json.loads((RESULTS / "attribution.json").read_text())
    stats = json.loads((RESULTS / "attribution-stats.json").read_text())
    moves = json.loads((RESULTS / "moves.json").read_text())["events"]
    thresholds = json.loads((RESULTS / "thresholds.json").read_text())
    bt = json.loads((RESULTS / "backtest.json").read_text())
    fj_rows = [r for r in rows if r["onset"] >= FJ_START.timestamp()]
    md = ["## Дані", ""] + coverage()
    md += ["", "## Пороги", "", "| Група | \\|z\\| ≥ | Подій за 24 міс. | На місяць | 15 хв | 1 год | 1 день |", "|---|---|---|---|---|---|---|"]
    md += [f"| {t['group']} | {t['z']} | {t['events']} | {t['per_month']} | {t['15m']} | {t['1h']} | {t['1d']} |" for t in thresholds]
    md += ["", "## Кількість різких рухів за періодами", ""] + counts(moves)
    for group in ("crypto", "nvda"):
        st = stats[group]
        sub = [r for r in fj_rows if r["group"] == group]
        conf = defaultdict(int)
        for r in sub:
            conf[r["confidence"]] += 1
        md += ["", f"## Причини: {group}", "",
               f"Рухів з |z| ≥ 6 від {FJ_START:%d.%m.%Y}: {len(sub)}; причина сильна {conf['strong']}, слабка {conf['weak']}, "
               f"вручну {conf['manual']}, без явної новини {conf['none']}. Плацебо-моменти: сильна «причина» знайшлася б у "
               f"{st['random_strong']:.0%}, будь-яка в {st['random_any']:.0%}.", ""]
        md += cause_table(sub, group)
        md += ["", "Підйом (наскільки частіше тип стоїть поруч із рухом, ніж у плацебо-момент):", ""] + lift_table(stats, group)
        md += ["", "Найсильніші рухи:", ""] + examples(sub, group)
    md += ["", "## NVDA: керівництво, війна, експортні обмеження, політика США щодо Китаю", ""] + nvda_focus(rows)
    md += ["", "## Бектест фільтра", ""] + backtest_tables(bt)
    (RESULTS / "report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))


if __name__ == "__main__":
    main()
