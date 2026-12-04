"""Bot commands and inline keyboards. Only the owner's private chat is served; everyone else is ignored."""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from ..models import Affects, Alert, NewsItem, Severity
from ..news.archive import NewsFilter
from ..monitoring.metrics import Metrics
from ..pipeline.rules import RuleBook
from ..preferences import Preferences
from ..sources.base import SourceInfo
from ..storage import Database, PreferencesStore
from . import texts
from .portfolio_commands import PortfolioCommands
from .broker_commands import BrokerCommands
from .chart_commands import ChartCommands
from .urgent_commands import UrgentCommands
from .analytics_commands import AnalyticsCommands
from .report_commands import ReportCommands
from .menu import MenuCommands
from .costs_commands import CostsCommands
from .digest_commands import DigestCommands
from .news_commands import NewsCommands
from .tax_commands import TaxCommands

log = logging.getLogger(__name__)

_LIST_FIELDS = {"assets": "assets", "keywords": "keywords", "regions": "regions"}
_QUIET_RE = re.compile(r"^(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})$")


def esc(value: str) -> str:
    return html.escape(value, quote=False)


@dataclass
class Reply:
    text: str
    keyboard: list[list[tuple[str, str]]] | None = None  # rows of (label, callback data, "url:…" or "webapp:…")
    photo: bytes | None = None  # PNG; the text becomes its caption
    bottom: list[list[str]] | None = None  # a reply keyboard in place of the phone's keyboard (the bottom menu)

    def markup(self) -> dict | None:
        if not self.keyboard and self.bottom:
            return {"keyboard": [[{"text": label} for label in row] for row in self.bottom], "resize_keyboard": True,
                    "is_persistent": True, "input_field_placeholder": "Оберіть розділ у меню нижче"}
        if not self.keyboard:
            return None

        def button(label: str, data: str) -> dict:
            if data.startswith("url:"):
                return {"text": label, "url": data[4:]}
            if data.startswith("webapp:"):  # a Telegram Mini App (private chats only, which is all this bot has)
                return {"text": label, "web_app": {"url": data[7:]}}
            return {"text": label, "callback_data": data}

        return {"inline_keyboard": [[button(label, data) for label, data in row] for row in self.keyboard]}


