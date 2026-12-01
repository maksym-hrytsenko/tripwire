"""Crypto event classifier: which news can move BTC/ETH at once and strongly (data/crypto.toml)."""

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
_ENTITY_RE = re.compile(
    r"(?<![\w])(binance|coinbase|kraken|bybit|okx|ftx|bitfinex|kucoin|huobi|htx|gemini|upbit|bithumb|bitget|wazirx|"
    r"crypto\.com|celsius|voyager|blockfi|genesis|terra|luna|tether|usdt|usdc|circle|dai|mt\.? ?gox|blackrock|"
    r"grayscale|fidelity|microstrategy|strategy|tesla|sec|cftc|doj|fed|ecb|boj|ripple|xrp|solana|tornado cash|"
    r"garantex|lido|curve|ronin|wormhole|nomad|multichain|euler|poly network|china|trump|el salvador)(?![\w])",
    re.I)


def _compile(patterns: list[str]) -> tuple[re.Pattern[str], ...]:
    """Whole-word patterns; a pattern that is a single symbol (like "\\?") is matched anywhere."""
    return tuple(re.compile(p if re.fullmatch(r"\\?\W", p) else rf"(?<![\w$]){p}(?![\w])", re.IGNORECASE)
                 for p in patterns)


@dataclass(frozen=True)
class TypeHistory:
    """What the historical study measured for a type (shown as the reason for an urgent alert)."""

    events: int = 0
    median_1h: float = 0.0  # median |move| of BTC within 1 hour, %
    significant_share: float = 0.0  # share of events with |z| >= 3 within 5 min or 1 hour
    period: str = ""


@dataclass(frozen=True)
class CryptoType:
    id: str
    label_uk: str
    base: int
    urgent: bool
    macro: bool
    patterns: tuple[re.Pattern[str], ...]
    exclude: tuple[re.Pattern[str], ...] = ()  # words that rule this type out
    amount: bool = False  # the $ amount raises the score (hacks, sales)
    minor: bool = False  # without a major player the event does not move BTC/ETH
    history: TypeHistory = TypeHistory()
    why: str = ""  # what the study found for this type, in one sentence (the "why urgent" line)


@dataclass(frozen=True)
class Coin:
    symbol: str
    name: str
    aliases: tuple[str, ...]

    @property
    def binance(self) -> str:
        return f"{self.symbol}USDT"


@dataclass
class CryptoSignal:
    type: CryptoType
    score: int
    coins: list[str]
    amount_usd: float = 0.0
    entity: str = ""
    reasons: list[str] = field(default_factory=list)

    def can_be_urgent(self, threshold: int) -> bool:
        """Urgent only for types that moved prices in the study, above the threshold, about a watched coin."""
        return self.type.urgent and self.score >= threshold and bool(self.coins)

    @property
    def event_type(self) -> str:
        return f"crypto:{self.type.id}"

    @property
    def key(self) -> str:
        """Same key = same event (for deduplication across sources)."""
        return f"{self.type.id}:{self.entity or '-'}"


