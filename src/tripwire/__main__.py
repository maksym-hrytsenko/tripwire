"""Command line: run the bot, simulate news, check sources, health probe."""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .config import ConfigError, Settings, load_dotenv, load_settings
from .monitoring.logging import setup_logging


def _env() -> None:
    load_dotenv(Path(".env"))


def cmd_run(args: argparse.Namespace) -> int:
    from .app import App

    settings = load_settings()
    if args.simulation:
        settings = Settings(**{**settings.__dict__, "simulation": True, "data_dir": settings.data_dir / "simulation"})
    setup_logging(settings.log_level, settings.log_format, settings.secrets())
    asyncio.run(App(settings).run())
    return 0


def _strip_html(text: str) -> str:
    text = re.sub(r'<a href="([^"]*)">([^<]*)</a>', r"\2 <\1>", text)
    return re.sub(r"</?b>", "", text).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")


async def _simulate(args: argparse.Namespace) -> int:
    from .delivery.formatter import format_alert
    from .delivery.notifier import Notifier
    from .delivery.telegram import TelegramClient
    from .pipeline.ai import AiAssessor
    from .pipeline.pipeline import Pipeline
    from .pipeline.rules import RuleBook
    from .preferences import Preferences
    from .sources.simulator import load_scenarios
    from .storage import Database

    settings = load_settings(require_telegram=args.send)
    setup_logging("WARNING", "text", settings.secrets())
    db = Database(":memory:")
    prefs = Preferences.from_profile_file(settings.profile_file)
    prefs.quiet_enabled = False
    prefs.paused = False
    rules = RuleBook.load()
    ai = None
    if args.ai:
        if not settings.anthropic_api_key:
            print("--ai needs ANTHROPIC_API_KEY in .env", file=sys.stderr)
            return 2
        ai = AiAssessor.create(
            settings.anthropic_api_key, db, model=settings.llm_model, effort=settings.llm_effort,
            daily_budget_usd=settings.ai_daily_budget_usd, topic_ids=list(rules.topics),
        )
    from .portfolio.matcher import PortfolioMatcher
    from .portfolio.models import Portfolio

    # The example portfolio keeps the expected outcomes deterministic; --portfolio tries your own.
    portfolio = Portfolio.from_file(Path(args.portfolio or "config/portfolio.example.toml"))
    prefs.portfolio_quiet_enabled = False
    pipeline = Pipeline(db, rules, lambda: prefs, ai=ai, ai_min_rule_score=settings.ai_min_rule_score,
                        portfolio=PortfolioMatcher(lambda: portfolio))
    scenarios = load_scenarios(Path(args.scenarios) if args.scenarios else None)
    now = datetime.now(timezone.utc)
    raw = [type(s.item)(**{**s.item.__dict__, "published_at": now}) for s in scenarios]
    alerts, decisions = await pipeline.process(raw)

    expected = {s.item.title: s.expect for s in scenarios}
    print(f"{'outcome':<16}{'score':>6}  {'severity':<10}{'expected':<10} title")
    mismatches = 0
    for d in decisions:
        exp = expected.get(d.title, "?")
        scored = d.outcome in ("alert", "below_threshold")
        ok = (
            (exp == "duplicate" and d.outcome == "same_event")
            or (exp in ("urgent", "important") and scored and d.severity.key == exp)
            or (exp in ("info", "ignore") and d.severity.key in ("info", "ignore"))
        )
        mismatches += not ok
        print(f"{d.outcome:<16}{d.score:>6}  {d.severity.key:<10}{exp:<10} {'' if ok else '✗ '}{d.title[:80]}")
    print(
        f"\n{len(alerts)} alert(s) would be sent (lowest pushed level: {prefs.min_severity}), "
        f"{mismatches} mismatch(es) against expected severities\n"
    )

    for alert in alerts:
        print("─" * 72)
        print(_strip_html(format_alert(alert, rules, lang=prefs.lang, tz=settings.timezone)))
    print("─" * 72)

    if args.send:
        async with httpx.AsyncClient(timeout=30) as http:
            notifier = Notifier(
                TelegramClient(settings.telegram_bot_token, http), settings.owner_id, rules, lambda: prefs, db,
                tz=settings.timezone,
            )
            await notifier.deliver(alerts)
        print(f"sent {len(alerts)} message(s) to Telegram")
    return 1 if mismatches and args.strict else 0


