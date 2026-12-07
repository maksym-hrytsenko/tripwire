"""/urgent (also /crypto): what is urgent now, the watched assets, thresholds, merging, a headline check."""

from __future__ import annotations

import html
import re

from ..market.price_watch import DEFAULT_THRESHOLD
from ..preferences import ASSET_SPEC, Preferences
from . import texts


def esc(value: str) -> str:
    return html.escape(value, quote=False)


class UrgentCommands:
    """Mixin for BotController; expects self.urgent (urgent.filter.UrgentFilter | None), self.prefs, self.db."""

    def cmd_urgent(self, args: str):
        from .handlers import Reply

        if self.urgent is None:
            return Reply("Фільтр термінових недоступний.")
        action, _, rest = args.strip().partition(" ")
        action, rest = action.lower(), rest.strip()
        if not action:
            return Reply(self._urgent_view())
        if action in ("on", "off"):
            self.prefs.update(lambda p: setattr(p, "urgent_enabled", action == "on"))
            return Reply(texts.SAVED + (" Термінові увімкнено." if action == "on" else
                                        " Термінові вимкнено: автоматично не приходитиме нічого, крім "
                                        "катастроф у великих позиціях портфеля."))
        if action in ("add", "remove", "assets", "coins"):
            return Reply(self._urgent_assets("assets" if action == "coins" else action, rest))
        if action in ("threshold", "поріг"):
            value = _int(rest, 0, 100, "Формат: /urgent threshold 75 (0–100)")
            self.prefs.update(lambda p: setattr(p, "urgent_event_threshold", value))
            return Reply(f"{texts.SAVED} Подія стає кандидатом у термінові від {value} балів.")
        if action in ("ai", "ші"):
            if rest not in ("on", "off"):
                raise ValueError("Формат: /urgent ai on|off")
            self.prefs.update(lambda p: setattr(p, "urgent_ai_verify", rest == "on"))
            return Reply(texts.SAVED + (" ШІ перевірятиме кандидатів у термінові." if rest == "on" else
                                        " Термінові вирішують лише правила й схожість на зразки."))
        if action in ("merge", "об'єднання"):
            value = _int(rest, 0, 48, "Формат: /urgent merge 6 (годин; 0 = не об'єднувати)")
            self.prefs.update(lambda p: setattr(p, "urgent_merge_hours", value))
            return Reply(f"{texts.SAVED} Інші джерела про ту саму подію протягом {value} год дописуються в перше "
                         "повідомлення.")
        if action in ("price", "ціна"):
            return Reply(self._urgent_price(rest))
        if action in ("types", "типи"):
            return Reply(self._urgent_types())
        if action in ("check", "test", "перевірити"):
            return Reply(self._urgent_check(rest))
        if action in ("learn", "зразки"):
            return self._urgent_learn(rest)
        raise ValueError(texts.URGENT_USAGE)

    def _urgent_learn(self, rest: str):
        """Level-2 exemplars from live feedback: candidates, add, list, remove."""
        from ..urgent import learning
        from .handlers import Reply

        sub, _, arg = rest.partition(" ")
        sub = sub.lower()
        watched = self.prefs.current.urgent_assets
        if sub in ("list", "список"):
            entries = learning.learned(self.db)
            if not entries:
                return Reply("Власних зразків ще немає. Кандидати: /urgent learn")
            lines = [f"{i + 1}. {esc(e['title'][:140])} — {e['type']}, {e['asset']} z {e['z']}, {e['when']}"
                     for i, e in enumerate(entries)]
            return Reply("<b>Ваші зразки рівня 2</b>\n" + "\n".join(lines) + "\n\nПрибрати: /urgent learn remove N")
        if sub in ("remove", "прибрати"):
            gone = learning.remove(self.db, self.urgent, _int(arg, 1, 10_000, "Формат: /urgent learn remove 2") - 1)
            return Reply(f"{texts.SAVED} Прибрано: {esc(gone['title'][:140])}" if gone else "Немає такого номера.")
        found = learning.candidates(self.db, self.urgent, watched)
        if sub in ("add", "додати", "skip", "пропустити"):
            n = _int(arg, 1, max(1, len(found)), "Формат: /urgent learn add 1")
            chosen = found[n - 1]
            if sub in ("add", "додати"):
                learning.add(self.db, self.urgent, chosen)
                return Reply(f"{texts.SAVED} Новий зразок рівня 2 ({chosen.type}): {esc(chosen.title[:160])}")
            learning.reject(self.db, chosen.title)
            return Reply("Більше не пропонуватиму: " + esc(chosen.title[:160]))
        if not found:
            return Reply(texts.LEARN_EMPTY.format(z=learning.LEARN_Z, days=learning.DAYS))
        lines = [f"{i + 1}. {esc(c.title[:140])}\n   {c.type} · {c.asset} z {c.z} ({c.move:.1f}%) · {c.when}"
                 for i, c in enumerate(found[:10])]
        keyboard = [[(f"➕ {i + 1}", f"learn:add:{i + 1}"), (f"✖ {i + 1}", f"learn:skip:{i + 1}")]
                    for i in range(min(10, len(found)))]
        return Reply(texts.LEARN_HEAD.format(z=learning.LEARN_Z) + "\n\n" + "\n".join(lines), keyboard)

    def cmd_crypto(self, args: str):
        """The command of the previous version."""
        return self.cmd_urgent(args)

    def _urgent_view(self) -> str:
        p = self.prefs.current
        quiet = f"{p.quiet_start}–{p.quiet_end}" if p.quiet_enabled else "вимкнено"
        mode = {"sound": "зі звуком", "silent": "тихо", "hold": "відкласти до ранку"}[p.urgent_in_quiet]
        urgent_types = [t.label_uk for t in self.urgent.types.values() if t.urgent]
        if not self.ai_model:
            ai = "ні (немає ключа API)"
        else:
            ai = "так" if p.urgent_ai_verify and p.ai_enabled else "ні"
        lines = [
            "<b>⚡ Термінові новини</b>",
            f"Стан: {'увімкнено' if p.urgent_enabled else 'вимкнено'} · активи: <b>{esc(', '.join(p.urgent_assets))}</b>",
            f"Поріг: {p.urgent_event_threshold} · перевірка ШІ: {ai} · об'єднання: {p.urgent_merge_hours} год",
            "Обмежень кількості немає: у кризу прийде кожна нова подія; та сама подія з інших джерел "
            "дописується в перше повідомлення.",
            f"Тихі години: {quiet} ({mode}; /quiet)",
            "",
            "Терміновими можуть бути: " + esc(", ".join(urgent_types)) + ".",
            "Решта лише в /news.",
            "Різкий рух ціни: " + (", ".join(
                f"{a.symbol} {p.price_thresholds.get(a.symbol, DEFAULT_THRESHOLD):g}%"
                for a in self.urgent.watched(p.urgent_assets)) + " (крипта за 4 год, акції за день)"
                if p.price_alerts else "вимкнено") + " · /urgent price",
        ]
        if p.portfolio_push_enabled:
            lines.append(f"Портфель: лише катастрофа (банкрутство, шахрайство, зупинка торгів…) у прямій позиції "
                         f"≥ {p.portfolio_push_min_weight:g}% з оцінкою ≥ {p.portfolio_push_threshold}.")
        else:
            lines.append("Портфель: автоматично не надсилається.")
        lines += ["", texts.URGENT_USAGE]
        return "\n".join(lines)

    def _urgent_price(self, rest: str) -> str:
        """/urgent price on|off · /urgent price BTC 5"""
        usage = "Формат: /urgent price on|off · /urgent price BTC 5 (відсотків, 1–50)"
        if rest.lower() in ("on", "off"):
            self.prefs.update(lambda p: setattr(p, "price_alerts", rest.lower() == "on"))
            return texts.SAVED + (" Різкі рухи ціни надсилатиму." if rest.lower() == "on" else
                                  " Різкі рухи ціни не надсилатиму.")
        match = re.fullmatch(r"([A-Za-z0-9.\-]{1,12})\s+(\d{1,2}(?:[.,]\d)?)\s?%?", rest)
        if not match or not 1 <= float(match[2].replace(",", ".")) <= 50:
            raise ValueError(usage)
        symbol, value = match[1].upper(), float(match[2].replace(",", "."))
        self.prefs.update(lambda p: p.price_thresholds.__setitem__(symbol, value))
        return f"{texts.SAVED} {esc(symbol)}: повідомлення про рух ціни від {value:g}%."

    def _urgent_assets(self, action: str, rest: str) -> str:
        specs = []
        for raw in re.split(r"[\s,]+", rest):
            if raw.strip():
                symbol, _, kind = raw.strip().partition(":")
                specs.append(symbol.upper() + (f":{kind.lower()}" if kind else ""))
        if not specs or not all(ASSET_SPEC.fullmatch(c) for c in specs):
            raise ValueError("Формат: /urgent add NVDA · /urgent add SOL:crypto · /urgent remove ETH · "
                             "/urgent assets BTC ETH NVDA")

        def symbol(spec: str) -> str:
            return spec.split(":", 1)[0]

        names = {symbol(s) for s in specs}

        def change(p: Preferences) -> None:
            if action == "assets":
                p.urgent_assets = list(dict.fromkeys(specs))
            elif action == "add":
                p.urgent_assets = [*(a for a in p.urgent_assets if symbol(a) not in names), *specs]
            else:
                p.urgent_assets = [a for a in p.urgent_assets if symbol(a) not in names]

        self.prefs.update(change)
        current = self.prefs.current.urgent_assets
        unknown = [symbol(s) for s in specs if symbol(s) not in self.urgent.classifier.known_assets
                   and action != "remove"]
        note = (f"\nℹ️ {', '.join(unknown)}: невідомий актив, шукаю лише тикер у тексті (акція, якщо не додано "
                ":crypto). Статистика дослідження є для BTC, ETH і NVDA.") if unknown else ""
        return f"{texts.SAVED} Активи: {esc(', '.join(current)) or 'жодного (термінових не буде)'}.{note}"

    def _urgent_types(self) -> str:
        lines = ["<b>Типи подій</b> (база · у дослідженні: різких рухів, медіана |руху|)"]
        for t in sorted(self.urgent.types.values(), key=lambda t: -t.base):
            h = t.history
            stats = f"{h.moves} · ±{h.median_move:.1f}%" if h.moves else "—"
            mark = "🔴" if t.urgent else "⚪"
            lines.append(f"{mark} {esc(t.label_uk)}: {t.base} · {stats}")
        lines.append("\n🔴 може стати терміновим · ⚪ лише в /news. Методика: docs/URGENT_STUDY.md")
        return "\n".join(lines)

    def _urgent_check(self, headline: str) -> str:
        if not headline:
            raise ValueError("Формат: /urgent check <заголовок англійською>")
        p = self.prefs.current
        signal = self.urgent.evaluate(headline, headline, p.urgent_assets)
        if signal is None:
            return "⚪ Не подія, що рухає ваші активи: лише архів (/news), якщо пройде загальні правила."
        ai_next = p.urgent_ai_verify and p.ai_enabled and bool(self.ai_model)
        if signal.can_be_urgent(p.urgent_event_threshold):
            verdict = "🔴 кандидат у термінові" + (" (далі перевірка ШІ)" if ai_next else "")
        elif signal.score >= self.urgent.important_threshold:
            verdict = "🟠 важливо, лише в /news"
        else:
            verdict = "⚪ до відома"
        similar = f"\nСхоже на: «{esc(signal.exemplar[:90])}» ({signal.similarity:.2f})" if signal.exemplar else ""
        return (f"Тип: <b>{esc(signal.type.label_uk)}</b> · оцінка {signal.score} (поріг {p.urgent_event_threshold})\n"
                f"Активи: {esc(', '.join(signal.assets)) or '—'}\nЧому: {esc('; '.join(signal.reasons))}"
                f"{similar}\n{verdict}")


def _int(value: str, low: int, high: int, usage: str) -> int:
    value = value.strip()
    if not value.isdigit() or not low <= int(value) <= high:
        raise ValueError(usage)
    return int(value)