class BotController(CostsCommands, DigestCommands, MenuCommands, ReportCommands, AnalyticsCommands, BrokerCommands, ChartCommands, UrgentCommands, NewsCommands, PortfolioCommands,
                    TaxCommands):
    def __init__(
        self,
        *,
        telegram: Any,
        owner_id: int,
        prefs: PreferencesStore,
        db: Database,
        rules: RuleBook,
        sources: list[SourceInfo],
        metrics: Metrics,
        tz: str,
        ai_model: str | None,
        ai_budget: float,
        send_test: Callable[[], Awaitable[None]] | None = None,
        market: Any = None,
        portfolio: Any = None,
        http: Any = None,
        tax: Any = None,
        quote: Callable[[str], Awaitable[tuple[float, str]]] | None = None,
        importer: Any = None,
        charts: Any = None,
        news: Any = None,
        translator: Any = None,
        urgent: Any = None,
        analytics_url: str | None = None,
        analytics_link: Callable[[], str] | None = None,
        impact: Any = None,
    ):
        self.telegram = telegram
        self.owner_id = owner_id
        self.prefs = prefs
        self.db = db
        self.rules = rules
        self.sources = sources
        self.metrics = metrics
        self.tz = tz
        self.ai_model = ai_model
        self.ai_budget = ai_budget
        self.send_test = send_test
        self.market = market  # market.feedback.MarketFeedback or None
        self.portfolio = portfolio  # portfolio.service.PortfolioService or None (no PRIVATE_DATA_KEY)
        self.http = http
        self.tax = tax  # tax.service.TaxService or None
        self.quote = quote  # latest price lookup for /whatif
        self.importer = importer  # broker.importer.BrokerImporter or None
        self.charts = charts  # charts.service.ChartService or None
        self.news = news  # news.archive.NewsArchive or None
        self.translator = translator  # news.translate.Translator or None (no API key)
        self.urgent = urgent  # urgent.filter.UrgentFilter: what can be urgent
        self.analytics_url = analytics_url  # the analytics page (HTTPS) or None
        self.analytics_link = analytics_link  # () -> a personal link token for a browser
        self.impact = impact  # market.alert_impact.AlertImpact or None (market feedback off)

    # --- update dispatch ---------------------------------------------------

    def is_owner_update(self, update: dict) -> bool:
        if "message" in update:
            msg = update["message"]
            return msg.get("from", {}).get("id") == self.owner_id and msg.get("chat", {}).get("type") == "private"
        if "callback_query" in update:
            return update["callback_query"].get("from", {}).get("id") == self.owner_id
        return False

    async def handle_update(self, update: dict) -> None:
        if not self.is_owner_update(update):
            self.metrics.inc("updates_ignored")
            return  # silent: strangers get no reply at all
        self.metrics.inc("updates_handled")
        if "callback_query" in update:
            await self._handle_callback(update["callback_query"])
            return
        message = update["message"]
        if message.get("document"):
            try:
                reply = await self.handle_document(message)
            except ValueError as exc:
                reply = Reply(texts.BAD_INPUT.format(error=esc(str(exc))))
            await self.telegram.send_message(self.owner_id, reply.text, reply_markup=reply.markup())
            return
        text = (message.get("text") or "").strip()
        if not text:
            return
        reply = await self.handle_command(text)
        if reply is None:
            return
        if reply.photo is not None:
            await self.telegram.send_photo(self.owner_id, reply.photo, reply.text, reply_markup=reply.markup())
        else:
            await self.telegram.send_message(self.owner_id, reply.text, reply_markup=reply.markup())

    async def _handle_callback(self, query: dict) -> None:
        data = query.get("data", "")
        if data.startswith("cmd:"):  # a menu button that runs a command: its answer comes as a new message
            await self.telegram.answer_callback(query["id"])
            reply = await self.handle_command("/" + data[4:])
            if reply is not None:
                if reply.photo is not None:
                    await self.telegram.send_photo(self.owner_id, reply.photo, reply.text, reply_markup=reply.markup())
                else:
                    await self.telegram.send_message(self.owner_id, reply.text, reply_markup=reply.markup())
            return
        if data.startswith(("tr:", "trf:")):  # a translation arrives as a new message under the list
            await self.telegram.answer_callback(query["id"], "Перекладаю…")
            reply = await self.translate_callback(data)
            await self.telegram.send_message(self.owner_id, reply.text, reply_markup=reply.markup())
            return
        reply = self.handle_callback_data(data)
        await self.telegram.answer_callback(query["id"])
        message = query.get("message") or {}
        if reply is not None and message.get("message_id"):
            await self.telegram.edit_message(self.owner_id, message["message_id"], reply.text, reply.markup())

    # --- commands ------------------------------------------------------------

    async def handle_command(self, text: str) -> Reply | None:
        if not text.startswith("/"):
            section = self.button_section(text)  # a tap on the bottom menu arrives as its label
            if section is not None:
                return self.menu_view(section)
            return Reply(texts.UNKNOWN, bottom=self.bottom_menu())
        command, _, args = text.partition(" ")
        command = command[1:].split("@")[0].lower()
        args = args.strip()
        handler = getattr(self, f"cmd_{command}", None)
        if handler is None:
            return Reply(texts.UNKNOWN)
        try:
            result = handler(args)
            if hasattr(result, "__await__"):
                result = await result
            return result
        except ValueError as exc:
            return Reply(texts.BAD_INPUT.format(error=esc(str(exc))))

    def cmd_start(self, args: str) -> Reply:
        return Reply(texts.START + "\n\n" + self.menu_text(), bottom=self.bottom_menu())

    def cmd_help(self, args: str) -> Reply:
        """The help names the urgent types of the loaded rules, so it always matches what the filter does."""
        labels = [t.label_uk.lower() for t in self.urgent.types.values() if t.urgent] if self.urgent else []
        return Reply(texts.HELP.replace("{urgent_types}", esc(", ".join(labels)) or "—"))

    def cmd_settings(self, args: str) -> Reply:
        return self.settings_view()

    def settings_view(self) -> Reply:
        p = self.prefs.current
        quiet = f"{p.quiet_start}–{p.quiet_end}" if p.quiet_enabled else "вимкнено"
        urgent_mode = {"sound": "зі звуком", "silent": "тихо", "hold": "відкласти"}[p.urgent_in_quiet]
        disabled_topics = [self.rules.label(t, "uk") for t in p.topics_disabled]
        text = (
            "<b>⚙️ Налаштування</b>\n\n"
            f"Стан: {'⏸ на паузі' if p.paused else '▶️ працює'}\n"
            f"Новини (термінові, портфель, добірки): {'увімкнено' if p.news_enabled else '🔕 вимкнено'} (/news off|on)\n"
            f"Звіт про витрати ШІ: {'щотижня' if p.cost_weekly else 'вимкнено'} (/costs)\n"
            f"Термінові: події, що рухають {esc(', '.join(p.urgent_assets))}, поріг {p.urgent_event_threshold}, "
            f"без лімітів кількості (/urgent)\n"
            f"Архів /news: 🔴 ≥ {p.urgent_threshold}, 🟠 ≥ {p.important_threshold} (/thresholds)\n"
            f"Тихі години: {quiet} (терміново: {urgent_mode})\n"
            f"Мова: {p.lang}\n"
            f"ШІ: {'увімкнено' if p.ai_enabled else 'вимкнено'}"
            f"{'' if self.ai_model else ' (немає ключа API, працюють лише правила)'}\n"
            f"Вимкнені теми: {esc(', '.join(disabled_topics)) or 'немає'}\n"
            f"Вимкнені джерела: {esc(', '.join(p.sources_disabled)) or 'немає'}\n"
            f"Активи: {esc(', '.join(p.assets)) or '—'}\n"
            f"Ключові слова: {esc(', '.join(p.keywords)) or '—'}\n"
            f"Регіони: {esc(', '.join(p.regions)) or '—'}\n"
            f"Нотатки: {esc(p.notes) or '—'}"
        )
        keyboard = [
            [("⚡ Термінові", "menu:urgent"), ("🗂 Теми", "menu:topics"), ("📡 Джерела", "menu:sources")],
            [("🌙 Тихі години вкл/викл", "toggle:quiet"), ("🌐 Мова", "menu:lang")],
            [("▶️ Відновити" if p.paused else "⏸ Пауза", "toggle:pause"), ("🤖 ШІ вкл/викл", "toggle:ai")],
            [self.news_toggle_button(), ("💸 Витрати ШІ", "cmd:costs")],
        ]
        if self.analytics_url:
            keyboard.append([("📈 Відкрити аналітику", "webapp:" + self.analytics_url)])
        return Reply(text, keyboard)

    def cmd_thresholds(self, args: str) -> Reply:
        if not args:
            p = self.prefs.current
            return Reply(
                f"Пороги архіву: 🔴 ≥ <b>{p.urgent_threshold}</b>, 🟠 ≥ <b>{p.important_threshold}</b>.\n"
                "Змінити: /thresholds 80 55\n\n" + texts.THRESHOLDS_EXPLAINED.format(urgent=p.urgent_event_threshold)
            )
        parts = args.replace(",", " ").split()
        if len(parts) != 2 or not all(x.isdigit() for x in parts):
            raise ValueError("Формат: /thresholds <терміново> <важливо>, наприклад /thresholds 80 55")
        urgent, important = int(parts[0]), int(parts[1])

        def change(p: Preferences) -> None:
            p.urgent_threshold, p.important_threshold = urgent, important

        self.prefs.update(change)
        return Reply(f"{texts.SAVED} Архів: 🔴 ≥ {urgent}, 🟠 ≥ {important}. Поріг термінових сповіщень: /urgent threshold")

    def cmd_level(self, args: str) -> Reply:
        return Reply(texts.LEVEL_FIXED)

    def cmd_topics(self, args: str) -> Reply:
        return self.topics_view()

    def topics_view(self) -> Reply:
        p = self.prefs.current
        rows = []
        for topic in self.rules.topics.values():
            mark = "✅" if p.topic_enabled(topic.id) else "▫️"
            rows.append([(f"{mark} {topic.label_uk}", f"topic:{topic.id}")])
        rows.append([("⬅️ Назад", "menu:settings")])
        return Reply("<b>🗂 Теми</b>\nНатисніть, щоб увімкнути чи вимкнути.", rows)

    def cmd_sources(self, args: str) -> Reply:
        return self.sources_view()

    def sources_view(self) -> Reply:
        p = self.prefs.current
        states = {s["source_id"]: s for s in self.db.all_source_states()}
        rows = []
        for info in self.sources:
            mark = "✅" if p.source_enabled(info.id) else "▫️"
            health = "⚠️" if states.get(info.id, {}).get("error_count", 0) >= 3 else ""
            rows.append([(f"{mark} {info.name} {health}".strip(), f"src:{info.id}")])
        rows.append([("⬅️ Назад", "menu:settings")])
        return Reply("<b>📡 Джерела</b>\nНатисніть, щоб увімкнути чи вимкнути. ⚠️ означає помилки опитування.", rows)

    def cmd_quiet(self, args: str) -> Reply:
        value = args.strip().lower()
        if not value:
            p = self.prefs.current
            state = f"{p.quiet_start}–{p.quiet_end}" if p.quiet_enabled else "вимкнено"
            return Reply(
                f"Тихі години: <b>{state}</b>, терміново: <b>{p.urgent_in_quiet}</b>.\n"
                "Змінити: /quiet 23:00-07:30 · /quiet off · /quiet on · /quiet urgent sound|silent|hold"
            )
        if value in ("off", "on"):
            self.prefs.update(lambda p: setattr(p, "quiet_enabled", value == "on"))
            return Reply(texts.SAVED)
        if value.startswith("urgent"):
            mode = value.removeprefix("urgent").strip()
            if mode not in ("sound", "silent", "hold"):
                raise ValueError("Формат: /quiet urgent sound|silent|hold")
            self.prefs.update(lambda p: setattr(p, "urgent_in_quiet", mode))
            return Reply(texts.SAVED)
        match = _QUIET_RE.match(value)
        if not match:
            raise ValueError("Формат: /quiet 23:00-07:30")
        start, end = match.groups()
        start, end = start.zfill(5), end.zfill(5)

        def change(p: Preferences) -> None:
            p.quiet_start, p.quiet_end, p.quiet_enabled = start, end, True

        self.prefs.update(change)
        return Reply(f"{texts.SAVED} Тихі години {start}–{end}.")

    def cmd_lang(self, args: str) -> Reply:
        value = args.strip().lower()
        if not value:
            return Reply("Мова сповіщень:", [[("Українська", "lang:uk"), ("English", "lang:en")]])
        self.prefs.update(lambda p: setattr(p, "lang", value))
        return Reply(texts.SAVED)

    def _list_command(self, field: str, args: str) -> Reply:
        current: list[str] = getattr(self.prefs.current, field)
        action, _, rest = args.partition(" ")
        action = action.lower()
        values = [v.strip() for v in rest.split(",") if v.strip()]
        if not action:
            return Reply(f"<b>{field}</b>: {esc(', '.join(current)) or '—'}\nЗмінити: /{field} add A, B · /{field} remove A")
        if action not in ("add", "remove") or not values:
            raise ValueError(f"Формат: /{field} add A, B або /{field} remove A")

        def change(p: Preferences) -> None:
            items: list[str] = getattr(p, field)
            if action == "add":
                items.extend(v for v in values if v.lower() not in {i.lower() for i in items})
            else:
                lowered = {v.lower() for v in values}
                setattr(p, field, [i for i in items if i.lower() not in lowered])

        updated = self.prefs.update(change)
        return Reply(f"{texts.SAVED} {field}: {esc(', '.join(getattr(updated, field))) or '—'}")

    def cmd_assets(self, args: str) -> Reply:
        return self._list_command("assets", args)

    def cmd_keywords(self, args: str) -> Reply:
        return self._list_command("keywords", args)

    def cmd_regions(self, args: str) -> Reply:
        return self._list_command("regions", args)

    def cmd_notes(self, args: str) -> Reply:
        if not args:
            return Reply(f"Нотатки: {esc(self.prefs.current.notes) or '—'}\nЗмінити: /notes текст · очистити: /notes -")
        value = "" if args == "-" else args[:500]
        self.prefs.update(lambda p: setattr(p, "notes", value))
        return Reply(texts.SAVED)

    def cmd_ai(self, args: str) -> Reply:
        value = args.lower()
        if value not in ("on", "off"):
            raise ValueError("Формат: /ai on або /ai off")
        self.prefs.update(lambda p: setattr(p, "ai_enabled", value == "on"))
        note = "" if self.ai_model else " Ключ API не задано, тож працюють лише правила."
        return Reply(texts.SAVED + note)

    def cmd_pause(self, args: str) -> Reply:
        self.prefs.update(lambda p: setattr(p, "paused", True))
        return Reply("⏸ Сповіщення призупинено. Новини й далі збираються. /resume щоб відновити.")

    def cmd_resume(self, args: str) -> Reply:
        self.prefs.update(lambda p: setattr(p, "paused", False))
        return Reply("▶️ Сповіщення відновлено.")

    def cmd_reset(self, args: str) -> Reply:
        self.prefs.reset_to_profile()
        return Reply("♻️ Налаштування повернуто з profile.toml.")

    def cmd_last(self, args: str) -> Reply:
        rows = self.db.recent_alerts(10)
        if not rows:
            return Reply("Сповіщень ще не було.")
        lines = ["<b>Останні сповіщення</b>"]
        for row in rows:
            icon = "🔴" if row["severity"] == Severity.URGENT.key else "🟠"
            url = html.escape(row["url"], quote=True)
            lines.append(f'{icon} {row["score"]} · <a href="{url}">{esc(row["title"][:120])}</a>')
        return Reply("\n".join(lines))

    def cmd_status(self, args: str) -> Reply:
        now = datetime.now(timezone.utc)
        counts = self.db.counts_since(now - timedelta(hours=24))
        uptime = timedelta(seconds=int(now.timestamp() - self.metrics.started_at))
        lines = [
            "<b>📈 Стан</b>",
            f"Працює: {uptime}",
            f"За 24 год: новин {counts['total']}, сповіщень {counts['sent']}",
            f"Відкладено (тихі години): {self.db.deferred_count()}",
        ]
        if self.ai_model:
            today = self.db.ai_spend_today(now.strftime("%Y-%m-%d"))
            month_usd, month_calls = self.db.ai_spend_month(now.strftime("%Y-%m"))
            lines.append(
                f"ШІ ({esc(self.ai_model)}): сьогодні ${today:.3f} з ${self.ai_budget:.2f}, "
                f"за місяць ${month_usd:.2f} ({month_calls} запитів)"
            )
        else:
            lines.append("ШІ: ключ не задано, працюють лише правила")
        lines.append("\n<b>Джерела</b>")
        states = {s["source_id"]: s for s in self.db.all_source_states()}
        prefs = self.prefs.current
        for info in self.sources:
            state = states.get(info.id, {})
            if not prefs.source_enabled(info.id):
                mark = "▫️"
            elif state.get("error_count", 0) >= 3:
                mark = "⚠️"
            elif state.get("last_ok"):
                mark = "✅"
            else:
                mark = "⏳"
            age = ""
            if state.get("last_ok"):
                secs = int((now - datetime.fromisoformat(state["last_ok"])).total_seconds())
                age = f" · {secs} с тому"
            lines.append(f"{mark} {esc(info.name)}{age}")
        return Reply("\n".join(lines))

    def cmd_impact(self, args: str) -> Reply:
        if self.market is None:
            return Reply(texts.IMPACT_OFF)
        stats = self.market.stats
        if args.strip().lower() == "recent":
            return self._impact_recent()
        snap = stats.snapshot()
        total = snap.total
        lines = [
            "<b>📊 Реальний вплив новин на ринок</b>",
            f"Вплив = рух ≥ {stats.z_threshold:g} типових коливань для цієї години доби "
            f"у вікнах {', '.join(stats.primary_windows)}.",
            f"Виміряно подій: {total.measured}, з впливом: {total.impactful}"
            + (f" ({total.rate:.0%})" if total.measured else ""),
            f"Очікують вимірювання: {snap.pending} · перекриті іншими подіями: {snap.overlapped}",
        ]
        if total.measured < 5:
            lines.append("\nДаних ще замало: пороги працюють за правилами, статистика додаватиметься поступово.")
        rows = stats.adjustments_table()
        for kind, title in (("type", "Типи подій"), ("source", "Джерела")):
            group = [(g, adj) for k, g, adj in rows if k == kind]
            if not group:
                continue
            lines.append(f"\n<b>{title}</b> (вплив / виміряно, середній |z|, поправка до оцінки)")
            for g, adj in group[:15]:
                name = self.rules.label(g.key, "uk") if kind == "type" else self._source_name(g.key)
                lines.append(f"{esc(name)}: {g.impactful}/{g.measured} ({g.rate:.0%}), |z| {g.mean_abs_z:.1f}, {adj:+d}")
        lines.append("\n" + texts.IMPACT_FOOTER)
        return Reply("\n".join(lines))

    def _impact_recent(self) -> Reply:
        rows = self.market.tracker.recent(15)
        if not rows:
            return Reply("Вимірювань ще не було.")
        lines = ["<b>Останні вимірювання</b>"]
        thr = self.market.stats.z_threshold
        for r in rows:
            if r["status"] == "ok":
                move = f"{r['move'] * 100:+.0f} б.п." if r["measure"] == "diff" else f"{r['move']:+.2f}%"
                mark = "⚡" if abs(r["z"]) >= thr else "·"
                detail = f"{move}, z {r['z']:+.1f} {mark}"
            else:
                detail = texts.REACTION_STATUS.get(r["status"], r["status"])
            lines.append(f"{esc(r['asset_label'])} {r['win']}: {detail} — {esc(r['title'][:70])}")
        return Reply("\n".join(lines))

    def _source_name(self, source_id: str) -> str:
        return next((s.name for s in self.sources if s.id == source_id), source_id)

    async def cmd_test(self, args: str) -> Reply | None:
        if self.send_test is None:
            return Reply("Тест недоступний.")
        await self.send_test()
        return None

    # --- callbacks -------------------------------------------------------------

    def handle_callback_data(self, data: str) -> Reply | None:
        kind, _, value = data.partition(":")
        if kind == "imp":
            action, _, pending_id = value.partition(":")
            return self.import_callback(action, pending_id)
        if kind == "nw" and self.news is not None:
            try:
                return self.news_page(NewsFilter.decode(data))
            except ValueError:
                return None
        if kind == "nt" and self.news is not None:
            return self.topics_page(data)
        if kind == "menu":
            if value in ("urgent", "crypto"):
                return self.cmd_urgent("")
            return {"topics": self.topics_view, "sources": self.sources_view, "settings": self.settings_view}.get(
                value, self.settings_view
            )() if value != "lang" else self.cmd_lang("")
        if kind == "topic" and value in self.rules.topics:
            self.prefs.update(lambda p: _toggle(p.topics_disabled, value))
            return self.topics_view()
        if kind == "src" and any(s.id == value for s in self.sources):
            self.prefs.update(lambda p: _toggle(p.sources_disabled, value))
            return self.sources_view()
        if kind == "lang" and value in ("uk", "en"):
            self.prefs.update(lambda p: setattr(p, "lang", value))
            return self.settings_view()
        if kind == "nav":
            return self.menu_view(value)
        if kind == "rep":
            reply = self.cmd_report(value)
            return Reply(reply.text, [*(reply.keyboard or []), [("⬅️ Меню", "nav:main")]])
        if kind == "learn" and self.urgent is not None:
            action, _, n = value.partition(":")
            try:
                done = self._urgent_learn(f"{action} {n}")
            except (ValueError, IndexError):
                done = Reply("Список змінився, ось новий.")
            fresh = self._urgent_learn("")  # the list is redrawn, so the numbers on the buttons stay right
            return Reply(done.text + "\n\n" + fresh.text, fresh.keyboard)
        if kind == "news" and value in ("settings", "news", "reply"):
            reply = self.set_news_enabled(not self.prefs.current.news_enabled)
            return reply if value == "reply" else self.menu_view(value)
        if kind == "toggle":
            field = {"quiet": "quiet_enabled", "pause": "paused", "ai": "ai_enabled"}.get(value)
            if field:
                self.prefs.update(lambda p: setattr(p, field, not getattr(p, field)))
            return self.settings_view()
        return None