def cmd_simulate(args: argparse.Namespace) -> int:
    return asyncio.run(_simulate(args))


async def _simulate_market(args: argparse.Namespace) -> int:
    from .market.assets import AssetCatalog
    from .market.feedback import MarketFeedback
    from .market.simulation import simulate_market
    from .market.tracker import ReactionTracker
    from .pipeline.pipeline import Pipeline
    from .pipeline.rules import RuleBook
    from .preferences import Preferences
    from .sources.simulator import load_scenarios
    from .storage import Database

    settings = load_settings(require_telegram=False)
    setup_logging("WARNING", "text", settings.secrets())
    rules = RuleBook.load()
    catalog = AssetCatalog.load(settings.market_assets_file)
    scenarios = load_scenarios(Path(args.scenarios) if args.scenarios else None)
    db = Database(":memory:")
    windows = list(settings.reaction_windows)
    sim = await simulate_market(scenarios, rules, catalog, windows=windows, repeats=args.repeats, seed=args.seed,
                                z_threshold=settings.impact_z, db=db)
    feedback = sim.feedback
    stats = feedback.stats

    print(f"{len(sim.events)} simulated events, windows {', '.join(windows)}, impact when |z| >= {stats.z_threshold:g}\n")
    print(f"{'asset':<14}{'win':<5}{'move':>10}{'z':>7}  status       event")
    for row in db.query("SELECT * FROM reactions ORDER BY event_time DESC, asset_id, win LIMIT ?", (args.rows,)):
        move = "" if row["move"] is None else (
            f"{row['move'] * 100:+.0f}bp" if row["measure"] == "diff" else f"{row['move']:+.2f}%")
        z = "" if row["z"] is None else f"{row['z']:+.1f}"
        print(f"{row['asset_label'][:13]:<14}{row['win']:<5}{move:>10}{z:>7}  {row['status']:<12} {row['title'][:60]}")

    snap = stats.snapshot()
    print(f"\nmeasured events {snap.total.measured}, impactful {snap.total.impactful} ({snap.total.rate:.0%}),"
          f" overlapped reactions {snap.overlapped}\n")
    for kind, group, adj in stats.adjustments_table():
        print(f"{kind:<7}{group.key:<24}{group.impactful:>3}/{group.measured:<3} {group.rate:>5.0%}  |z| {group.mean_abs_z:4.1f}  adj {adj:+d}")

    print("\nScores of the same scenarios now, with the market history applied:")
    prefs = Preferences.from_profile_file(settings.profile_file)
    prefs.quiet_enabled = False
    fresh = Database(":memory:")
    pipeline = Pipeline(fresh, rules, lambda: prefs, ai_min_rule_score=101, market=None)
    now = datetime.now(timezone.utc)
    raw = [type(s.item)(**{**s.item.__dict__, "published_at": now}) for s in scenarios]
    _, before = await pipeline.process(raw)
    # New items are tracked in a scratch database; the statistics stay those of the simulation.
    scratch = Database(":memory:")
    after_feedback = MarketFeedback(catalog, ReactionTracker(scratch, feedback.tracker.router, windows), stats)
    pipeline_after = Pipeline(scratch, rules, lambda: prefs, ai_min_rule_score=101, market=after_feedback)
    alerts, after = await pipeline_after.process(raw)
    for b, a in zip(before, after):
        print(f"{b.score:>4} -> {a.score:<4} {a.severity.key:<10} {a.title[:70]}")
    hinted = [x for x in alerts if x.history is not None]
    if hinted:
        from .delivery.formatter import LABELS, format_history

        print("\nExample line in a message:")
        print(_strip_html(format_history(hinted[0].history, LABELS["uk"])))
    return 0


