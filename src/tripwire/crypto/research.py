"""The crypto urgency study: which news types really move BTC/ETH, and how often the filter would push.

`tripwire crypto-research analyze` matches every historical headline (history.py) with the 1-minute price
series, measures the move within 5 minutes, 1 hour and 24 hours, compares it with normal volatility at that
time and builds the tables of docs/CRYPTO_URGENT.md. `backtest` runs the production classifier and the urgent
gate over the same stream and counts the pushes per period.

Method (also in the docs):
  move_w   = price(T + w) / price(T) - 1, price(T) = close of the last full minute before the headline
  sigma_w  = 1.4826 * median |w-moves| over the days before T (5m: 7 days, every 5 min; 1h: 30 days, every
             15 min; 24h: 90 days, every hour), computed once per day
  z_w      = move_w / sigma_w; a "sharp move": |z| >= 5 within 5 minutes or 1 hour for BTC or ETH
  events   = headlines of one type about one entity within 12 hours count once (the first headline)
"""

from __future__ import annotations

import random
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .events import CryptoClassifier
from .history import HistoricalItem, MinuteSeries

WINDOWS = {"5m": 5, "1h": 60, "24h": 1440}
BASELINE = {"5m": (7, 5), "1h": (30, 15), "24h": (90, 60)}  # days back, sampling step in minutes
SHARP_Z = 5.0
EVENT_GAP = timedelta(hours=12)


@dataclass
class Measured:
    item: HistoricalItem
    type_id: str  # crypto event type or "none"
    score: int
    moves: dict[str, dict[str, float]] = field(default_factory=dict)  # coin -> window -> move %
    z: dict[str, dict[str, float]] = field(default_factory=dict)
    pre_z: dict[str, float] = field(default_factory=dict)  # the hour before the headline

    def sharp(self) -> bool:
        return any(abs(self.z.get(c, {}).get(w, 0.0)) >= SHARP_Z for c in self.z for w in ("5m", "1h"))

    def sharp_before(self) -> bool:
        return any(abs(v) >= SHARP_Z for v in self.pre_z.values())

    def max_abs(self, window: str, coin: str = "BTC") -> float | None:
        value = self.moves.get(coin, {}).get(window)
        return abs(value) if value is not None else None


class Volatility:
    """Robust sigma of w-minute moves before a given day (cached per coin, window and day)."""

    def __init__(self, series: MinuteSeries):
        self.series = series
        self._cache: dict[tuple[str, int], float] = {}

    def sigma(self, window: str, at: datetime) -> float | None:
        day = series_day = self.series.index(at) // 1440
        key = (window, series_day)
        if key in self._cache:
            return self._cache[key]
        days, step = BASELINE[window]
        w = WINDOWS[window]
        closes = self.series.closes
        end = day * 1440
        start = max(0, end - days * 1440)
        if end - start < (days * 1440) // 2:
            self._cache[key] = None
            return None
        moves = [abs(closes[i + w] / closes[i] - 1) for i in range(start, end - w, step) if closes[i] > 0]
        sigma = 1.4826 * statistics.median(moves) * 100 if moves else None
        self._cache[key] = sigma
        return sigma


def measure(item: HistoricalItem, series: dict[str, MinuteSeries], vol: dict[str, Volatility],
            windows: tuple[str, ...]) -> tuple[dict, dict, dict]:
    moves: dict[str, dict[str, float]] = {}
    zs: dict[str, dict[str, float]] = {}
    pre: dict[str, float] = {}
    for coin, s in series.items():
        start = s.price_before(item.at)
        if not start:
            continue
        for window in windows:
            end = s.price_before(item.at + timedelta(minutes=WINDOWS[window]))
            sigma = vol[coin].sigma(window, item.at)
            if not end or not sigma:
                continue
            move = (end / start - 1) * 100
            moves.setdefault(coin, {})[window] = move
            zs.setdefault(coin, {})[window] = move / sigma
        if "1h" in windows:
            before = s.price_before(item.at - timedelta(hours=1))
            sigma = vol[coin].sigma("1h", item.at)
            if before and sigma:
                pre[coin] = ((start / before - 1) * 100) / sigma
    return moves, zs, pre


