"""/crypto: what is urgent now (crypto events for the watched coins), thresholds, limits, a headline check."""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone

from ..preferences import Preferences
from . import texts


def esc(value: str) -> str:
    return html.escape(value, quote=False)


class CryptoCommands:
    """Mixin for BotController; expects self.crypto (CryptoClassifier | None), self.prefs, self.db."""

    def cmd_crypto(self, args: str):
        from .handlers import Reply

        if self.crypto is None:
            return Reply("Криптофільтр недоступний.")
        action, _, rest = args.strip().partition(" ")
        action, rest = action.lower(), rest.strip()
        if not action:
            return Reply(self._crypto_view())
        if action in ("on", "off"):
            self.prefs.update(lambda p: setattr(p, "crypto_enabled", action == "on"))
            return Reply(texts.SAVED + (" Термінові криптоновини увімкнено." if action == "on" else
                                        " Термінові криптоновини вимкнено: автоматично не приходитиме нічого, крім "
                                        "катастроф у великих позиціях портфеля."))
        if action in ("add", "remove", "coins"):
            return Reply(self._crypto_coins(action, rest))
        if action in ("threshold", "поріг"):
            value = _int(rest, 0, 100, "Формат: /crypto threshold 80 (0–100)")
            self.prefs.update(lambda p: setattr(p, "crypto_urgent_threshold", value))
            return Reply(f"{texts.SAVED} Криптоподія стає терміновою від {value} балів.")
        if action in ("limit", "ліміт"):
            value = _int(rest, 0, 10, "Формат: /crypto limit 2 (0–10 на добу; 0 = нічого не надсилати)")
            self.prefs.update(lambda p: setattr(p, "urgent_daily_limit", value))
            return Reply(f"{texts.SAVED} Не більше {value} термінових за 24 години.")
        if action in ("interval", "інтервал"):
            value = _int(rest, 0, 1440, "Формат: /crypto interval 120 (хвилин між терміновими)")
            self.prefs.update(lambda p: setattr(p, "urgent_min_interval_minutes", value))
            return Reply(f"{texts.SAVED} Між терміновими щонайменше {value} хв.")
        if action in ("merge", "об'єднання"):
            value = _int(rest, 0, 48, "Формат: /crypto merge 6 (годин; 0 = не об'єднувати)")
            self.prefs.update(lambda p: setattr(p, "urgent_merge_hours", value))
            return Reply(f"{texts.SAVED} Інші джерела про ту саму подію протягом {value} год дописуються в перше "
                         "повідомлення.")
        if action in ("types", "типи"):
            return Reply(self._crypto_types())
        if action in ("check", "test", "перевірити"):
            return Reply(self._crypto_check(rest))
        raise ValueError(texts.CRYPTO_USAGE)

    def _crypto_view(self) -> str:
        p = self.prefs.current
        now = datetime.now(timezone.utc)
        today = self.pipeline_gate_count(now)
        quiet = f"{p.quiet_start}–{p.quiet_end}" if p.quiet_enabled else "вимкнено"
        mode = {"sound": "зі звуком", "silent": "тихо", "hold": "відкласти до ранку"}[p.urgent_in_quiet]
        urgent_types = [t.label_uk for t in self.crypto.types.values() if t.urgent]
        lines = [
            "<b>₿ Термінові новини</b>",
            f"Стан: {'увімкнено' if p.crypto_enabled else 'вимкнено'} · монети: <b>{esc(', '.join(p.crypto_coins))}</b>",
            f"Поріг: {p.crypto_urgent_threshold} · ліміт: {p.urgent_daily_limit} на 24 год (зараз {today}) · "
            f"інтервал: {p.urgent_min_interval_minutes} хв · об'єднання: {p.urgent_merge_hours} год",
            f"Тихі години: {quiet} ({mode}; /quiet)",
            "",
            "Терміновими можуть бути лише типи: " + esc(", ".join(urgent_types)) + ".",
            "Решта (звичайні новини ринку, акції, компанії, політика) лише в /news.",
        ]
        if p.portfolio_push_enabled:
            lines.append(f"Портфель: лише катастрофа (банкрутство, шахрайство, зупинка торгів…) у прямій позиції "
                         f"≥ {p.portfolio_push_min_weight:g}% з оцінкою ≥ {p.portfolio_push_threshold}.")
        else:
            lines.append("Портфель: автоматично не надсилається.")
        lines += ["", texts.CRYPTO_USAGE]
        return "\n".join(lines)

    def pipeline_gate_count(self, now: datetime) -> int:
        from ..pipeline.gate import UrgentGate

        return UrgentGate(self.db).count_today(now)

    def _crypto_coins(self, action: str, rest: str) -> str:
        coins = [c.strip().upper() for c in re.split(r"[\s,]+", rest) if c.strip()]
        if not coins or not all(re.fullmatch(r"[A-Z0-9]{2,10}", c) for c in coins):
            raise ValueError("Формат: /crypto add SOL · /crypto remove SOL · /crypto coins BTC ETH")

        def change(p: Preferences) -> None:
            if action == "coins":
                p.crypto_coins = list(dict.fromkeys(coins))
            elif action == "add":
                p.crypto_coins = list(dict.fromkeys([*p.crypto_coins, *coins]))
            else:
                p.crypto_coins = [c for c in p.crypto_coins if c not in coins]

        self.prefs.update(change)
        current = self.prefs.current.crypto_coins
        unknown = [c for c in coins if c not in self.crypto.known_coins and action != "remove"]
        note = (f"\nℹ️ {', '.join(unknown)}: невідома монета, шукаю лише тикер у тексті. Статистика дослідження "
                "є лише для BTC та ETH.") if unknown else ""
        return f"{texts.SAVED} Монети: {esc(', '.join(current)) or 'жодної (термінових не буде)'}.{note}"

    def _crypto_types(self) -> str:
        lines = ["<b>Типи криптоподій</b> (база · дослідження: подій, медіана |руху| BTC за 1 год, різкий рух)"]
        for t in sorted(self.crypto.types.values(), key=lambda t: -t.base):
            h = t.history
            stats = (f"{h.events} · ±{h.median_1h:.1f}% · {h.significant_share * 100:.0f}%" if h.events else "—")
            mark = "🔴" if t.urgent else "⚪"
            lines.append(f"{mark} {esc(t.label_uk)}: {t.base} · {stats}")
        lines.append("\n🔴 може стати терміновим · ⚪ лише в /news. Методика: docs/CRYPTO_URGENT.md")
        return "\n".join(lines)

    def _crypto_check(self, headline: str) -> str:
        if not headline:
            raise ValueError("Формат: /crypto check <заголовок англійською>")
        p = self.prefs.current
        signal = self.crypto.classify(headline, p.crypto_coins)
        if signal is None:
            return "⚪ Не криптоподія: лише архів (/news), якщо пройде загальні правила."
        verdict = ("🔴 терміново (з урахуванням лімітів)" if signal.can_be_urgent(p.crypto_urgent_threshold) else
                   "🟠 важливо, лише в /news" if signal.score >= self.crypto.important_threshold else "⚪ до відома")
        return (f"Тип: <b>{esc(signal.type.label_uk)}</b> · оцінка {signal.score} (поріг {p.crypto_urgent_threshold})\n"
                f"Монети: {esc(', '.join(signal.coins)) or '—'}\nЧому: {esc('; '.join(signal.reasons))}\n{verdict}")


def _int(value: str, low: int, high: int, usage: str) -> int:
    value = value.strip()
    if not value.isdigit() or not low <= int(value) <= high:
        raise ValueError(usage)
    return int(value)
