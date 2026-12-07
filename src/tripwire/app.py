"""Wires the modules together and runs the long-lived tasks."""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import os
import random
import signal
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from .bot import texts as bot_texts
from .bot.handlers import BotController, sample_alerts
from .broker import reminders as report_reminders
from .broker.importer import BrokerImporter
from .charts.service import ChartService
from .news.archive import NewsArchive
from .news.translate import Translator
from .bot.tax_commands import format_reminders
from .bot.texts import COMMANDS
from .config import Settings
from .urgent import learning
from .urgent.filter import UrgentFilter
from .delivery.notifier import Notifier
from .delivery.telegram import TelegramClient, TelegramError
from .market.assets import AssetCatalog
from .market.alert_impact import AlertImpact
from .market.feedback import MarketFeedback
from .market.price_watch import PriceWatch, format_moves, likely_causes
from .market.prices import (
    BinanceProvider,
    ProviderRouter,
    SimulatedPrices,
    YahooChartProvider,
    yahoo_daily,
    yahoo_quote,
)
from .market.stats import ImpactStats
from .market.tracker import ReactionTracker
from .monitoring.health import HealthServer
from .monitoring import review
from .monitoring.metrics import Metrics
from .pipeline.ai import AiAssessor
from .pipeline.pipeline import Pipeline
from .pipeline.rules import RuleBook
from .portfolio.matcher import PortfolioMatcher
from .portfolio.service import PortfolioService
from .private import PrivateStore
from .sources.base import Source, SourceInfo, SourceState, build_sources
from .sources.portfolio import CikDirectory, PortfolioSource
from .sources.simulator import SimulatorSource, load_scenarios
from .storage import Database, PreferencesStore
from .tax.fx import CnbRates
from .tax.service import TaxService, reminder_key
from .webapp import sign_link

log = logging.getLogger(__name__)

MAX_BACKOFF = 900  # seconds between polls of a failing source


def load_rulebook() -> RuleBook:
    custom = os.environ.get("RULES_FILE")
    return RuleBook.load(Path(custom) if custom else None)