def day_start(item: HistoricalItem) -> HistoricalItem:
    """Day-precision items (hacks) are measured over the 24 hours from the start of their UTC day."""
    at = item.at.replace(hour=0, minute=0, second=0, microsecond=0)
    return HistoricalItem(at, item.title, item.source, item.precision, item.url, item.meta, item.official)


def classify_all(items: list[HistoricalItem], classifier: CryptoClassifier, coins: list[str]):
    out = []
    for item in items:
        signal = classifier.classify(item.title, coins, official=item.official)
        out.append((item, signal))
    return out


def first_of_events(rows: list[Measured], classifier: CryptoClassifier, coins: list[str]) -> list[Measured]:
    """Keep the first headline of each event (same type and entity, or same type within EVENT_GAP)."""
    last: dict[str, datetime] = {}
    kept = []
    for row in sorted(rows, key=lambda r: r.item.at):
        signal = classifier.classify(row.item.title, coins, official=row.item.official)
        entity = signal.entity if signal else ""
        key = f"{row.type_id}:{entity or row.item.title[:30].lower()}" if row.type_id != "none" else row.item.title
        if key in last and row.item.at - last[key] < EVENT_GAP:
            continue
        last[key] = row.item.at
        kept.append(row)
    return kept


def analyze(items: list[HistoricalItem], series: dict[str, MinuteSeries], classifier: CryptoClassifier,
            coins: list[str], *, random_samples: int = 3000, seed: int = 1) -> dict:
    vol = {c: Volatility(s) for c, s in series.items()}
    end = min(s.end for s in series.values()) - timedelta(days=1)
    rows: list[Measured] = []
    for item, signal in classify_all(items, classifier, coins):
        if item.at >= end or item.precision == "month":
            continue
        # Weak mentions (below «важливо») are not events of the type: they go with the rest.
        type_id = signal.type.id if signal and signal.score >= classifier.important_threshold else "none"
        if item.precision == "day":
            moves, zs, pre = measure(day_start(item), series, vol, ("24h",))
        else:
            moves, zs, pre = measure(item, series, vol, tuple(WINDOWS))
        if moves:
            rows.append(Measured(item, type_id, signal.score if signal else 0, moves, zs, pre))
    rows = first_of_events(rows, classifier, coins)

    rng = random.Random(seed)
    start = max(s.end for s in series.values()) - timedelta(days=365 * 5)
    span = int((end - start).total_seconds() // 60)
    baseline = []
    for _ in range(random_samples):
        at = start + timedelta(minutes=rng.randrange(span))
        moves, zs, pre = measure(HistoricalItem(at, "random", "random"), series, vol, tuple(WINDOWS))
        if moves:
            baseline.append(Measured(HistoricalItem(at, "random", "random"), "random", 0, moves, zs, pre))
    return {"rows": rows, "baseline": baseline}


@dataclass
class TypeStats:
    key: str
    events: int
    mean_5m: float | None
    median_5m: float | None
    mean_1h: float | None
    median_1h: float | None
    mean_24h: float | None
    median_24h: float | None
    sharp_share: float | None  # |z| >= 5 within 5m/1h (minute-precision events only)
    sharp_before_share: float | None
    big_1h_share: float | None  # |BTC move| >= 2 % within 1 hour
    eth_median_1h: float | None


def _stat(values: list[float], fn) -> float | None:
    return fn(values) if values else None


def summarize(rows: list[Measured], key: str) -> TypeStats:
    def col(window: str, coin: str = "BTC") -> list[float]:
        return [v for r in rows if (v := r.max_abs(window, coin)) is not None]

    intraday = [r for r in rows if r.item.precision == "minute"]
    m5, h1, d1, e1 = col("5m"), col("1h"), col("24h"), col("1h", "ETH")
    return TypeStats(
        key=key, events=len(rows),
        mean_5m=_stat(m5, statistics.fmean), median_5m=_stat(m5, statistics.median),
        mean_1h=_stat(h1, statistics.fmean), median_1h=_stat(h1, statistics.median),
        mean_24h=_stat(d1, statistics.fmean), median_24h=_stat(d1, statistics.median),
        sharp_share=(sum(r.sharp() for r in intraday) / len(intraday)) if intraday else None,
        sharp_before_share=(sum(r.sharp_before() for r in intraday) / len(intraday)) if intraday else None,
        big_1h_share=(sum(v >= 2.0 for v in h1) / len(h1)) if h1 else None,
        eth_median_1h=_stat(e1, statistics.median),
    )


def tables(result: dict, threshold: int = 80) -> dict[str, list[TypeStats]]:
    rows, baseline = result["rows"], result["baseline"]
    by_type: dict[str, list[Measured]] = defaultdict(list)
    by_source: dict[str, list[Measured]] = defaultdict(list)
    by_type_source: dict[str, list[Measured]] = defaultdict(list)
    for r in rows:
        by_type[r.type_id].append(r)
        by_source[r.item.source].append(r)
        by_type_source[f"{r.type_id} · {r.item.source}"].append(r)
    types = sorted((summarize(v, k) for k, v in by_type.items()), key=lambda s: -(s.sharp_share or 0))
    types.append(summarize(baseline, "random (фон)"))
    candidates = [r for r in rows if r.type_id != "none" and r.score >= threshold]
    others = [r for r in rows if r.type_id != "none" and r.score < threshold]
    return {
        "types": types,
        "sources": [summarize(v, k) for k, v in sorted(by_source.items())],
        "filter": [summarize(candidates, f"кандидати в термінові (≥ {threshold})"),
                   summarize(others, f"криптоподії нижче порогу (< {threshold})"),
                   summarize([r for r in rows if r.type_id == "none"], "решта новин"),
                   summarize(baseline, "random (фон)")],
        "type_source": sorted((summarize(v, k) for k, v in by_type_source.items() if len(v) >= 3),
                              key=lambda s: s.key),
    }


def _pct(v: float | None, digits: int = 2) -> str:
    return "—" if v is None else f"{v:.{digits}f}%"


def _share(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:.0f}%"


def markdown(stats: list[TypeStats], labels: dict[str, str] | None = None) -> str:
    labels = labels or {}
    head = ("| Тип події | Подій | 5 хв: сер. / мед. | 1 год: сер. / мед. | 24 год: сер. / мед. | "
            "Різкий рух (\\|z\\| ≥ 5 за 5 хв/1 год) | Рух уже до заголовка | BTC ≥ 2% за 1 год | ETH 1 год мед. |")
    lines = [head, "|" + "---|" * 9]
    for s in stats:
        name = labels.get(s.key, s.key)
        lines.append(
            f"| {name} | {s.events} | {_pct(s.mean_5m)} / {_pct(s.median_5m)} | {_pct(s.mean_1h)} / "
            f"{_pct(s.median_1h)} | {_pct(s.mean_24h)} / {_pct(s.median_24h)} | {_share(s.sharp_share)} | "
            f"{_share(s.sharp_before_share)} | {_share(s.big_1h_share)} | {_pct(s.eth_median_1h)} |"
        )
    return "\n".join(lines)


# --- backtest ---------------------------------------------------------------------------------------


@dataclass
class Push:
    at: datetime
    title: str
    type_id: str
    score: int
    source: str
    merged: int = 0
    btc_1h: float | None = None
    eth_1h: float | None = None
    btc_before: float | None = None  # the hour before the headline
    btc_24h: float | None = None
    sharp: bool | None = None


def backtest(items: list[HistoricalItem], classifier: CryptoClassifier, *, coins: list[str], threshold: int,
             daily_limit: int, min_interval: timedelta, merge_window: timedelta,
             series: dict[str, MinuteSeries] | None = None) -> tuple[list[Push], int, int]:
    """Pushes the filter would have sent, plus (candidates, limited) counts. Same rules as the bot's gate."""
    from ..pipeline.dedup import similarity
    from ..pipeline.gate import _same_entity
    from ..pipeline.normalize import title_tokens

    pushes: list[Push] = []
    sent: list[tuple[Push, str, frozenset[str], list[str]]] = []
    candidates = limited = 0
    vol = {c: Volatility(s) for c, s in (series or {}).items()}
    for item in sorted(items, key=lambda i: i.at):
        signal = classifier.classify(item.title, coins, official=item.official)
        if signal is None or not signal.can_be_urgent(threshold):
            continue
        candidates += 1
        tokens = title_tokens(item.title)
        merged = False
        for push, key, toks, push_coins in reversed(sent):
            if item.at - push.at > merge_window:
                continue
            if _same_entity(key, signal.key):
                push.merged += 1
                merged = True
                break
            if push.type_id != signal.type.id:
                continue
            if (
                    set(push_coins) & set(signal.coins) and similarity(tokens, toks) >= 0.3):
                push.merged += 1
                merged = True
                break
        if merged:
            continue
        if any(_same_entity(key, signal.key) and item.at - p.at < timedelta(days=14) for p, key, *_ in sent):
            limited += 1
            continue
        day = [p for p, *_ in sent if item.at - p.at < timedelta(hours=24)]
        if len(day) >= daily_limit or (sent and item.at - sent[-1][0].at < min_interval):
            limited += 1
            continue
        push = Push(item.at, item.title, signal.type.id, signal.score, item.source)
        if series and item.precision == "minute":
            moves, zs, _ = measure(item, series, vol, ("5m", "1h", "24h"))
            push.btc_1h = moves.get("BTC", {}).get("1h")
            push.btc_24h = moves.get("BTC", {}).get("24h")
            btc = series.get("BTC")
            if btc is not None:
                now_price, before = btc.price_before(item.at), btc.price_before(item.at - timedelta(hours=1))
                if now_price and before:
                    push.btc_before = (now_price / before - 1) * 100
            push.eth_1h = moves.get("ETH", {}).get("1h")
            push.sharp = any(abs(zs.get(c, {}).get(w, 0.0)) >= SHARP_Z for c in zs for w in ("5m", "1h"))
        sent.append((push, signal.key, tokens, signal.coins))
        pushes.append(push)
    return pushes, candidates, limited


def month_candidates(items: list[HistoricalItem], classifier: CryptoClassifier, coins: list[str],
                     threshold: int) -> dict[str, list[str]]:
    """Month-precision stream (Cointelegraph): distinct urgent-eligible events per month (before the limits)."""
    out: dict[str, dict[str, str]] = defaultdict(dict)
    for item in items:
        signal = classifier.classify(item.title, coins, official=item.official)
        if signal is None or not signal.can_be_urgent(threshold):
            continue
        month = item.at.strftime("%Y-%m")
        key = signal.key if not signal.key.endswith(":-") else f"{signal.type.id}:{item.title[:25]}"
        out[month].setdefault(key, item.title)
    return {m: list(v.values()) for m, v in sorted(out.items())}


def load_series(root: Path, coins: list[str]) -> dict[str, MinuteSeries]:
    return {c: MinuteSeries.load(root / f"{c}USDT-1m.f32", f"{c}USDT") for c in coins
            if (root / f"{c}USDT-1m.f32").exists()}


def utc(y: int, m: int, d: int) -> datetime:
    return datetime(y, m, d, tzinfo=timezone.utc)
