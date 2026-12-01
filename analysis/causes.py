"""Cause taxonomy of the study: which kind of news a headline is (keyword rules, English headlines).

The categories are the user's list (tariffs, central banks, regulators, war, leadership, hacks and exchange
failures, company reports, macro data) plus those the data needed: export controls and US-China policy
(NVDA), AI-sector news (NVDA), crypto policy (reserve, ETF), politics. `price_action` marks headlines that
only report the move itself: they confirm a move but never explain it.
"""

from __future__ import annotations

import re
from functools import lru_cache

CATEGORIES: dict[str, dict] = {
    "tariffs_trade": {
        "uk": "мита й торгова політика",
        "patterns": [r"tariffs?", r"trade (war|deal|talks|truce|agreement|negotiations?)", r"reciprocal",
                     r"import (duties|taxes)", r"section (232|301)", r"ustr", r"levies", r"duties on",
                     r"trade (pact|framework)", r"de minimis"],
    },
    "export_controls_china": {
        "uk": "експортні обмеження й політика США щодо Китаю",
        "patterns": [r"export (controls?|curbs?|restrictions?|ban|licen[cs]es?|rules?)", r"chip (ban|curbs?|rules?)",
                     r"h20", r"h200", r"b30a?", r"blackwell.{0,30}china", r"china.{0,40}(nvidia|chips?|semiconductors?)",
                     r"(nvidia|chips?|semiconductors?).{0,40}china", r"entity list", r"bureau of industry",
                     r"commerce department.{0,30}(chip|nvidia|export)", r"samr", r"antitrust.{0,30}nvidia",
                     r"nvidia.{0,30}antitrust", r"rare earths?", r"cac\b", r"smuggl\w+"],
    },
    "central_bank": {
        "uk": "рішення центробанків",
        "patterns": [r"fed\b", r"fomc", r"federal reserve", r"powell", r"rate (cut|hike|decision)s?",
                     r"(cuts?|hikes?|raises?|holds?|keeps?|lowers?) (interest )?rates?", r"basis points?", r"bps\b",
                     r"ecb", r"lagarde", r"boj", r"bank of japan", r"ueda", r"pboc", r"bank of england",
                     r"quantitative (easing|tightening)", r"balance sheet", r"fed chair", r"warsh", r"hassett",
                     r"waller", r"dot plot", r"monetary policy", r"rate path", r"emergency (cut|meeting)"],
    },
    "macro_data": {
        "uk": "макродані",
        "patterns": [r"cpi", r"pce", r"ppi", r"inflation (rate|data|report|y/y|m/m)", r"nonfarm", r"non-farm",
                     r"payrolls?", r"nfp", r"jobs report", r"unemployment rate", r"jobless claims", r"gdp",
                     r"retail sales", r"ism (manufacturing|services|non-manufacturing)", r"jolts", r"core (pce|cpi)",
                     r"average hourly earnings", r"consumer (confidence|sentiment)", r"durable goods"],
    },
    "regulation": {
        "uk": "регулятори",
        "patterns": [r"sec\b", r"securities and exchange commission", r"cftc", r"gensler", r"atkins", r"lawsuit",
                     r"sues", r"charges", r"indict\w*", r"etfs?\b.{0,30}(approv\w+|reject\w*|den\w+|launch\w*)",
                     r"(approv\w+|reject\w*|den\w+) .{0,30}etfs?\b", r"genius act", r"clarity act", r"market structure bill",
                     r"stablecoin (bill|law|act)", r"crypto (bill|law|act|regulation|ban)", r"ban(s|ned)? crypto",
                     r"regulat\w+", r"court", r"judge", r"supreme court", r"doj", r"treasury", r"irs\b"],
    },
    "crypto_policy": {
        "uk": "державна політика щодо крипти (резерв, укази)",
        "patterns": [r"strategic (bitcoin|crypto) reserve", r"(bitcoin|crypto) reserve", r"executive order.{0,40}(crypto|digital|bitcoin)",
                     r"(crypto|bitcoin|digital asset).{0,40}executive order", r"crypto czar", r"sacks\b",
                     r"bitcoin act", r"crypto summit", r"401\(?k\)?"],
    },
    "war_geopolitics": {
        "uk": "війна й геополітика",
        "patterns": [r"war\b", r"missiles?", r"air ?strikes?", r"strikes? on", r"attacks?", r"invasion", r"invade\w*",
                     r"military", r"troops", r"ceasefire", r"truce", r"nuclear", r"iran\w*", r"israel\w*", r"hamas",
                     r"hezbollah", r"houthis?", r"russia\w*", r"ukrain\w*", r"putin", r"zelensky\w*", r"taiwan",
                     r"north korea", r"pentagon", r"nato", r"sanctions?", r"blockade", r"drones?", r"venezuela\w*",
                     r"strait of hormuz", r"bomb\w*", r"killed"],
    },
    "leadership": {
        "uk": "зміни керівництва",
        "patterns": [r"ceo", r"chief executive", r"steps? down", r"resign\w*", r"reinstat\w*", r"ousted", r"fired",
                     r"appoint\w*", r"nominat\w*", r"successor", r"interim", r"jensen huang", r"huang\b", r"board of directors",
                     r"chair(man)?\b", r"step(ping)? aside"],
    },
    "hacks_exchanges": {
        "uk": "хаки й обвали бірж",
        "patterns": [r"hack\w*", r"exploit\w*", r"stolen", r"drain\w*", r"breach", r"withdrawals? (halt|paus|suspend)\w*",
                     r"(halt|paus|suspend)\w* withdrawals?", r"insolven\w*", r"bankrupt\w*", r"chapter 11", r"depeg\w*",
                     r"loses? (its )?(dollar )?peg", r"collapse\w*", r"liquidat\w+ (crisis|cascade)", r"auto-?deleverag\w*",
                     r"lazarus", r"outage", r"halts? trading"],
    },
    "earnings_company": {
        "uk": "звіти й новини компаній",
        "patterns": [r"earnings", r"revenue", r"guidance", r"(quarterly|q[1-4]) results", r"eps\b", r"beats?",
                     r"misses", r"forecast", r"outlook", r"data ?center", r"orders?", r"partnership", r"deal with",
                     r"invest\w* \$", r"stake", r"acquisition", r"acquires?", r"buyback", r"split", r"capex",
                     r"(buys|bought|purchases?d?) .{0,30}(bitcoin|btc|ether|eth)\b", r"microstrategy", r"strategy inc"],
    },
    "ai_sector": {
        "uk": "новини сектору ШІ",
        "patterns": [r"openai", r"deepseek", r"anthropic", r"chatgpt", r"\bai\b.{0,30}(spending|capex|bubble|chips?|model|deal)",
                     r"(amd|broadcom|tsmc|micron|intel|google|microsoft|meta|amazon|oracle).{0,40}(chips?|ai|gpu|tpu)",
                     r"gpus?", r"tpus?", r"hyperscalers?", r"stargate", r"semiconductors?", r"chipmakers?", r"blackwell", r"rubin"],
    },
    "politics": {
        "uk": "політика США",
        "patterns": [r"trump", r"white house", r"shutdown", r"debt ceiling", r"election", r"congress", r"senate",
                     r"house (passes|votes|republicans|democrats)", r"impeach\w*", r"vance", r"bessent", r"lutnick", r"navarro",
                     r"truth social", r"executive order", r"president"],
    },
    "price_action": {
        "uk": "лише опис руху ціни",
        "patterns": [r"(bitcoin|btc|ether|eth|crypto|nvidia|nvda|stocks?|nasdaq|s&p|futures|shares)\b.{0,40}"
                     r"(falls?|drops?|plunges?|tumbles?|sinks?|slides?|crash\w*|surges?|soars?|jumps?|rall(y|ies)|spikes?|rises?|climbs?|"
                     r"dips?|slumps?|rebounds?|tops?|breaks?|hits?|reclaims?|below|above)",
                     r"liquidat\w+", r"short squeeze", r"all-time high", r"\bath\b", r"price (action|prediction)",
                     r"(up|down) \d+(\.\d+)?%"],
    },
}

