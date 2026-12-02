"""The bot's menu: one message with buttons, sections a tap away, every section with a way back.

/start and /menu open the main menu. A section replaces the menu in the same message (no new messages piling up);
its buttons either open a sub-view in place ("nav:…") or run a command whose answer comes as a new message
("cmd:…", e.g. a chart). Every command still works typed, the menu only makes them findable.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import texts

if TYPE_CHECKING:
    from .handlers import Reply

BACK = ("⬅️ Меню", "nav:main")


class MenuCommands:
    def cmd_menu(self, args: str = "") -> "Reply":
        return self.menu_view("main")

    def menu_view(self, section: str) -> "Reply":
        from .handlers import Reply

        p = self.prefs.current
        analytics = [("📈 Аналітика", "webapp:" + self.analytics_url)] if getattr(self, "analytics_url", None) else []
        if section == "main":
            state = "⏸ на паузі" if p.paused else "▶️ працює"
            text = texts.MENU_MAIN.format(state=state, assets=", ".join(p.urgent_assets),
                                          threshold=p.urgent_event_threshold)
            keyboard = [
                [("⚡ Термінові", "nav:urgent"), ("📰 Новини", "nav:news")],
                [("📊 Реальний вплив", "nav:report"), *analytics],
                [("💼 Портфель", "nav:portfolio"), ("🧾 Податки", "nav:tax")],
                [("⚙️ Налаштування", "nav:settings"), ("❓ Довідка", "nav:help")],
            ]
            return Reply(text, keyboard)
        if section == "urgent":
            return Reply(texts.MENU_URGENT.format(assets=", ".join(p.urgent_assets), threshold=p.urgent_event_threshold,
                                                  ai="так" if p.urgent_ai_verify else "ні"), [
                [("🗂 Типи подій", "cmd:urgent types"), ("🕘 Останні сповіщення", "cmd:last")],
                [("🧠 Нові зразки", "cmd:urgent learn"), ("⚙️ Активи й поріг", "cmd:urgent")],
                [("📊 Чи рухалась ціна", "nav:report"), BACK]])
        if section == "news":
            return Reply(texts.MENU_NEWS, [
                [("За 24 год", "cmd:news 24h"), ("Сьогодні", "cmd:news today"), ("Тиждень", "cmd:news week")],
                [("💼 Про портфель", "cmd:news week portfolio"), ("⚡ Із рухом ринку", "cmd:news week impact")],
                [("🗂 Теми", "nav:topics"), ("📡 Джерела", "nav:sources")],
                [("🗞 Добірки за розкладом", "cmd:digest"), BACK]])
        if section == "report":
            reply = self.cmd_report("month") if getattr(self, "impact", None) is not None else Reply(texts.IMPACT_OFF)
            keyboard = list(reply.keyboard or [])
            keyboard.append([BACK])
            return Reply(reply.text, keyboard)
        if section == "portfolio":
            return Reply(texts.MENU_PORTFOLIO, [
                [("📋 Позиції", "cmd:portfolio"), ("📊 Зведення", "cmd:summary")],
                [("📥 Імпорт виписки", "cmd:import"), ("🗄 Файли", "cmd:files")],
                [("⚡ Вплив новин на ринок", "cmd:impact"), BACK]])
        if section == "tax":
            return Reply(texts.MENU_TAX, [
                [("📋 Лоти й 3-річний тест", "cmd:lots"), ("🧾 Річний звіт", "cmd:taxreport")],
                [("ℹ️ Довідка про податки", "cmd:taxhelp"), BACK]])
        if section == "settings":
            reply = self.settings_view()
            return Reply(reply.text, [*(reply.keyboard or []), [BACK]])
        if section == "topics":
            reply = self.topics_view()
            return Reply(reply.text, [*(reply.keyboard or []), [BACK]])
        if section == "sources":
            reply = self.sources_view()
            return Reply(reply.text, [*(reply.keyboard or []), [BACK]])
        if section == "help":
            return Reply(texts.MENU_HELP, [[("📖 Повна довідка", "cmd:help"), BACK]])
        return self.menu_view("main")
