# Tripwire

A personal Telegram bot that delivers news which actually moves markets and personal finances (tariffs, central bank decisions, leadership changes, sanctions, wars, exchange crashes, macro surprises) as fast as possible, and filters out the noise. It also follows news about the companies and funds I hold, measures how the market really reacted to each news item, and keeps tax lots for the Czech three-year holding test.

[Українська версія](README.uk.md) · Status: in daily use on my Linux server.

> ⚠️ Tripwire gives no financial advice. It reports facts from public sources and a possible market impact; AI-generated summaries and scores can be wrong. Always check the original source.

## What it does

- **Only 🔴 urgent events are pushed automatically:** event types that sharply moved my assets (BTC, ETH and NVDA by default) over the last two years: tariffs and trade wars, Fed decisions and pressure on the Fed, declarations of war, large hacks and exchange collapses, state crypto policy, chip export controls, leadership changes and earnings. The types were found by a reverse analysis "sharp price move → news that preceded it" ([docs/URGENT_STUDY.md](docs/URGENT_STUDY.md)). Backtest: about 6–10 alerts a month before the AI check.
- **Three-level urgent filter:** rules → similarity to headlines that moved prices before → AI check. No count limits: in a crisis every event arrives, and one event from several sources is one message.
- **Everything else** is stored and available on request (`/news`) with filters and translation.
- **Market feedback:** reaction 5 min, 1 h and 1 day after each item against the normal background; the statistics per event type and source adjust future scores (`/impact`, `/report`).
- **Portfolio and Czech taxes:** imports Trading 212 statements (PDF/CSV) after confirmation, tracks lots and the three-year test, "what if I sell", yearly report. Personal data is stored encrypted.
- **Cost:** the AI sees only headlines (Claude Haiku), under $0.10 a month; every call is cached and has a daily budget.

Sources: White House, Fed, ECB, USTR, OFAC, SEC, MarketWatch bulletins, CoinDesk, The Block, Cointelegraph, Finnhub, and the Telegram channels `@financialjuice`, `@wublockchainenglish` and the official `@nbu_ua`.

## How it works

```
sources (official RSS, news, Finnhub, Telegram channels)
  → normalization → de-duplication (one event from several sources = one alert)
  → rules (topics, keywords, source weight, my profile) → score 0–100
  → AI for candidates, headline only (refined score, Ukrainian headline, impact on markets and currencies)
  → event that moves my assets: rules (data/urgent.toml) → similarity to past movers → AI (headline + excerpt)
    → merge reports of the same event → 🔴 pushed immediately
  → the rest: 🟠 important and ⚪ for reference, archived, /news
  → market reaction after 5 min, 1 h, 1 day vs. normal background → impact statistics → score correction
```

Example alert, translated from Ukrainian (`/lang en` switches alerts to English):

```
🔴 URGENT · ⚡ Company leadership change · NVDA

Jensen Huang stepped down as Nvidia CEO; Colette Kress is interim CEO.
🧭 Possible impact (AI estimate, not a forecast): strong · NVDA ↓
🎯 Why urgent: "Company leadership change" (NVDA). …
🔗 FinancialJuice · 🕒 12.11 15:49 · score 80

➕ Also about this event:
• CNBC: Jensen Huang steps down as Nvidia CEO
```

## Tech stack

Python 3.11+, httpx, feedparser, Anthropic API (Claude Haiku), cryptography (encrypted personal data), pypdf (broker statements), matplotlib (charts), Telegram Bot API, Telegram Mini App for the analytics page, pytest, systemd or Docker.

## Run it

```sh
git clone https://github.com/maksym-hrytsenko/tripwire.git && cd tripwire
make venv                       # virtual environment + dependencies
cp .env.example .env            # TELEGRAM_BOT_TOKEN and TELEGRAM_OWNER_ID
cp config/profile.example.toml config/profile.toml      # assets, topics, quiet hours
cp config/portfolio.example.toml config/portfolio.toml  # optional: stocks and ETFs
.venv/bin/tripwire keygen       # encryption key for portfolio and lots -> PRIVATE_DATA_KEY in .env
make test                       # tests
make simulate                   # simulated news through the filters, no network
make run                        # start the bot
```

Modes without live sources: `tripwire simulate` (~20 simulated news items through the filters), `tripwire run --simulation` (full bot fed with simulated news), `tripwire simulate-market` (simulated prices with shocks and reaction statistics), `tripwire tax demo` (lot tracking on an invented portfolio).

Deployment (Docker or systemd): [docs/DEPLOY.md](docs/DEPLOY.md). The bot answers only its owner (`TELEGRAM_OWNER_ID`).

## Tests

231 tests (pytest) cover filters, de-duplication, urgent-event merging, market reaction measurement, tax rules, broker import and bot commands, without network access.

## Documentation

In Ukrainian: [architecture](docs/ARCHITECTURE.md), [sources](docs/SOURCES.md), [urgent filter study and backtest](docs/URGENT_STUDY.md), [significant moves](docs/MOVES_STUDY.md), [market data and feedback](docs/MARKET_DATA.md), [Czech taxes](docs/TAX_CZ.md), [costs](docs/COSTS.md), [deployment](docs/DEPLOY.md). Full command list: [README.uk.md](README.uk.md#команди-бота).

## Secrets

The bot token and API keys live only in `.env` (git-ignored); logs mask them. Portfolio, lots and sales are stored only on the server, encrypted with `PRIVATE_DATA_KEY`.