def _toggle(items: list[str], value: str) -> None:
    if value in items:
        items.remove(value)
    else:
        items.append(value)


def sample_alerts() -> list[Alert]:
    """Two synthetic alerts for /test: shows both levels and the format, touches no source."""
    now = datetime.now(timezone.utc)

    def item(title: str, url: str) -> NewsItem:
        return NewsItem(
            id="test", source_id="test", source_name="Tripwire (тест)", title=title, summary="", url=url,
            published_at=now, fetched_at=now, official=True, weight=1.0,
        )

    return [
        Alert(
            item=item("Test urgent", "https://example.com/test-urgent"),
            score=92,
            severity=Severity.URGENT,
            topics=["tariffs_trade"],
            headline="ТЕСТ: США запровадили 25% мита на весь імпорт з ЄС",
            summary="Це пробне сповіщення найвищого рівня, воно приходить зі звуком. "
            "Справжні сповіщення містять суть події у 2–3 реченнях і посилання на першоджерело.",
            affects=Affects(markets=["Акції ЄС", "Акції США"], currencies=["EUR", "USD"], sectors=["Авто"]),
            profile_impact="Можливе послаблення EUR щодо USD впливає на ваші заощадження в євро.",
            extra_sources=2,
            ai_used=True,
            original_language=False,
        ),
        Alert(
            item=item("Test important", "https://example.com/test-important"),
            score=63,
            severity=Severity.IMPORTANT,
            topics=["central_banks"],
            headline="ТЕСТ: ЄЦБ залишив ставки без змін",
            summary="Це пробне тихе сповіщення рівня «важливо».",
            affects=Affects(currencies=["EUR"]),
            ai_used=True,
            original_language=False,
        ),
    ]
