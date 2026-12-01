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
    # Here the scenarios check what is urgent; the hard limits have their own timeline: simulate-urgent.
    prefs.urgent_daily_limit, prefs.urgent_min_interval_minutes, prefs.urgent_merge_hours = 10, 0, 0
    from .crypto.events import CryptoClassifier

    pipeline = Pipeline(db, rules, lambda: prefs, ai=ai, ai_min_rule_score=settings.ai_min_rule_score,
                        portfolio=PortfolioMatcher(lambda: portfolio), crypto=CryptoClassifier.load())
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
        f"\n{sum(a.merge_into is None for a in alerts)} alert(s) would be sent (only urgent ones are pushed), "
        f"{mismatches} mismatch(es) against expected severities\n"
    )

    for alert in alerts:
        print("─" * 72)
        if alert.merge_into is not None:  # another source about an event already sent: edits that message
            print(f"➕ дописано до вже надісланого повідомлення: {alert.item.source_name}: {alert.item.title}")
            continue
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


def cmd_simulate_urgent(args: argparse.Namespace) -> int:
    """A timeline of events through the real pipeline and urgent gate (limits, dedup, merging), offline."""
    from .crypto.simulation import START, load_steps, simulate
    from .preferences import Preferences

    settings = load_settings(require_telegram=False)
    setup_logging("WARNING", "text", settings.secrets())
    prefs = Preferences.from_profile_file(settings.profile_file)
    steps = load_steps(Path(args.scenarios) if args.scenarios else None)
    results = asyncio.run(simulate(steps, prefs))
    print(f"Ліміти: {prefs.urgent_daily_limit} на 24 год, інтервал {prefs.urgent_min_interval_minutes} хв, "
          f"об'єднання {prefs.urgent_merge_hours} год, поріг {prefs.crypto_urgent_threshold}\n")
    marks = {"push": "🔴 надіслано", "merge": "➕ дописано", "limited": "⛔ ліміт → 🟠", "archive": "🗄 архів"}
    wrong = 0
    for r in results:
        wrong += not r.ok
        offset = r.at - START
        when = f"+{offset.days}д {offset.seconds // 3600:02d}:{offset.seconds % 3600 // 60:02d}"
        print(f"{when:>10}  {marks[r.outcome]:<14} {r.score:>3}  {r.event_type or '-':<28} "
              f"{'' if r.ok else '✗ очікувалось ' + r.step.expect + ' '}{r.step.title[:70]}")
    pushes = sum(r.outcome == "push" for r in results)
    print(f"\n{len(results)} подій → {pushes} сповіщень; розбіжностей з очікуваннями: {wrong}")
    return 1 if wrong and args.strict else 0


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


