"""/news: everything that was not urgent, on request, with filters, paging and a translate button."""

from __future__ import annotations

import html
from zoneinfo import ZoneInfo

from ..news.archive import LEVEL_NAMES, PAGE, PERIODS, NewsFilter, NewsRow
from ..news.translate import LANGUAGES, TranslationUnavailable
from . import texts

ICONS = {"urgent": "🔴", "important": "🟠", "info": "⚪"}
IMPACT = {"yes": " · ⚡ рух ринку", "no": " · без руху ринку", "pending": " · ⏳ вимірюється", "": ""}


def esc(value: str) -> str:
    return html.escape(value, quote=False)


class NewsCommands:
    """Mixin for BotController; expects self.news (NewsArchive | None), self.translator, self.rules, self.tz."""

    def _topics(self) -> list[str]:
        return list(self.rules.topics)

    def cmd_news(self, args: str):
        from .handlers import Reply

        switch = args.lower().strip()
        if switch in ("off", "on", "вимк", "увімк"):
            return self.set_news_enabled(switch in ("on", "увімк"))
        if self.news is None:
            return Reply("Архів новин недоступний.")
        f = NewsFilter()
        for word in args.lower().split():
            if word in ("today", "сьогодні", "d"):
                f = NewsFilter(**{**f.__dict__, "period": "d"})
            elif word in ("24h", "h", "доба"):
                f = NewsFilter(**{**f.__dict__, "period": "h"})
            elif word in ("week", "тиждень", "w", "7d"):
                f = NewsFilter(**{**f.__dict__, "period": "w"})
            elif word in ("portfolio", "портфель"):
                f = NewsFilter(**{**f.__dict__, "portfolio": True})
            elif word in ("impact", "вплив"):
                f = NewsFilter(**{**f.__dict__, "impact": True})
            elif word in ("urgent", "all", "important"):
                f = NewsFilter(**{**f.__dict__, "level": {"urgent": "u", "all": "a", "important": "i"}[word]})
            elif word in self.rules.topics:
                f = NewsFilter(**{**f.__dict__, "topic": self._topics().index(word)})
            else:
                raise ValueError("Формат: /news [today|24h|week] [urgent|important|all] [portfolio] [impact] [тема]")
        return self.news_page(f)

    def set_news_enabled(self, on: bool):
        from .handlers import Reply

        self.prefs.update(lambda p: setattr(p, "news_enabled", on))
        return Reply(texts.NEWS_ON if on else texts.NEWS_OFF, [[self.news_toggle_button("reply")]])

    def news_toggle_button(self, back: str = "settings") -> tuple[str, str]:
        """A button that flips news on/off and redraws `back`: settings, news (the menu section) or reply."""
        label = "🔕 Вимкнути новини" if self.prefs.current.news_enabled else "🔔 Увімкнути новини"
        return label, f"news:{back}"

    def news_page(self, f: NewsFilter):
        from .handlers import Reply

        rows, total = self.news.query(f, self._topics())
        topic = self._topics()[f.topic] if f.topic is not None and f.topic < len(self._topics()) else None
        head = [f"📰 <b>Новини</b>: {PERIODS[f.period].lower()}, {LEVEL_NAMES[f.level].lower()}"]
        if topic:
            head.append(self.rules.label(topic, "uk").lower())
        if f.portfolio:
            head.append("портфель")
        if f.impact:
            head.append("лише з рухом ринку")
        lines = [", ".join(head)]
        if not rows:
            lines.append("\nНічого не знайдено. Автоматично приходять лише термінові новини; змініть період чи фільтри.")
        else:
            lines.append(f"{f.offset + 1}–{f.offset + len(rows)} з {total}\n")
            for n, row in enumerate(rows, start=1):
                lines.append(self._news_line(n, row))
        keyboard: list[list[tuple[str, str]]] = []
        if rows:
            keyboard.append([(f"🌐 {n}", f"tr:{row.id}") for n, row in enumerate(rows, start=1)])
        nav = []
        if f.offset > 0:
            nav.append(("◀ Назад", f.encode(offset=max(0, f.offset - PAGE))))
        if f.offset + len(rows) < total:
            nav.append(("Далі ▶", f.encode(offset=f.offset + PAGE)))
        if nav:
            keyboard.append(nav)
        keyboard.append([(("• " if f.period == p else "") + name, f.encode(period=p, offset=0)) for p, name in PERIODS.items()])
        keyboard.append([(("• " if f.level == lv else "") + name, f.encode(level=lv, offset=0))
                         for lv, name in LEVEL_NAMES.items()])
        keyboard.append([
            ("🗂 " + (self.rules.label(topic, "uk") if topic else "Усі теми"), f.encode("nt", offset=0)),
            (("✅" if f.portfolio else "▫️") + " Портфель", f.encode(portfolio=not f.portfolio, offset=0)),
            (("✅" if f.impact else "▫️") + " Вплив", f.encode(impact=not f.impact, offset=0)),
        ])
        return Reply("\n".join(lines)[:4000], keyboard)

    def _news_line(self, n: int, row: NewsRow) -> str:
        when = row.published_at.astimezone(ZoneInfo(self.tz)).strftime("%d.%m %H:%M")
        label = self.rules.label(row.topics[0], "uk") if row.topics else ""
        parts = [f"{n}. {ICONS.get(row.severity, '⚪')} {row.score} · {when}"]
        if label:
            parts.append(label)
        if row.portfolio:
            parts.append("💼")
        url = html.escape(row.url, quote=True)
        return (" · ".join(parts) + IMPACT.get(row.impact, "") +
                f'\n<a href="{url}">{esc(row.headline[:160])}</a> — {esc(row.source)}'
                f'{f" (+{row.more} джерел)" if row.more else ""}\n')

    def topics_page(self, data: str):
        from .handlers import Reply

        f = NewsFilter.decode("nw" + data[2:])
        rows = [[("Усі теми", f.encode(topic=None, offset=0))]]
        for i, topic in enumerate(self._topics()):
            rows.append([(self.rules.label(topic, "uk"), f.encode(topic=i, offset=0))])
        return Reply("🗂 Виберіть тему:", rows)

    async def translate_callback(self, data: str):
        from .handlers import Reply

        full = data.startswith("trf:")
        item_id = data.split(":", 1)[1]
        row = self.news.item(item_id) if self.news is not None else None
        if row is None:
            return Reply("Цієї новини вже немає в архіві (зберігається 14 днів).")
        if self.translator is None:
            return Reply(texts.TRANSLATE_OFF)
        lang = self.prefs.current.translate_lang
        text = row["summary"] or ""
        note = ""
        if full:
            article = await self.translator.article_text(row["url"])
            if article:
                text = article
            else:
                note = "\n\nℹ️ Сайт не віддає повний текст (платний доступ чи захист), перекладено опис зі стрічки."
        try:
            translated = await self.translator.translate(item_id, row["title"], text, lang, full=full)
        except TranslationUnavailable as exc:
            return Reply(f"⚠️ Переклад недоступний: {esc(str(exc))}")
        url = html.escape(row["url"], quote=True)
        head, _, body = translated.partition("\n")
        message = f"🌐 <b>{esc(head.strip())}</b>\n{esc(body.strip())}{note}\n\n🔗 <a href=\"{url}\">{esc(row['source_name'] or row['source_id'])}</a>"
        keyboard = None if full else [[("📄 Повний текст", f"trf:{item_id}")]]
        return Reply(message[:4000], keyboard)

    def cmd_translate(self, args: str):
        from .handlers import Reply

        value = args.strip().lower()
        if not value:
            return Reply(f"Мова перекладу: <b>{self.prefs.current.translate_lang}</b>. Змінити: /translate "
                         + "|".join(LANGUAGES))
        if value not in LANGUAGES:
            raise ValueError("Мови: " + ", ".join(LANGUAGES))
        self.prefs.update(lambda p: setattr(p, "translate_lang", value))
        return Reply(texts.SAVED)