class CryptoClassifier:
    def __init__(self, data: dict[str, Any]):
        scoring = data.get("scoring", {})
        self.scoring = {k: int(v) for k, v in scoring.items()}
        mods = data.get("modifiers", {})
        self.surprise = _compile(mods.get("surprise", []))
        self.breaking = _compile(mods.get("breaking", []))
        self.speculation = _compile(mods.get("speculation", []))
        self.followup = _compile(mods.get("followup", []))
        self.report = _compile(mods.get("report", []))
        self.partial = _compile(mods.get("partial", []))
        self.opinion = tuple(re.compile(rf"(?<![\w]){p}", re.IGNORECASE) for p in mods.get("opinion", []))
        context = data.get("context", {})
        self.crypto_context = _compile(context.get("crypto", []))
        self.market_words = _compile(context.get("market", []))
        self.major = _compile(context.get("major", []))
        self.known_coins = {
            sym: Coin(sym, spec.get("name", sym), tuple(spec.get("aliases", [sym.lower()])))
            for sym, spec in data.get("coins", {}).items()
        }
        self.types: dict[str, CryptoType] = {}
        for type_id, spec in data.get("types", {}).items():
            h = spec.get("history", {})
            self.types[type_id] = CryptoType(
                id=type_id, label_uk=spec.get("label_uk", type_id), base=int(spec["base"]),
                urgent=bool(spec.get("urgent", False)), macro=bool(spec.get("macro", False)),
                patterns=_compile(spec.get("patterns", [])),
                amount=bool(spec.get("amount", False)), minor=bool(spec.get("minor", False)),
                exclude=_compile(spec.get("exclude", [])), why=str(spec.get("why", "")),
                history=TypeHistory(int(h.get("events", 0)), float(h.get("median_1h", 0.0)),
                                    float(h.get("significant_share", 0.0)), str(h.get("period", ""))),
            )
        self.important_threshold = self.scoring.get("important_threshold", 45)

    @classmethod
    def load(cls, path: Path | None = None) -> "CryptoClassifier":
        if path is None:
            text = resources.files("tripwire.data").joinpath("crypto.toml").read_text(encoding="utf-8")
            return cls(tomllib.loads(text))
        with path.open("rb") as fh:
            return cls(tomllib.load(fh))

    def coin(self, symbol: str) -> Coin:
        symbol = symbol.upper()
        return self.known_coins.get(symbol) or Coin(symbol, symbol, (symbol.lower(),))

    def coins_in(self, text: str, watched: list[str]) -> list[str]:
        found = []
        for symbol in watched:
            coin = self.coin(symbol)
            if any(re.search(rf"(?<![\w$]){re.escape(a)}(?![\w])", text, re.I) for a in coin.aliases):
                found.append(coin.symbol)
        return found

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

    def classify(self, text: str, watched: list[str], *, official: bool = False) -> CryptoSignal | None:
        """The strongest crypto event type in `text`, scored; None when it is not a crypto event."""
        if not watched:
            return None
        has_context = any(p.search(text) for p in self.crypto_context)
        best: tuple[int, CryptoType, str] | None = None
        for t in self.types.values():
            if not t.macro and not has_context:
                continue
            if any(p.search(text) for p in t.exclude):
                continue
            hit = next((m.group(0) for p in t.patterns if (m := p.search(text))), None)
            if hit is None:
                continue
            if best is None or t.base > best[0]:
                best = (t.base, t, hit)
        if best is None:
            return None
        _, ctype, hit = best
        reasons = [f"{ctype.id} «{hit[:40]}» +{ctype.base}"]
        score = ctype.base
        amount = self.amount(text)
        s = self.scoring
        if not ctype.amount:
            pass
        elif amount >= 1e9:
            score += s.get("amount_1b", 15)
            reasons.append(f"${amount / 1e9:.1f}B")
        elif amount >= 3e8:
            score += s.get("amount_300m", 10)
            reasons.append(f"${amount / 1e6:.0f}M")
        elif amount >= 1e8:
            score += s.get("amount_100m", 5)
            reasons.append(f"${amount / 1e6:.0f}M")
        if any(p.search(text) for p in self.surprise):
            score += s.get("surprise", 10)
            reasons.append("surprise")
        if any(p.search(text) for p in self.breaking):
            score += s.get("breaking", 5)
        if official:
            score += s.get("official", 5)
            reasons.append("official")
        if any(p.search(text) for p in self.speculation):
            score += s.get("speculation", -20)
            reasons.append("speculation")
        if any(p.search(text) for p in self.followup):
            score += s.get("followup", -20)
            reasons.append("follow-up")
        if any(p.search(text) for p in self.report):
            score += s.get("report", -30)
            reasons.append("summary report")
        if any(p.search(text) for p in self.partial):
            score += s.get("partial", -30)
            reasons.append("partial or temporary")
        if ctype.minor and not any(p.search(text) for p in self.major):
            score += s.get("minor", -25)
            reasons.append("minor player")
        if any(p.search(text) for p in self.opinion):
            score += s.get("opinion", -45)
            reasons.append("opinion")
        coins = self.coins_in(text, watched)
        if not coins and (ctype.macro or any(p.search(text) for p in self.market_words)
                          or not self._other_coin(text, watched)):
            coins = [c.upper() for c in watched]  # the whole market: every watched coin
        entity = _ENTITY_RE.search(text)
        return CryptoSignal(ctype, max(0, min(100, score)), coins, amount,
                            entity.group(1).lower().replace(" ", "") if entity else "", reasons)

    def _other_coin(self, text: str, watched: list[str]) -> bool:
        """The item names some coin that is not watched (then it is about that coin, not the market)."""
        watched_set = {w.upper() for w in watched}
        return any(c.symbol not in watched_set and self.coins_in(text, [c.symbol]) for c in self.known_coins.values())