async def _tax(args: argparse.Namespace) -> int:
    from datetime import date, timedelta
    from decimal import Decimal

    from .bot.tax_commands import format_plan, format_reminders, format_report, q
    from .private import PrivateStore
    from .storage import Database
    from .tax import czech
    from .tax.fx import CnbRates
    from .tax.models import Lot
    from .tax.service import TaxService

    settings = load_settings(require_telegram=False)
    setup_logging("WARNING", "text", settings.secrets())
    today = date.fromisoformat(args.today) if args.today else date.today()
    rate = Decimal(settings.tax_rate) / 100
    if args.action == "demo":
        # Offline: a pie bought monthly since 2022 with fictional prices and fixed CNB rates.
        db = Database(":memory:")
        fx = CnbRates(db)
        service = TaxService(PrivateStore.ephemeral(), fx, rate=rate)
        day = date(2022, 1, 15)
        while day <= today:
            months = (day.year - 2022) * 12 + day.month - 1
            db.set_json(f"fx:cnb:{day.isoformat()}", {"EUR": "24.5", "USD": "22.0"})
            service.add_lot(Lot(id=f"v{months:02d}", ticker="VUAA", acquired=day, quantity=Decimal("0.5"),
                                price=Decimal(70 + months), currency="EUR", broker="demo"))
            day = (day.replace(day=1) + timedelta(days=32)).replace(day=15)
        db.set_json(f"fx:cnb:{today.isoformat()}", {"EUR": "24.5", "USD": "22.0"})
    else:
        if not settings.private_data_key:
            print("PRIVATE_DATA_KEY is not set (tripwire keygen)", file=sys.stderr)
            return 2
        db = Database(settings.db_path)
        fx = CnbRates(db, method=settings.tax_fx_method)
        service = TaxService(PrivateStore(settings.private_path, settings.private_data_key), fx, rate=rate,
                             include_exempt_in_value_test=settings.tax_value_test_includes_exempt)
        if args.action == "import":
            summary = service.import_text(Path(args.file).read_text(encoding="utf-8-sig"))
            print(f"{summary.broker}: lots +{summary.lots_added}, sales +{summary.sales_added}, "
                  f"dividends +{summary.dividends_added}, duplicates {summary.duplicates}, skipped {summary.skipped}")
            for error in summary.errors:
                print("error:", error)
        async with httpx.AsyncClient(timeout=20) as client:
            await service.prefetch_fx(client, {today})

    open_lots = service.open_lots()
    for ticker, lots in sorted(open_lots.items()):
        held = sum((o.remaining for o in lots), Decimal(0))
        print(f"{ticker}: {q(held)} held, {q(czech.tax_free_quantity(lots, today))} tax-free on {today}, {len(lots)} lots")
    if args.ticker:
        ticker = args.ticker.upper()
        held = sum((o.remaining for o in open_lots.get(ticker, [])), Decimal(0))
        qty = Decimal(args.quantity) if args.quantity else held
        price = Decimal(args.price) if args.price else Decimal(150)
        plan = service.plan(ticker, qty, today, price, args.currency)
        print("\n" + _strip_html(format_plan(plan, price, args.currency, rate)))
    print("\n" + _strip_html(format_report(service.report(args.year or today.year))))
    reminders = service.due_reminders(today, {t: (Decimal(150), "EUR") for t in open_lots} if args.action == "demo" else None)
    for text in format_reminders(reminders):
        print(_strip_html(text))
    return 0


def cmd_tax(args: argparse.Namespace) -> int:
    return asyncio.run(_tax(args))


def cmd_broker(args: argparse.Namespace) -> int:
    """Preview (and with --yes write) a broker file, the same way the bot does."""
    from .bot.broker_commands import format_preview
    from .broker.formats import UnknownFormat
    from .broker.importer import BrokerImporter
    from .portfolio.service import PortfolioService
    from .private import PrivateStore

    settings = load_settings(require_telegram=False)
    setup_logging("WARNING", "text", settings.secrets())
    if args.dry_run:
        store = PrivateStore.ephemeral()  # nothing is written anywhere
    elif not settings.private_data_key:
        print("PRIVATE_DATA_KEY is not set (tripwire keygen); use --dry-run to only preview", file=sys.stderr)
        return 2
    else:
        store = PrivateStore(settings.private_path, settings.private_data_key)
    importer = BrokerImporter(store, portfolio=PortfolioService(store),
                              files_dir=None if args.dry_run else settings.data_dir / "files")
    if args.action == "files":
        for f in store.get("files", []):
            print(f"{f['received'][:10]}  {f['name']}  {f.get('start')} .. {f.get('end')}")
        return 0
    status = 0
    for name in args.files:
        try:
            preview = importer.stage(Path(name).read_bytes(), Path(name).name)
        except UnknownFormat as exc:
            print(f"{name}: {exc}")
            status = 1
            continue
        print(_strip_html(format_preview(preview)) + "\n")
        if preview.total_new and (args.yes or args.dry_run):
            result = importer.commit(preview.pending_id)
            print(f"written: {result.added}\n")
    return status


