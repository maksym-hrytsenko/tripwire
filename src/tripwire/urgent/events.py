"""Level 1 of the urgent filter: rules and keywords for events that move the watched assets (data/urgent.toml).

The event types, their base scores and the `urgent` flag come from the reverse study of sharp moves
(analysis/, docs/URGENT_STUDY.md). A type has a scope that says which watched assets it can move:

- market: every watched asset (tariffs, central banks, macro data, war);
- crypto: crypto assets only, and the text must be about crypto (hacks, exchange failures, depegs, policy);
- company: only assets named in the text (leadership, results, company deals);
- sector: assets named in the text or whose sector words appear (export controls on chips -> NVDA).
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

_AMOUNT_RE = re.compile(
    r"\$\s?(\d[\d,]*(?:\.\d+)?)\s?(k|thousand|m|mn|million|b|bn|billion|t|tn|trillion)?(?![\w])", re.I)
_SCALE = {"k": 1e3, "thousand": 1e3, "m": 1e6, "mn": 1e6, "million": 1e6, "b": 1e9, "bn": 1e9, "billion": 1e9,
          "t": 1e12, "tn": 1e12, "trillion": 1e12}
# Who the event is about, most specific first: a company or exchange, then a country, then an institution,
# then a person (Trump announcing tariffs on Canada is about Canada). Same type + entity = same event.
_ENTITY_TIERS = tuple(re.compile(rf"(?<![\w])({p})(?![\w])", re.I) for p in (
    r"binance|coinbase|kraken|bybit|okx|ftx|bitfinex|kucoin|huobi|htx|gemini|upbit|bithumb|bitget|hyperliquid|"
    r"crypto\.com|celsius|tether|usdt|usdc|circle|ethena|mt\.? ?gox|blackrock|grayscale|microstrategy|strategy|"
    r"nvidia|jensen huang|huang|tsmc|amd|openai|deepseek",
    r"china|chinese|canada|canadian|mexico|mexican|eu|european union|japan|india|iran|israel|russia|ukraine|taiwan|"
    r"venezuela|el salvador",
    r"sec|cftc|doj|fed|federal reserve|fomc|ecb|boj|bank of japan|pboc",
    r"trump|powell",
))
_ENTITY_ALIASES = {"chinese": "china", "european union": "eu", "federal reserve": "fed", "fomc": "fed",
                   "bank of japan": "boj", "jensen huang": "nvidia", "huang": "nvidia", "usdt": "tether",
                   "canadian": "canada", "mexican": "mexico"}


def entity_of(text: str) -> str:
    for tier in _ENTITY_TIERS:
        m = tier.search(text)
        if m:
            name = m.group(1).lower()
            return _ENTITY_ALIASES.get(name, name).replace(" ", "")
    return ""


SCOPES = ("market", "crypto", "company", "sector")
# "Fed's Musalem: ...", "Mexico's President Sheinbaum: ..." - a quote, not a decision
_SPEAKER = re.compile(
    r"^(?:[A-Z][\w.'’&-]*(?: [A-Z][\w.'’&-]*){0,5}"  # "Bessent:", "Kevin Hassett:", "WH Sr. Adviser Hassett:"
    r"|[\w .&-]{1,30}['’]s [\w .'’&-]{1,35}"  # "Fed's Musalem:", "Mexico's President Sheinbaum:"
    r"|[\w .&-]{0,40}\b(?:spokes\w+|minister|ministry|governor|official|advis[eo]r|chief|ceo|president|chair\w*|"
    r"secretary|analysts?|economists?|strategists?)\b[\w .'’&-]{0,20}):\s")
# a document or an outlet before the colon is not a speaker: "Presidential Proclamation: ...", "WSJ: ..."
_NOT_SPEAKER = re.compile(r"proclamation|statement|fact sheet|executive order|press release|chart|exclusive|update|"
                          r"report|reuters|bloomberg|wsj|ft|cnbc|axios|nyt|politico|semafor|the information|cnn|"
                          r"white house|federal reserve|fomc|nvidia|binance", re.I)
_BREAKING_PREFIX = re.compile(r"^\W*(breaking|just in|flash|urgent|alert)\W*:?\s*", re.I)


def compile_patterns(patterns: list[str]) -> tuple[re.Pattern[str], ...]:
    """Whole-word patterns; a pattern that is a single symbol (like "\\?") is matched anywhere."""
    return tuple(re.compile(p if re.fullmatch(r"\\?\W", p) else rf"(?<![\w$]){p}(?![\w])", re.IGNORECASE)
                 for p in patterns)


@dataclass(frozen=True)
class TypeHistory:
    """What the reverse study measured for a type (docs/URGENT_STUDY.md)."""

    moves: int = 0  # sharp moves explained by this type
    median_move: float = 0.0  # median |move| of the lead asset, %
    period: str = ""


@dataclass(frozen=True)
class EventType:
    id: str
    label_uk: str
    base: int
    urgent: bool
    scope: str
    patterns: tuple[re.Pattern[str], ...]
    exclude: tuple[re.Pattern[str], ...] = ()  # words that rule this type out
    amount: bool = False  # the $ amount raises the score (hacks, sales)
    minor: bool = False  # without a major player the event does not move the market
    history: TypeHistory = TypeHistory()
    standalone: bool = False  # crypto scope: the patterns alone make it about crypto, no crypto word needed
    warning: bool = False  # the event is a warning itself: "urges", "fears", "potential" take no points off
    subject: str = ""  # one story for the whole market: its fixed entity for merging, whoever is named
    why: str = ""  # what the study found for this type, in one sentence (the "why urgent" line)


@dataclass(frozen=True)
class WatchedAsset:
    symbol: str
    kind: str  # crypto | stock
    name: str
    aliases: tuple[re.Pattern[str], ...]
    sector: tuple[re.Pattern[str], ...] = ()
    provider: str = "yahoo"
    ticker: str = ""  # the provider's symbol: BTCUSDT for Binance, NVDA for Yahoo

    def named_in(self, text: str) -> bool:
        return any(p.search(text) for p in self.aliases)

    def sector_in(self, text: str) -> bool:
        return any(p.search(text) for p in self.sector)


@dataclass
class EventSignal:
    type: EventType
    score: int
    assets: list[str]
    amount_usd: float = 0.0
    entity: str = ""
    reasons: list[str] = field(default_factory=list)
    similarity: float = 0.0  # level 2: cosine similarity to the nearest headline that moved prices
    exemplar: str = ""  # that headline
    surprise: str = ""  # macro_surprise: "US CPI YOY: 3.6% проти прогнозу 3.0% (…)"

    def can_be_urgent(self, threshold: int) -> bool:
        """Urgent only for types that moved prices in the study, above the threshold, for a watched asset."""
        return self.type.urgent and self.score >= threshold and bool(self.assets)

    @property
    def event_type(self) -> str:
        return f"urgent:{self.type.id}"

    @property
    def key(self) -> str:
        """Same key = same event (for deduplication across sources)."""
        return f"{self.type.id}:{self.entity or '-'}"


class EventClassifier:
    def __init__(self, data: dict[str, Any]):
        self.scoring = {k: int(v) for k, v in data.get("scoring", {}).items()}
        mods = data.get("modifiers", {})
        self.surprise = compile_patterns(mods.get("surprise", []))
        self.breaking = compile_patterns(mods.get("breaking", []))
        self.speculation = compile_patterns(mods.get("speculation", []))
        self.followup = compile_patterns(mods.get("followup", []))
        self.followup_crypto = compile_patterns(mods.get("followup_crypto", []))
        self.report = compile_patterns(mods.get("report", []))
        self.partial = compile_patterns(mods.get("partial", []))
        self.opinion = tuple(re.compile(rf"(?<![\w]){p}", re.IGNORECASE) for p in mods.get("opinion", []))
        self.commentary = int(mods.get("commentary", 0))
        principals = "|".join(mods.get("principals", [])) or "(?!)"
        self._principal = re.compile(rf"^({principals})\s*:", re.IGNORECASE)
        context = data.get("context", {})
        self.crypto_context = compile_patterns(context.get("crypto", []))
        self.crypto_market = compile_patterns(context.get("crypto_market", []))
        self.major = compile_patterns(context.get("major", []))
        self.known_assets: dict[str, WatchedAsset] = {
            sym.upper(): self._asset(sym, spec) for sym, spec in data.get("assets", {}).items()}
        self.types: dict[str, EventType] = {}
        for type_id, spec in data.get("types", {}).items():
            scope = spec.get("scope", "market")
            if scope not in SCOPES:
                raise ValueError(f"types.{type_id}: unknown scope {scope!r}")
            h = spec.get("history", {})
            self.types[type_id] = EventType(
                id=type_id, label_uk=spec.get("label_uk", type_id), base=int(spec["base"]),
                urgent=bool(spec.get("urgent", False)), scope=scope,
                patterns=compile_patterns(spec.get("patterns", [])),
                amount=bool(spec.get("amount", False)), minor=bool(spec.get("minor", False)),
                exclude=compile_patterns(spec.get("exclude", [])), why=str(spec.get("why", "")),
                standalone=bool(spec.get("standalone", False)), warning=bool(spec.get("warning", False)),
                subject=str(spec.get("subject", "")),
                history=TypeHistory(int(h.get("moves", 0)), float(h.get("median_move", 0.0)), str(h.get("period", ""))),
            )
        self.important_threshold = self.scoring.get("important_threshold", 45)

    @staticmethod
    def _asset(symbol: str, spec: dict[str, Any]) -> WatchedAsset:
        kind = spec.get("kind", "stock")
        return WatchedAsset(
            symbol=symbol.upper(), kind=kind, name=spec.get("name", symbol),
            aliases=compile_patterns(spec.get("aliases", [re.escape(symbol.lower())])),
            sector=compile_patterns(spec.get("sector", [])),
            provider=spec.get("provider", "binance" if kind == "crypto" else "yahoo"),
            ticker=spec.get("ticker", f"{symbol.upper()}USDT" if kind == "crypto" else symbol.upper()))

    @classmethod
    def load(cls, path: Path | None = None) -> "EventClassifier":
        if path is None:
            text = resources.files("tripwire.data").joinpath("urgent.toml").read_text(encoding="utf-8")
            return cls(tomllib.loads(text))
        with path.open("rb") as fh:
            return cls(tomllib.load(fh))

    def asset(self, symbol: str, kind: str | None = None) -> WatchedAsset:
        """A watched asset: a known one from urgent.toml, or a ticker matched by its symbol only."""
        symbol = symbol.upper()
        known = self.known_assets.get(symbol)
        if known is not None and (kind is None or known.kind == kind):
            return known
        return self._asset(symbol, {"kind": kind or "stock"})

    def assets(self, specs: list[str]) -> list[WatchedAsset]:
        """Preferences keep assets as "BTC" or "SOL:crypto" (the kind for unknown tickers)."""
        out = []
        for spec in specs:
            symbol, _, kind = spec.partition(":")
            out.append(self.asset(symbol, kind or None))
        return out

    @staticmethod
    def amount(text: str) -> float:
        best = 0.0
        for number, unit in _AMOUNT_RE.findall(text):
            try:
                value = float(number.replace(",", ""))
            except ValueError:
                continue
            best = max(best, value * _SCALE.get((unit or "").lower(), 1.0))
        return best

    def is_crypto(self, text: str) -> bool:
        return any(p.search(text) for p in self.crypto_context)

    def affected(self, etype: EventType, text: str, watched: list[WatchedAsset]) -> list[str]:
        """Which watched assets this event can move."""
        if etype.scope == "market":
            return [a.symbol for a in watched]
        if etype.scope == "crypto":
            # a big crypto event moves the whole crypto market, the named coin first
            named = [a.symbol for a in watched if a.kind == "crypto" and a.named_in(text)]
            if named:
                return named + [a.symbol for a in watched if a.kind == "crypto" and a.symbol not in named]
            # a crypto event without a watched coin's name hits the whole crypto market,
            # unless it is about another coin
            watched_symbols = {w.symbol for w in watched}
            other = any(a.named_in(text) for s, a in self.known_assets.items()
                        if a.kind == "crypto" and s not in watched_symbols)
            if other and not any(p.search(text) for p in self.crypto_market):
                return []
            return [a.symbol for a in watched if a.kind == "crypto"]
        if etype.scope == "sector":
            return [a.symbol for a in watched if a.named_in(text) or a.sector_in(text)]
        return [a.symbol for a in watched if a.named_in(text)]

    def classify(self, text: str, watched: list[WatchedAsset], *, official: bool = False) -> EventSignal | None:
        """The strongest event type in `text` that can move a watched asset, scored; None otherwise."""
        if not watched:
            return None
        crypto = self.is_crypto(text)
        best: tuple[int, EventType, str, list[str]] | None = None
        for t in self.types.values():
            if t.scope == "crypto" and not crypto and not t.standalone:
                continue
            if any(p.search(text) for p in t.exclude):
                continue
            hit = next((m.group(0) for p in t.patterns if (m := p.search(text))), None)
            if hit is None:
                continue
            assets = self.affected(t, text, watched)
            if not assets:
                continue
            if best is None or t.base > best[0]:
                best = (t.base, t, hit, assets)
        if best is None:
            return None
        _, etype, hit, assets = best
        reasons = [f"{etype.id} «{hit[:40]}» +{etype.base}"]
        score = etype.base
        amount = self.amount(text)
        s = self.scoring
        if etype.amount:
            if amount >= 1e9:
                score += s.get("amount_1b", 15)
                reasons.append(f"${amount / 1e9:.1f}B")
            elif amount >= 3e8:
                score += s.get("amount_300m", 10)
                reasons.append(f"${amount / 1e6:.0f}M")
            elif amount >= 1e8:
                score += s.get("amount_100m", 5)
                reasons.append(f"${amount / 1e6:.0f}M")
        # yearly hack reports, a fiat rail or one token paused, "after the hack": crypto news only
        crypto_only = {"report", "partial", "followup_crypto"}
        for name, patterns, default, label in (
            ("surprise", self.surprise, 10, "surprise"),
            ("breaking", self.breaking, 5, ""),
            ("speculation", self.speculation, -20, "speculation"),
            ("followup", self.followup, -20, "follow-up"),
            ("followup_crypto", self.followup_crypto, -20, "follow-up"),
            ("report", self.report, -30, "summary report"),
            ("partial", self.partial, -30, "partial or temporary"),
        ):
            if name in crypto_only and etype.scope != "crypto":
                continue
            if name == "speculation" and etype.warning:
                continue
            if name == "speculation" and etype.amount and amount >= 1e9 and any(p.search(text) for p in self.major):
                continue  # "possible $1.5B Binance hack": first reports of a huge hack are hedged, still urgent
            if any(p.search(text) for p in patterns):
                score += s.get(name.removesuffix("_crypto"), default)
                if label:
                    reasons.append(label)
        spoken = _BREAKING_PREFIX.sub("", text)
        speaker = _SPEAKER.match(spoken)
        if (self.commentary and speaker and not self._principal.match(spoken)
                and not _NOT_SPEAKER.search(speaker.group(0))):
            score += self.commentary
            reasons.append("commentary")
        if official:
            score += s.get("official", 5)
            reasons.append("official")
        if etype.minor and not any(p.search(text) for p in self.major):
            score += s.get("minor", -25)
            reasons.append("minor player")
        if any(p.search(text) for p in self.opinion):
            score += s.get("opinion", -45)
            reasons.append("opinion")
        return EventSignal(etype, max(0, min(100, score)), assets, amount,
                           etype.subject or entity_of(text), reasons)
