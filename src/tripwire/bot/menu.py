"""The bot's menu: a keyboard at the bottom of the chat (in place of the phone's keyboard) with the sections.

A tap on a section sends its label; the bot answers with that section: a short description and buttons under it
that open a sub-view in place ("nav:…") or run a command whose answer comes as a new message ("cmd:…"). The menu
button left of the input field opens the analytics page as a Telegram Mini App instead of a list of commands
(app.py). Every command still works typed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import texts

if TYPE_CHECKING:
    from .handlers import Reply

BACK = ("⬅️ Меню", "nav:main")  # old messages may still carry it

BUTTONS = {
    "⚡ Термінові": "urgent", "📰 Новини": "news",
    "📊 Реальний вплив": "report", "📈 Аналітика": "analytics",
    "💼 Портфель": "portfolio", "🧾 Податки": "tax",
    "⚙️ Налаштування": "settings", "❓ Довідка": "help",
}


class MenuCommands:
    def cmd_menu(self, args: str = "") -> "Reply":
        from .handlers import Reply

        return Reply(self.menu_text(), bottom=self.bottom_menu())

    def bottom_menu(self) -> list[list[str]]:
        labels = list(BUTTONS)
        return [labels[i:i + 2] for i in range(0, len(labels), 2)]

    def button_section(self, text: str) -> str | None:
        return BUTTONS.get(text.strip())

    def menu_text(self) -> str:
        p = self.prefs.current
        return texts.MENU_MAIN.format(state=self.menu_state(),
                                      assets=", ".join(p.urgent_assets), threshold=p.urgent_event_threshold)

    def menu_state(self) -> str:
        p = self.prefs.current
        state = "⏸ на паузі" if p.paused else "▶️ працює"
        return state if p.news_enabled else state + " · 🔕 новини вимкнено"

    def menu_view(self, section: str) -> "Reply":
        from .handlers import Reply

        p = self.prefs.current
        analytics = [("📈 Аналітика", "webapp:" + self.analytics_url)] if getattr(self, "analytics_url", None) else []
        if section == "main":
            state = self.menu_state()
            text = texts.MENU_MAIN.format(state=state, assets=", ".join(p.urgent_assets),
                                          threshold=p.urgent_event_threshold)
            keyboard = [
                [("⚡ Термінові", "nav:urgent"), ("📰 Новини", "nav:news")],
                [("📊 Реальний вплив", "nav:report"), *analytics],
                [("💼 Портфель", "nav:portfolio"), ("🧾 Податки", "nav:tax")],
                [("⚙️ Налаштування", "nav:settings"), ("❓ Довідка", "nav:help")],
            ]
            return Reply(text, keyboard)
        if section == "analytics":
            return self.cmd_analytics("")
        if section == "urgent":
            return Reply(texts.MENU_URGENT.format(assets=", ".join(p.urgent_assets), threshold=p.urgent_event_threshold,
                                                  ai="так" if p.urgent_ai_verify else "ні"), [
                [("🗂 Типи подій", "cmd:urgent types"), ("🕘 Останні сповіщення", "cmd:last")],
                [("🧠 Нові зразки", "cmd:urgent learn"), ("⚙️ Активи й поріг", "cmd:urgent")],
                [("📊 Чи рухалась ціна", "nav:report")]])
        if section == "news":
            return Reply(texts.MENU_NEWS, [
                [("За 24 год", "cmd:news 24h"), ("Сьогодні", "cmd:news today"), ("Тиждень", "cmd:news week")],
                [("💼 Про портфель", "cmd:news week portfolio"), ("⚡ Із рухом ринку", "cmd:news week impact")],
                [("🗂 Теми", "nav:topics"), ("📡 Джерела", "nav:sources")],
                [("🗞 Добірки за розкладом", "cmd:digest"), self.news_toggle_button("news")]])
        if section == "report":
            reply = self.cmd_report("month") if getattr(self, "impact", None) is not None else Reply(texts.IMPACT_OFF)
            return reply
        if section == "portfolio":
            return Reply(texts.MENU_PORTFOLIO, [
                [("📋 Позиції", "cmd:portfolio"), ("📊 Зведення", "cmd:summary")],
                [("📥 Імпорт виписки", "cmd:import"), ("🗄 Файли", "cmd:files")],
                [("⚡ Вплив новин на ринок", "cmd:impact")]])
        if section == "tax":
            return Reply(texts.MENU_TAX, [
                [("📋 Лоти й 3-річний тест", "cmd:lots"), ("🧾 Річний звіт", "cmd:taxreport")],
                [("ℹ️ Довідка про податки", "cmd:taxhelp")]])
        if section == "settings":
            return self.settings_view()
        if section == "topics":
            reply = self.topics_view()
            return Reply(reply.text, [*(reply.keyboard or []), [BACK]])
        if section == "sources":
            reply = self.sources_view()
            return Reply(reply.text, [*(reply.keyboard or []), [BACK]])
        if section == "help":
            return Reply(texts.MENU_HELP, [[("📖 Повна довідка", "cmd:help")]])
        return self.menu_view("main")