# Priority when a headline matches several categories: the more specific cause wins.
PRIORITY = ["hacks_exchanges", "export_controls_china", "tariffs_trade", "crypto_policy", "central_bank", "macro_data",
            "leadership", "war_geopolitics", "regulation", "earnings_company", "ai_sector", "politics", "price_action"]

# What a headline must mention to be about the asset group, unless its category moves every market.
GROUP_WORDS = {
    "crypto": [r"bitcoin", r"btc", r"ether(eum)?", r"eth", r"crypto\w*", r"stablecoins?", r"tether", r"usdt", r"usdc",
               r"binance", r"coinbase", r"bybit", r"okx", r"kraken", r"microstrategy", r"saylor", r"blackrock",
               r"spot etfs?", r"defi", r"blockchain", r"tokens?", r"altcoins?", r"solana", r"xrp", r"hyperliquid"],
    "nvda": [r"nvidia", r"nvda", r"jensen", r"huang", r"chips?", r"semiconductors?", r"gpus?", r"\bai\b",
             r"tsmc", r"amd", r"broadcom", r"openai", r"deepseek", r"data ?centers?", r"nasdaq", r"tech stocks?",
             r"chipmakers?", r"blackwell", r"magnificent", r"hyperscalers?"],
}
# Categories that move every risk asset (no asset word needed).
MARKET_WIDE = {"tariffs_trade", "central_bank", "macro_data", "war_geopolitics", "politics"}

_COMPILED = {k: [re.compile(rf"(?<![\w$]){p}(?![\w])", re.I) for p in v["patterns"]] for k, v in CATEGORIES.items()}
_GROUP = {k: [re.compile(rf"(?<![\w$]){p}(?![\w])", re.I) for p in v] for k, v in GROUP_WORDS.items()}


@lru_cache(maxsize=None)
def categories(text: str) -> tuple[str, ...]:
    """All categories a headline matches, most specific first."""
    return tuple(c for c in PRIORITY if any(p.search(text) for p in _COMPILED[c]))


@lru_cache(maxsize=None)
def category(text: str) -> str | None:
    """The cause category of a headline; None when it matches nothing. Price-action only if nothing else."""
    found = categories(text)
    causes = [c for c in found if c != "price_action"]
    if causes:
        return causes[0]
    return "price_action" if found else None


@lru_cache(maxsize=None)
def about(text: str, group: str) -> bool:
    return any(p.search(text) for p in _GROUP[group])


def label(cat: str | None) -> str:
    return CATEGORIES[cat]["uk"] if cat in CATEGORIES else "без явної новини"