def cmd_simulate_market(args: argparse.Namespace) -> int:
    return asyncio.run(_simulate_market(args))


async def _check_sources() -> int:
    from .sources.base import SourceState, build_sources

    settings = load_settings(require_telegram=False)
    sources, warnings = build_sources(settings.sources_file, settings)
    for warning in warnings:
        print(f"skip  {warning}")
    failures = 0
    async with httpx.AsyncClient(
        timeout=20, headers={"User-Agent": settings.http_user_agent}, follow_redirects=True
    ) as http:
        for source in sources:
            started = time.monotonic()
            try:
                result = await source.fetch(http, SourceState())
                ms = (time.monotonic() - started) * 1000
                newest = max((i.published_at for i in result.items if i.published_at), default=None)
                age = f"{(datetime.now(timezone.utc) - newest).total_seconds() / 60:.0f} min" if newest else "n/a"
                conditional = "etag" if result.state.etag else ("last-modified" if result.state.last_modified else "-")
                print(f"ok    {source.info.id:<22} {len(result.items):>4} items  {ms:6.0f} ms  newest {age:<10} {conditional}")
            except Exception as exc:
                failures += 1
                print(f"FAIL  {source.info.id:<22} {type(exc).__name__}: {str(exc)[:120]}")
    return 1 if failures else 0


def cmd_check_sources(args: argparse.Namespace) -> int:
    return asyncio.run(_check_sources())


def cmd_keygen(args: argparse.Namespace) -> int:
    from .private import generate_key

    print(generate_key())
    print("Put it in .env as PRIVATE_DATA_KEY=... and keep a copy in a password manager: without it the "
          "portfolio and tax data in data/private.enc cannot be read.", file=sys.stderr)
    return 0


def cmd_healthcheck(args: argparse.Namespace) -> int:
    port = load_settings(require_telegram=False).health_port
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as response:
            return 0 if response.status == 200 else 1
    except Exception:
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tripwire", description="Market-moving news alerts in Telegram")
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="run the bot (default)")
    run.add_argument("--simulation", action="store_true", help="replace real sources with simulated news")
    run.set_defaults(func=cmd_run)

    sim = sub.add_parser("simulate", help="run simulated news through the filters and print the messages")
    sim.add_argument("--send", action="store_true", help="also send the alerts to your Telegram")
    sim.add_argument("--ai", action="store_true", help="use the AI stage (real API calls, costs money)")
    sim.add_argument("--scenarios", help="JSON file with custom scenarios")
    sim.add_argument("--strict", action="store_true", help="exit 1 if results differ from expectations")
    sim.add_argument("--portfolio", help="portfolio TOML to match against (default: config/portfolio.example.toml)")
    sim.set_defaults(func=cmd_simulate)

    simm = sub.add_parser("simulate-market", help="simulate news with price reactions and show the impact statistics")
    simm.add_argument("--scenarios", help="JSON file with custom scenarios (optional `market` shocks)")
    simm.add_argument("--repeats", type=int, default=2, help="how many times each scenario happens in the past")
    simm.add_argument("--seed", type=int, default=7, help="random seed of the price simulation")
    simm.add_argument("--rows", type=int, default=30, help="how many measurements to print")
    simm.set_defaults(func=cmd_simulate_market)

    check = sub.add_parser("check-sources", help="fetch every configured source once and report")
    check.set_defaults(func=cmd_check_sources)

    keygen = sub.add_parser("keygen", help="print a new PRIVATE_DATA_KEY for the encrypted portfolio and tax data")
    keygen.set_defaults(func=cmd_keygen)

    health = sub.add_parser("healthcheck", help="probe the local /health endpoint (for Docker)")
    health.set_defaults(func=cmd_healthcheck)

    args = parser.parse_args(argv)
    _env()
    if args.command is None:
        args = parser.parse_args(["run", *(argv or [])])
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