class App:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.metrics = Metrics()
        self.db = Database(settings.db_path)
        self.prefs = PreferencesStore(self.db, settings.profile_file)
        self.rules = load_rulebook()
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=10.0),
            headers={"User-Agent": settings.http_user_agent},
            follow_redirects=True,
            http2=False,
        )
        self.tg_http = httpx.AsyncClient(timeout=httpx.Timeout(70.0, connect=10.0))
        self.telegram = TelegramClient(settings.telegram_bot_token, self.tg_http)

        if settings.simulation:
            self.sources: list[Source] = [SimulatorSource(load_scenarios(), per_tick=2, interval=15)]
            warnings: list[str] = []
        else:
            self.sources, warnings = build_sources(settings.sources_file, settings)
        for warning in warnings:
            log.warning(warning)

        self.private, self.portfolio, self.tax, self.importer = self._build_private(), None, None, None
        self.charts: ChartService | None = None
        if self.private is not None:
            self.tax = TaxService(
                self.private, CnbRates(self.db, method=settings.tax_fx_method),
                rate=Decimal(settings.tax_rate) / 100,
                include_exempt_in_value_test=settings.tax_value_test_includes_exempt,
            )
            self.portfolio = PortfolioService(self.private)
            self.portfolio.seed_from_file(self._portfolio_file())
            self.importer = BrokerImporter(self.private, portfolio=self.portfolio,
                                           files_dir=None if settings.simulation else settings.data_dir / "files")
            self.charts = ChartService(self.private, self.tax, self.portfolio, self._daily_prices)
            if not settings.simulation:  # simulated news already carry portfolio scenarios
                self.sources.append(PortfolioSource(
                    SourceInfo(id="portfolio", name="Портфель: новини компаній", kind="portfolio",
                               interval=settings.portfolio_interval, official=True),
                    self.portfolio.portfolio, finnhub_key=settings.finnhub_api_key,
                    constituent_feeds=settings.portfolio_constituent_feeds, use_yahoo=settings.portfolio_yahoo_rss,
                ))
        self.cik_directory = CikDirectory()

        self.ai = None
        if settings.ai_available:
            self.ai = AiAssessor.create(
                settings.anthropic_api_key or "",
                self.db,
                model=settings.llm_model,
                effort=settings.llm_effort,
                daily_budget_usd=settings.ai_daily_budget_usd,
                topic_ids=list(self.rules.topics),
                headline_only=settings.ai_input == "headline",
            )
        self.market = self._build_market() if settings.market_enabled else None
        self.urgent = UrgentFilter.load(settings.urgent_rules_file)
        learning.attach(self.db, self.urgent)  # the owner's exemplars from live feedback (/urgent learn)
        self.pipeline = Pipeline(
            self.db,
            self.rules,
            lambda: self.prefs.current,
            ai=self.ai,
            ai_min_rule_score=settings.ai_min_rule_score,
            max_item_age=timedelta(minutes=settings.max_item_age_minutes),
            metrics=self.metrics,
            market=self.market,
            portfolio=PortfolioMatcher(self.portfolio.portfolio) if self.portfolio else None,
            urgent=self.urgent,
        )
        self.notifier = Notifier(
            self.telegram, settings.owner_id, self.rules, lambda: self.prefs.current, self.db,
            tz=settings.timezone, metrics=self.metrics, analytics_url=settings.analytics_url,
        )
        intraday = tuple(w for w in settings.reaction_windows if not w.endswith("d")) or tuple(settings.reaction_windows)
        self.news = NewsArchive(self.db, tz=settings.timezone, z_threshold=settings.impact_z, windows=intraday)
        self.translator = None
        if settings.ai_available:
            self.translator = Translator.create(settings.anthropic_api_key or "", self.db, model=settings.llm_model,
                                                daily_budget_usd=settings.ai_daily_budget_usd, http=self.http)
        self.impact = None
        self.price_watch = None
        if self.market is not None:
            if not settings.simulation:
                self.price_watch = PriceWatch(self.db, self.price_router)
            self.impact = AlertImpact(self.db, self.price_router, lambda: self.prefs.current.impact_thresholds)
            self.notifier.on_urgent = self._track_impact
        self.bot = BotController(
            telegram=self.telegram,
            owner_id=settings.owner_id,
            prefs=self.prefs,
            db=self.db,
            rules=self.rules,
            sources=[s.info for s in self.sources],
            metrics=self.metrics,
            tz=settings.timezone,
            ai_model=settings.llm_model if self.ai else None,
            ai_budget=settings.ai_daily_budget_usd,
            send_test=lambda: self.notifier.deliver(sample_alerts()),
            market=self.market,
            portfolio=self.portfolio,
            http=self.http,
            tax=self.tax,
            quote=None if settings.simulation else self._quote,
            importer=self.importer,
            charts=self.charts,
            news=self.news,
            translator=self.translator,
            urgent=self.urgent,
            analytics_url=settings.analytics_url,
            impact=self.impact,
            analytics_link=lambda: sign_link(settings.telegram_bot_token, settings.owner_id),
        )
        self.health = HealthServer(settings.health_host, settings.health_port, self.health_status, self.metrics.render)
        self._stop = asyncio.Event()
        self._process_lock = asyncio.Lock()

    def _build_private(self) -> PrivateStore | None:
        if self.settings.simulation:
            return PrivateStore.ephemeral()
        if not self.settings.private_data_key:
            log.warning("PRIVATE_DATA_KEY is not set: portfolio and tax features are off (tripwire keygen)")
            return None
        return PrivateStore(self.settings.private_path, self.settings.private_data_key)

    def _portfolio_file(self) -> Path:
        path = self.settings.portfolio_file
        if self.settings.simulation and not path.is_file():
            return Path("config/portfolio.example.toml")
        return path

    def _build_market(self) -> MarketFeedback:
        catalog = AssetCatalog.load(self.settings.market_assets_file)
        if self.settings.simulation:
            sim = SimulatedPrices(
                session_symbols={a.symbol for a in catalog.assets.values() if not a.around_the_clock},
                bases={a.symbol: 4.0 for a in catalog.assets.values() if a.measure == "diff"},
            )
            router = ProviderRouter({"yahoo": sim, "binance": sim})
        else:
            # Yahoo rejects obvious bot user agents; its client gets a generic one.
            self.market_http = httpx.AsyncClient(
                timeout=httpx.Timeout(20.0, connect=10.0), headers={"User-Agent": "Mozilla/5.0"}
            )
            router = ProviderRouter({"yahoo": YahooChartProvider(self.market_http), "binance": BinanceProvider(self.http)})
        windows = list(self.settings.reaction_windows)
        self.price_router = router
        tracker = ReactionTracker(self.db, router, windows)
        stats = ImpactStats(
            self.db, windows=windows, z_threshold=self.settings.impact_z,
            max_adjust=self.settings.impact_max_adjust, prior_events=self.settings.impact_prior_events,
        )
        return MarketFeedback(catalog, tracker, stats)

    # --- health -----------------------------------------------------------------

    def health_status(self) -> tuple[bool, dict]:
        poll_age = self.metrics.age("last_poll_ok")
        tg_age = self.metrics.age("last_telegram_ok")
        db_ok = True
        try:
            self.db.ping()
        except Exception:
            db_ok = False
        starting = time.time() - self.metrics.started_at < 120  # first polls may still be in flight
        polls_ok = (poll_age is not None and poll_age < 600) or (poll_age is None and starting)
        ok = db_ok and tg_age is not None and tg_age < 180 and polls_ok
        return ok, {
            "status": "ok" if ok else "degraded",
            "db": db_ok,
            "telegram_last_ok_seconds": round(tg_age) if tg_age is not None else None,
            "source_last_ok_seconds": round(poll_age) if poll_age is not None else None,
            "sources": len(self.sources),
            "ai": self.settings.llm_model if self.ai else None,
            "metrics": self.metrics.snapshot(),
        }

    # --- loops --------------------------------------------------------------------

    async def poll_source(self, source: Source) -> None:
        info = source.info
        backoff = info.interval
        await asyncio.sleep(random.uniform(0, min(5.0, info.interval)))  # spread the first burst
        while not self._stop.is_set():
            if not self.prefs.current.source_enabled(info.id):
                await self._sleep(info.interval)
                continue
            row = self.db.source_state(info.id)
            state = SourceState(etag=row["etag"], last_modified=row["last_modified"], cursor=row["cursor"])
            started = time.monotonic()
            try:
                result = await source.fetch(self.http, state)
                async with self._process_lock:
                    seed = not row["seeded"] and not isinstance(source, SimulatorSource)
                    alerts, _ = await self.pipeline.process(result.items, seed=seed)
                    self.db.save_source_ok(
                        info.id,
                        etag=result.state.etag,
                        last_modified=result.state.last_modified,
                        cursor=result.state.cursor,
                        new_items=len(result.items),
                    )
                if alerts:
                    await self.notifier.deliver(alerts)
                self.metrics.touch("last_poll_ok")
                self.metrics.inc("polls_ok")
                self.metrics.set(f"poll_latency_ms_{info.id}", round((time.monotonic() - started) * 1000))
                backoff = info.interval
            except Exception as exc:  # one broken source must never stop the others
                self.metrics.inc("polls_failed")
                self.db.save_source_error(info.id, f"{type(exc).__name__}: {exc}")
                backoff = min(backoff * 2, MAX_BACKOFF)
                log.warning("poll failed", extra={"source": info.id, "error": f"{type(exc).__name__}: {exc}"[:300]})
            if isinstance(source, SimulatorSource) and source.exhausted:
                log.info("simulation finished")
                return
            await self._sleep(backoff)

    async def updates_loop(self) -> None:
        offset: int | None = None
        while not self._stop.is_set():
            try:
                updates = await self.telegram.get_updates(offset, timeout=50)
                self.metrics.touch("last_telegram_ok")
                for update in updates:
                    offset = update["update_id"] + 1
                    try:
                        await self.bot.handle_update(update)
                    except Exception:
                        log.exception("update handling failed")
            except TelegramError as exc:
                log.error("telegram getUpdates failed", extra={"error": str(exc)})
                if exc.code in (401, 404):
                    log.critical("bot token rejected by Telegram; check TELEGRAM_BOT_TOKEN")
                await self._sleep(10)
            except Exception:
                log.exception("updates loop error")
                await self._sleep(10)

    async def housekeeping_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.notifier.flush_deferred()
                if not self.settings.simulation:
                    await self.impact_weekly()
                    await self.costs_weekly()
                    await self.send_digests()
                    reminder = review.check(self.db, self.settings.data_dir / "analytics.db")
                    if reminder:
                        await self.notifier.send_text(reminder, silent=True)
                pruned = self.db.prune(timedelta(days=14))
                if pruned:
                    log.info("pruned old items", extra={"count": pruned})
                self.metrics.set("deferred", self.db.deferred_count())
            except Exception:
                log.exception("housekeeping failed")
            await self._sleep(60)

    async def market_loop(self) -> None:
        """Measures due market reactions once a minute."""
        assert self.market is not None
        while not self._stop.is_set():
            try:
                done = await self.market.tracker.process_due()
                if done:
                    self.market.stats.invalidate()
                    self.metrics.inc("reactions_measured", done)
                self.metrics.set("reactions_pending", self.market.tracker.pending_count())
                if self.impact is not None:
                    measured = await self.impact.process_due()
                    if measured:
                        self.metrics.inc("alert_impact_measured", measured)
            except Exception:
                log.exception("market loop failed")
            await self._sleep(60)

    async def price_loop(self) -> None:
        """Once a minute: a sharp move of a watched asset is urgent by itself, whatever caused it."""
        assert self.price_watch is not None
        while not self._stop.is_set():
            try:
                await self.check_prices()
            except Exception:
                log.exception("price watch failed")
            await self._sleep(60)

    async def check_prices(self) -> int:
        prefs = self.prefs.current
        if not prefs.urgent_enabled or not prefs.price_alerts:
            return 0
        moves = await self.price_watch.check(self.urgent.watched(prefs.urgent_assets), prefs.price_thresholds)
        if not moves:
            return 0
        now = datetime.now(timezone.utc)
        text = format_moves(moves, likely_causes(self.db, self.urgent, moves, now), tz=self.settings.timezone)
        if await self.notifier.send_price_alert(text, asset=moves[0].symbol, at=now):
            self.price_watch.commit(moves)
        return len(moves)

    def _track_impact(self, alert, sent_at: datetime | None = None) -> None:
        """After an urgent market alert: measure what the price really did (market/alert_impact.py)."""
        if self.impact is None or alert.channel != "market" or not alert.assets:
            return
        self.impact.schedule(item_id=alert.item.id, title=alert.headline or alert.item.title, url=alert.item.url,
                             event_type=alert.event_type, label=alert.label, sent_at=sent_at or datetime.now(timezone.utc),
                             assets=self.urgent.watched(alert.assets))

    def backfill_impact(self) -> int:
        """Urgent alerts sent before this version (the bot keeps news 14 days): measure them as well."""
        if self.impact is None:
            return 0
        added = 0
        rows = self.db.query("SELECT id, title, url, event_type, notified_at FROM items WHERE severity = 'urgent' "
                             "AND notified_at IS NOT NULL AND event_type LIKE 'urgent:%'")
        prefs = self.prefs.current
        for row in rows:
            signal = self.urgent.evaluate(row["title"], row["title"], prefs.urgent_assets)
            assets = self.urgent.watched(signal.assets if signal else prefs.urgent_assets)
            label = signal.type.label_uk if signal else ""
            added += self.impact.schedule(item_id=row["id"], title=row["title"], url=row["url"] or "",
                                          event_type=row["event_type"], label=label,
                                          sent_at=datetime.fromisoformat(row["notified_at"]), assets=assets)
        return added

    async def impact_weekly(self) -> None:
        """Once a week (/report weekly): what the urgent alerts of the last 7 days really did to prices."""
        from .bot.report_commands import report_text

        if self.impact is None:
            return
        prefs = self.prefs.current
        now = datetime.now(ZoneInfo(self.settings.timezone))
        week = f"{now.isocalendar().year}-W{now.isocalendar().week}"
        if not prefs.impact_weekly or now.weekday() != prefs.impact_weekly_day \
                or now.strftime("%H:%M") < prefs.impact_weekly_time or self.db.get_json("impact:weekly") == week:
            return
        self.db.set_json("impact:weekly", week)
        since = datetime.now(timezone.utc) - timedelta(days=7)
        text = report_text(self.impact.summary(since), self.impact.rows(since), "за тиждень",
                           prefs.impact_thresholds, tz=self.settings.timezone, limit=5)
        await self.notifier.send_text(text, silent=True)

    async def costs_weekly(self) -> None:
        """Once a week (/costs weekly): tokens and dollars the AI spent in the last 7 days (data/usage.jsonl)."""
        prefs = self.prefs.current
        now = datetime.now(ZoneInfo(self.settings.timezone))
        week = f"{now.isocalendar().year}-W{now.isocalendar().week}"
        if not prefs.cost_weekly or now.weekday() != prefs.cost_weekly_day \
                or now.strftime("%H:%M") < prefs.cost_weekly_time or self.db.get_json("costs:weekly") == week:
            return
        self.db.set_json("costs:weekly", week)
        await self.notifier.send_text(self.bot.costs_report("week"), silent=True)

    async def send_digests(self) -> None:
        """Scheduled news digests (/digest): the /news page of the digest's filter, silently."""
        from .bot import digest_commands

        prefs = self.prefs.current
        if prefs.paused or not prefs.news_enabled or not prefs.digests:
            return
        now = datetime.now(ZoneInfo(self.settings.timezone))
        for i, d in enumerate(prefs.digests):
            if not digest_commands.due(d, now):
                continue
            self.prefs.update(lambda p, i=i: p.digests[i].__setitem__("last", now.date().isoformat()))
            reply = self.bot.news_page(digest_commands.digest_filter(d))
            await self.telegram.send_message(self.settings.owner_id, "🗞 " + reply.text, silent=True,
                                             reply_markup=reply.markup())

    async def setup_menu(self) -> None:
        """The menu button opens the analytics page (not a list of commands); the bottom menu is sent once."""
        with contextlib.suppress(TelegramError):
            if self.settings.analytics_url:
                await self.telegram.set_chat_menu_button(self.settings.owner_id, {
                    "type": "web_app", "text": "Аналітика", "web_app": {"url": self.settings.analytics_url}})
            if self.db.get_json("ui:bottom_menu") != 1:
                reply = self.bot.cmd_menu("")
                await self.telegram.send_message(self.settings.owner_id, bot_texts.MENU_INTRODUCED + "\n\n" + reply.text,
                                                 silent=True, reply_markup=reply.markup())
                self.db.set_json("ui:bottom_menu", 1)

    async def portfolio_loop(self) -> None:
        """Every 6 hours: SEC CIKs for new holdings, ETF constituents older than a week."""
        assert self.portfolio is not None
        while not self._stop.is_set():
            try:
                await self.portfolio.resolve_ciks(self.http, self.cik_directory)
                await self.portfolio.refresh_etfs(self.http)
            except Exception:
                log.exception("portfolio refresh failed")
            await self._sleep(6 * 3600)

    async def _quote(self, symbol: str) -> tuple[float, str]:
        client = getattr(self, "market_http", None) or self.http
        return await yahoo_quote(client, symbol)

    async def _daily_prices(self, symbol: str, range_: str):
        client = getattr(self, "market_http", None) or self.http
        return await yahoo_daily(client, symbol, range_)

    async def chart_summary_loop(self) -> None:
        """Regular position summaries the owner subscribed to (/chart subscribe)."""
        from .bot.chart_commands import chart_caption, summary_text

        assert self.charts is not None
        tz = ZoneInfo(self.settings.timezone)
        while not self._stop.is_set():
            try:
                now = datetime.now(tz)
                if self.charts.due(now, self.db.get_json("charts:last_summary")) and not self.prefs.current.paused:
                    self.db.set_json("charts:last_summary", now.date().isoformat())
                    tickers = self.charts.summary_tickers()
                    rows = await self.charts.summary_rows(self.charts.held_tickers())
                    if rows:
                        await self.notifier.send_text(summary_text(rows), silent=True)
                    for ticker in tickers[:5]:
                        try:
                            png, data, notes = await self.charts.chart(ticker)
                            await self.telegram.send_photo(self.settings.owner_id, png, chart_caption(data, notes))
                        except Exception:
                            log.warning("summary chart failed", extra={"error": "chart"})  # no ticker in logs
            except Exception:
                log.exception("chart summary failed")
            await self._sleep(300)

    async def target_loop(self) -> None:
        """Every 10 minutes: a message when a price crosses one of the owner's /target levels."""
        assert self.charts is not None
        while not self._stop.is_set():
            try:
                for ticker, levels in self.charts.all_targets().items():
                    holding = self.portfolio.portfolio().get(ticker) if self.portfolio else None
                    try:
                        price, currency = await self._quote(holding.symbol if holding else ticker)
                    except Exception:
                        continue
                    for level, direction in self.charts.target_crossings(ticker, price):
                        arrow = "⬆️ вище" if direction == "up" else "⬇️ нижче"
                        await self.notifier.send_text(
                            bot_texts.TARGET_HIT.format(ticker=html.escape(ticker), level=f"{level:g}", arrow=arrow,
                                                        price=f"{price:,.2f}", currency=html.escape(currency)),
                            silent=False)
            except Exception:
                log.exception("target check failed")  # no tickers or levels in the log
            await self._sleep(600)

    async def tax_loop(self) -> None:
        """Once a day after TAX_REMINDER_HOUR: lots passing the 3-year test soon, today, or worth waiting for."""
        assert self.tax is not None
        tz = ZoneInfo(self.settings.timezone)
        while not self._stop.is_set():
            try:
                now = datetime.now(tz)
                if now.hour >= self.settings.tax_reminder_hour and self.db.get_json("tax:reminded") != now.date().isoformat():
                    await self.send_tax_reminders(now.date())
                    self.db.set_json("tax:reminded", now.date().isoformat())
            except Exception:
                log.exception("tax reminders failed")
            await self._sleep(600)

    async def send_tax_reminders(self, today) -> int:
        assert self.tax is not None
        await self.tax.prefetch_fx(self.http, {today})
        prices: dict[str, tuple[Decimal, str]] = {}
        upcoming = self.tax.next_exemptions(today, limit=50)
        for ticker in sorted({u.lot.ticker for u in upcoming if u.days_left <= 90}):
            holding = self.portfolio.portfolio().get(ticker) if self.portfolio else None
            try:
                price, currency = await self._quote(holding.symbol if holding else ticker)
                prices[ticker] = (Decimal(str(price)), currency)
            except Exception:
                continue
        if prices:
            await self.tax.prefetch_fx(self.http, {today})
        due = self.tax.due_reminders(today, prices)
        for text in format_reminders(due):
            await self.notifier.send_text(text, silent=not text.startswith("✅"))
        self.tax.mark_sent([reminder_key(kind, up) for kind, up in due])
        return len(due)

    async def report_reminder_loop(self) -> None:
        """Monthly: ask for the broker statement on the 6th, repeat on the 10th and weekly until one arrives."""
        assert self.importer is not None
        tz = ZoneInfo(self.settings.timezone)
        while not self._stop.is_set():
            try:
                now = datetime.now(tz)
                last, missing, spans = self.importer.last_import(), self.importer.missing_before(), self.importer.coverage()
                state = report_reminders.ReminderState.from_dict(self.db.get_json("report_reminders"))
                kind, state = report_reminders.due(self.prefs.current, now, last.astimezone(tz) if last else None, state,
                                                   incomplete=missing is not None)
                if kind:
                    start, end = report_reminders.requested_period(
                        now.date(), spans[-1][1] if spans else None, incomplete=missing is not None)
                    head = bot_texts.REMINDER_HISTORY.format(day=missing.strftime("%d.%m.%Y")) if missing else \
                        bot_texts.REMINDER_FIRST if kind == "first" else bot_texts.REMINDER_REPEAT
                    await self.notifier.send_text(head + bot_texts.report_instructions(start, end), silent=False)
                self.db.set_json("report_reminders", state.to_dict())
            except Exception:
                log.exception("report reminder failed")
            await self._sleep(600)

    async def mailbox_loop(self) -> None:
        """Broker reports from the dedicated mailbox, staged like a file sent in Telegram (owner confirms)."""
        from .broker.mailbox import Mailbox

        s = self.settings
        mailbox = Mailbox(s.imap_host or "", s.imap_user or "", s.imap_password or "", folder=s.imap_folder,
                          senders=list(s.imap_senders))
        while not self._stop.is_set():
            try:
                reports = await asyncio.to_thread(mailbox.fetch)
                staged = set()
                for report in reports:
                    head = bot_texts.MAILBOX_HEAD.format(name=html.escape(report.name),
                                                         subject=html.escape(report.subject[:120]))
                    reply = self.bot.stage_reply(report.data, report.name, head)
                    await self.telegram.send_message(self.settings.owner_id, reply.text, reply_markup=reply.markup())
                    staged.add(report.uid)
                await asyncio.to_thread(mailbox.mark_read, staged)
                self.metrics.touch("last_mailbox_ok")
            except Exception as exc:  # wrong password, server down: try again later, no secrets in the log
                log.warning("mailbox check failed", extra={"error": type(exc).__name__})
            await self._sleep(s.imap_interval)

    async def _sleep(self, seconds: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, self.stop)

        me = await self.telegram.get_me()
        self.metrics.touch("last_telegram_ok")
        with contextlib.suppress(TelegramError):
            await self.telegram.set_my_commands(COMMANDS)
        if not self.settings.simulation:
            await self.setup_menu()
        log.info(
            "tripwire started",
            extra={
                "bot": me.get("username"),
                "sources": len(self.sources),
                "ai": self.settings.llm_model if self.ai else "off",
                "simulation": self.settings.simulation,
            },
        )
        if not self.settings.simulation:
            backfilled = self.backfill_impact()
            if backfilled:
                log.info("urgent alerts queued for impact measurement", extra={"count": backfilled})
        await self.health.start()
        tasks = [asyncio.create_task(self.poll_source(s), name=f"poll:{s.info.id}") for s in self.sources]
        tasks.append(asyncio.create_task(self.updates_loop(), name="updates"))
        tasks.append(asyncio.create_task(self.housekeeping_loop(), name="housekeeping"))
        if self.market is not None:
            tasks.append(asyncio.create_task(self.market_loop(), name="market"))
        if self.price_watch is not None:
            tasks.append(asyncio.create_task(self.price_loop(), name="price-watch"))
        if self.portfolio is not None and not self.settings.simulation:
            tasks.append(asyncio.create_task(self.portfolio_loop(), name="portfolio"))
        if self.tax is not None and not self.settings.simulation:
            tasks.append(asyncio.create_task(self.tax_loop(), name="tax"))
        if self.importer is not None and not self.settings.simulation:
            tasks.append(asyncio.create_task(self.report_reminder_loop(), name="report-reminders"))
        if self.charts is not None and not self.settings.simulation:
            tasks.append(asyncio.create_task(self.chart_summary_loop(), name="chart-summaries"))
            tasks.append(asyncio.create_task(self.target_loop(), name="targets"))
        if self.importer is not None and self.settings.imap_host and self.settings.imap_password \
                and not self.settings.simulation:
            tasks.append(asyncio.create_task(self.mailbox_loop(), name="mailbox"))
        await self._stop.wait()
        log.info("shutting down")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.health.stop()
        await self.http.aclose()
        await self.tg_http.aclose()
        if getattr(self, "market_http", None) is not None:
            await self.market_http.aclose()
        self.db.close()
