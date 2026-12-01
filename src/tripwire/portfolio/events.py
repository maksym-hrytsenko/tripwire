"""Company event types for portfolio news, with the score each adds on top of the general rules."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class EventKind:
    id: str
    label_uk: str
    label_en: str
    score: int
    patterns: tuple[re.Pattern[str], ...]

    def label(self, lang: str) -> str:
        return self.label_en if lang == "en" else self.label_uk


def _p(*patterns: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(rf"(?<![\w]){p}(?![\w])", re.IGNORECASE) for p in patterns)


# Order matters: the first kind with the highest score wins.
KINDS: tuple[EventKind, ...] = (
    EventKind("guidance", "Прогноз (гайденс)", "Guidance", 40, _p(
        "guidance", "outlook", r"(raises?|lifts?|cuts?|lowers?|slashes|withdraws?|reaffirms?) (its )?(full[- ]year |annual )?"
        r"(forecast|outlook|guidance)", "profit warning")),
    EventKind("mna", "Злиття й поглинання", "M&A", 40, _p(
        r"acquir\w+", "merger", "takeover", "buyout", r"to buy \w+", "tender offer", r"spin[- ]?off", "divest\\w*")),
    EventKind("management", "Зміна керівництва", "Leadership change", 35, _p(
        r"ceo", r"cfo", "chief executive", "chief financial", r"steps? down", r"resign\w*", "appoint\\w*",
        r"names? (a )?new", "succeed\\w*", "ousted", "fired")),
    EventKind("regulatory", "Регулятор", "Regulatory", 35, _p(
        "fda", "EMA", r"sec (charges|probe|investigation)", "antitrust", "probe", "investigation", r"fine[sd]?",
        "recall\\w*", r"(regulatory|FDA|EMA) approval",
        r"regulators? (approve|clear|block)\w*", "ban(s|ned)?", "sanction\\w*", "european commission")),
    EventKind("earnings", "Фінансовий звіт", "Earnings", 30, _p(
        "earnings", "results", r"quarterly (profit|revenue|sales)", r"q[1-4]( 20\d\d)?", "revenue", "eps",
        r"net (income|loss)", r"(beats?|miss(es)?) (estimates|expectations)", "annual report", "10-q", "10-k")),
    EventKind("litigation", "Суд", "Litigation", 30, _p(
        "lawsuit", r"sue[sd]?", "class action", "settle\\w*", "court", "verdict", "jury", "litigation", "ruling")),
    EventKind("split", "Поділ акцій", "Stock split", 30, _p(r"(reverse )?stock split", r"\d+-for-\d+ split")),
    EventKind("dividend", "Дивіденди", "Dividend", 25, _p(
        "dividends?", "special dividend", "buyback", r"share repurchase\w*")),
    EventKind("rating", "Рейтинг", "Rating", 25, _p(
        r"upgrade[sd]?", r"downgrade[sd]?", "price target", r"(credit )?rating", "outlook (negative|positive)",
        "overweight", "underweight")),
    EventKind("insider", "Угода інсайдера", "Insider deal", 20, _p(
        "insider", r"form 4", r"(buys|sells|sold|bought) \$?[\d.,]+ ?(million|m|shares)", "13d", "13g",
        r"(stake|holding) (in|of)", "activist")),
    EventKind("deal", "Контракт чи угода", "Contract or deal", 20, _p(
        "contract", "partnership", "agreement", "deal", r"wins? \w+ order", "awarded")),
)
BY_ID = {k.id: k for k in KINDS}
OTHER = EventKind("other", "Новина компанії", "Company news", 10, ())

# Stronger wording within a kind.
ESCALATE = _p("suspend\\w*", "slash\\w*", "withdraw\\w*", "plunge\\w*", "soar\\w*", "bankrupt\\w*", "chapter 11",
              "default", "fraud", "halt\\w*", "unexpected\\w*", "surprise\\w*")
ESCALATE_BONUS = 15

# A catastrophe for the company itself: the only portfolio news that may be pushed (docs/CRYPTO_URGENT.md).
CATASTROPHE = _p("bankrupt\\w*", "chapter 11", "insolven\\w*", "fraud", "accounting (scandal|irregularities)",
                 r"(trading|shares) (halted|suspended)", "halts? trading", r"delist\w*", r"default(s|ed)? on",
                 r"(ceo|cfo|founder) (\w+ ){0,2}(arrested|charged|indicted)", "criminal charges", "liquidation",
                 r"going concern", r"restat(es|ed|ement) (\w+ ){0,3}(results|earnings|financials)")

# SEC EDGAR form types and 8-K items -> kind.
FORM_KINDS = {
    "10-Q": "earnings", "10-K": "earnings", "20-F": "earnings", "40-F": "earnings", "6-K": "other",
    "4": "insider", "SC 13D": "insider", "SC 13G": "insider", "SC 13D/A": "insider", "SC 13G/A": "insider",
    "SC TO-T": "mna", "S-4": "mna", "DEFM14A": "mna",
}
EIGHT_K_ITEMS = {
    "1.01": "deal", "1.02": "deal", "1.03": "litigation", "2.01": "mna", "2.02": "earnings", "2.05": "management",
    "2.06": "earnings", "3.01": "regulatory", "4.02": "earnings", "5.01": "management", "5.02": "management",
    "7.01": "other", "8.01": "other",
}
_ITEM_RE = re.compile(r"Item (\d\.\d\d)")


def kind_from_filing(form: str, text: str) -> str | None:
    form = form.strip().upper()
    if form.startswith("8-K"):
        kinds = [EIGHT_K_ITEMS[i] for i in _ITEM_RE.findall(text) if i in EIGHT_K_ITEMS]
        ranked = sorted(kinds, key=lambda k: -BY_ID.get(k, OTHER).score)
        return ranked[0] if ranked else "other"
    return FORM_KINDS.get(form)


def classify(text: str, hint: str = "") -> tuple[EventKind, bool]:
    """(kind, escalated). `hint` is a kind id from structured data (an EDGAR form) and wins ties."""
    best = BY_ID.get(hint, OTHER) if hint else OTHER
    for kind in KINDS:
        if kind.score > best.score and any(p.search(text) for p in kind.patterns):
            best = kind
    escalated = any(p.search(text) for p in ESCALATE)
    return best, escalated