def _research_items(root: Path, *, include_month: bool = False):
    from .crypto import history

    items = []
    arctic = sorted(root.glob("arctic*.jsonl"))
    if arctic:
        items += history.load_arctic(arctic)
    if (root / "fed.json").exists():
        items += history.load_fed(root / "fed.json")
    if (root / "hacks.json").exists():
        items += history.load_hacks(root / "hacks.json")
    if include_month and (root / "cointelegraph.jsonl").exists():
        items += history.load_cointelegraph(root / "cointelegraph.jsonl")
    return sorted(items, key=lambda i: i.at)


def cmd_crypto_research(args: argparse.Namespace) -> int:
    """The study behind the urgent filter (docs/CRYPTO_URGENT.md). Public data only, no keys."""
    from datetime import timedelta

    from .crypto import history, research
    from .crypto.events import CryptoClassifier

    root = Path(args.data)
    coins = [c.strip().upper() for c in args.coins.split(",")]
    classifier = CryptoClassifier.load()
    setup_logging("INFO" if args.action == "fetch" else "WARNING", "text", [])
    if args.action == "fetch":
        until = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        months = []
        cursor = until - timedelta(days=365)
        while cursor <= until:
            months.append(cursor.strftime("%Y-%m"))
            cursor += timedelta(days=31)
        asyncio.run(history.fetch_all(root, coins, until=until, cointelegraph_months=sorted(set(months)),
                                      full_from=research.utc(2025, 1, 1)))
        return 0
    series = research.load_series(root, coins)
    if not series:
        print(f"no price series in {root}: run `tripwire crypto-research fetch` first", file=sys.stderr)
        return 1
    labels = {t.id: t.label_uk for t in classifier.types.values()} | {"none": "не криптоподія"}
    if args.action == "analyze":
        result = research.analyze(_research_items(root), series, classifier, coins, random_samples=args.samples)
        out = research.tables(result, args.threshold)
        print("## За типами подій\n\n" + research.markdown(out["types"], labels))
        print("\n## Фільтр\n\n" + research.markdown(out["filter"]))
        print("\n## За джерелами\n\n" + research.markdown(out["sources"]))
        print("\n## Тип × джерело (від 3 подій)\n\n" + research.markdown(out["type_source"], labels))
        rows = sorted(result["rows"], key=lambda r: -max((abs(z) for c in r.z.values() for z in c.values()), default=0))
        print("\n## Найсильніші рухи (|z| за 5 хв/1 год)\n")
        for r in rows[: args.top]:
            btc = r.moves.get("BTC", {})
            print(f"- {r.item.at:%Y-%m-%d %H:%M} · {labels.get(r.type_id, r.type_id)} · BTC 1 год "
                  f"{btc.get('1h', 0):+.2f}% · {r.item.title[:90]}")
        return 0
    # backtest
    items = _research_items(root)
    end = max(i.at for i in items if i.source == "reddit") if any(i.source == "reddit" for i in items) else \
        max(i.at for i in items)
    # Day-precision hack records are not a live news source: the bot learns about hacks from the news.
    stream = [i for i in items if i.at >= end - timedelta(days=round(args.months * 30.4)) and i.precision == "minute"]
    pushes, candidates, limited = research.backtest(
        stream, classifier, coins=coins, threshold=args.threshold,
        daily_limit=args.limit, min_interval=timedelta(minutes=args.interval),
        merge_window=timedelta(hours=args.merge), series=series)
    print(f"Потік: Reddit r/CryptoCurrency (усі пости з флером новин) і ФРС; кінець {end:%Y-%m-%d}, "
          f"заголовків за {args.months} міс.: {len(stream)}")
    print(f"Кандидатів: {candidates}, обмежено лімітами: {limited}, надіслано б: {len(pushes)}")
    for months in sorted({3, 6, 12, args.months}):
        since = end - timedelta(days=round(months * 30.4))
        chosen = [p for p in pushes if p.at >= since]
        print(f"  за {months} міс.: {len(chosen)} ({len(chosen) / months:.1f} на місяць)")
    print("\n| Дата (UTC) | Тип | Оцінка | BTC за 1 год до | BTC 1 год | ETH 1 год | BTC 24 год | Різкий рух | Заголовок |\n"
          "|---|---|---|---|---|---|---|---|---|")
    for p in pushes:
        mv = lambda v: "—" if v is None else f"{v:+.2f}%"
        sharp = "—" if p.sharp is None else ("так" if p.sharp else "ні")
        merged = f" (+{p.merged})" if p.merged else ""
        print(f"| {p.at:%Y-%m-%d %H:%M} | {labels.get(p.type_id, p.type_id)} | {p.score}{merged} | {mv(p.btc_before)} | "
              f"{mv(p.btc_1h)} | {mv(p.eth_1h)} | {mv(p.btc_24h)} | {sharp} | {p.title[:80].replace('|', '/')} |")
    month_items = [i for i in _research_items(root, include_month=True) if i.source == "cointelegraph"]
    if month_items:
        print("\nCointelegraph (усі статті, точність до місяця): різні події, що пройшли б поріг (до лімітів)")
        for month, titles in research.month_candidates(month_items, classifier, coins, args.threshold).items():
            print(f"  {month}: {len(titles)}" + "".join(f"\n    - {t[:100]}" for t in titles[:8]))
    return 0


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

    simu = sub.add_parser("simulate-urgent", help="timeline of crypto events through the urgent filter and limits")
    simu.add_argument("--scenarios", help="JSON file with steps (minutes, title, source, official, expect)")
    simu.add_argument("--strict", action="store_true", help="exit 1 if outcomes differ from expectations")
    simu.set_defaults(func=cmd_simulate_urgent)

    check = sub.add_parser("check-sources", help="fetch every configured source once and report")
    check.set_defaults(func=cmd_check_sources)

    tax = sub.add_parser("tax", help="Czech tax lots: demo (offline), show, import a broker CSV")
    tax.add_argument("action", choices=["demo", "show", "import"])
    tax.add_argument("file", nargs="?", help="CSV for import")
    tax.add_argument("--ticker", help="plan a sale of this ticker")
    tax.add_argument("--quantity", help="units to sell (default: all)")
    tax.add_argument("--price", help="sale price per unit (default 150)")
    tax.add_argument("--currency", default="EUR")
    tax.add_argument("--year", type=int, help="year of the report (default: this year)")
    tax.add_argument("--today", help="pretend today is YYYY-MM-DD")
    tax.set_defaults(func=cmd_tax)

    broker = sub.add_parser("broker", help="import broker statements (PDF/CSV) into the encrypted store")
    broker.add_argument("action", choices=["import", "files"])
    broker.add_argument("files", nargs="*", help="statement files, oldest first")
    broker.add_argument("--yes", action="store_true", help="write without asking (after reading the preview)")
    broker.add_argument("--dry-run", action="store_true", help="parse and check only, in memory")
    broker.set_defaults(func=cmd_broker)

    cr = sub.add_parser("crypto-research", help="study which news move BTC/ETH and backtest the urgent filter")
    cr.add_argument("action", choices=["fetch", "analyze", "backtest"])
    cr.add_argument("--data", default="data/research", help="folder for the downloaded history (not committed)")
    cr.add_argument("--coins", default="BTC,ETH")
    cr.add_argument("--samples", type=int, default=3000, help="random moments for the noise baseline")
    cr.add_argument("--top", type=int, default=25, help="how many of the strongest moves to list")
    cr.add_argument("--threshold", type=int, default=80)
    cr.add_argument("--limit", type=int, default=2, help="urgent pushes per 24 hours")
    cr.add_argument("--interval", type=int, default=120, help="minutes between pushes")
    cr.add_argument("--merge", type=int, default=6, help="hours within which related items are merged")
    cr.add_argument("--months", type=int, default=12, help="backtest period, months back from the end of the data")
    cr.set_defaults(func=cmd_crypto_research)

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
