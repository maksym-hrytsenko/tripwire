"""Bot commands for the portfolio: /portfolio and /etf (owner only, like every command)."""

from __future__ import annotations

import html
import re

from ..portfolio.etf import parse_manual
from ..portfolio.models import Holding
from ..preferences import Preferences
from . import texts

_QUIET_RE = re.compile(r"^(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})$")


def esc(value: str) -> str:
    return html.escape(value, quote=False)


class PortfolioCommands:
    """Mixin for BotController; expects self.portfolio (PortfolioService | None), self.prefs, self.http."""

    def _need_portfolio(self):
        if self.portfolio is None:
            raise ValueError(texts.PRIVATE_OFF)
        return self.portfolio

    def cmd_portfolio(self, args: str):
        from .handlers import Reply

        service = self._need_portfolio()
        action, _, rest = args.strip().partition(" ")
        action = action.lower()
        rest = rest.strip()
        if not action:
            return Reply(self._portfolio_view())
        if action == "add":
            return Reply(self._portfolio_add(rest))
        if action in ("remove", "rm", "del"):
            service.remove(rest.split()[0] if rest else "")
            return Reply(f"{texts.SAVED} {esc(rest.upper())} прибрано.")
        if action == "weight":
            parts = rest.replace("%", "").split()
            if len(parts) != 2:
                raise ValueError("Формат: /portfolio weight VUAA 27.3 (або «-», щоб прибрати частку)")
            weight = None if parts[1] == "-" else float(parts[1].replace(",", "."))
            service.update_holding(parts[0], lambda h: setattr(h, "weight", weight))
            return Reply(texts.SAVED)
        if action == "alias":
            ticker, _, names = rest.partition(" ")
            aliases = [a.strip() for a in names.split(",") if a.strip()]
            service.update_holding(ticker, lambda h: setattr(h, "aliases", aliases))
            return Reply(texts.SAVED)
        if action == "thresholds":
            parts = rest.split()
            if len(parts) != 2 or not all(p.isdigit() for p in parts):
                raise ValueError("Формат: /portfolio thresholds 75 40")
            urgent, important = int(parts[0]), int(parts[1])

            def change(p: Preferences) -> None:
                p.portfolio_urgent_threshold, p.portfolio_important_threshold = urgent, important

            self.prefs.update(change)
            return Reply(f"{texts.SAVED} Портфель: терміново ≥ {urgent}, важливо ≥ {important}.")
        if action == "level":
            return Reply(texts.LEVEL_FIXED)
        if action == "push":
            if rest in ("on", "off"):
                self.prefs.update(lambda p: setattr(p, "portfolio_push_enabled", rest == "on"))
                return Reply(texts.SAVED)
            parts = rest.replace("%", "").split()
            if len(parts) != 2 or not parts[0].isdigit():
                raise ValueError("Формат: /portfolio push 90 10 (оцінка й мінімальна частка прямої позиції, %) · "
                                 "/portfolio push off")
            threshold, weight = int(parts[0]), float(parts[1].replace(",", "."))

            def push(p: Preferences) -> None:
                p.portfolio_push_threshold, p.portfolio_push_min_weight, p.portfolio_push_enabled = threshold, weight, True

            self.prefs.update(push)
            return Reply(f"{texts.SAVED} Термінові по портфелю: лише катастрофа в прямій позиції ≥ {weight:g}% "
                         f"з оцінкою ≥ {threshold}.")
        if action == "quiet":
            if rest in ("on", "off"):
                self.prefs.update(lambda p: setattr(p, "portfolio_quiet_enabled", rest == "on"))
                return Reply(texts.SAVED)
            match = _QUIET_RE.match(rest)
            if not match:
                raise ValueError("Формат: /portfolio quiet 22:00-08:00 · /portfolio quiet off")
            start, end = (v.zfill(5) for v in match.groups())

            def quiet(p: Preferences) -> None:
                p.portfolio_quiet_start, p.portfolio_quiet_end, p.portfolio_quiet_enabled = start, end, True

            self.prefs.update(quiet)
            return Reply(f"{texts.SAVED} Тихі години портфеля {start}–{end}.")
        raise ValueError(texts.PORTFOLIO_USAGE)

    def _portfolio_add(self, rest: str) -> str:
        tokens = rest.split()
        if not tokens:
            raise ValueError(texts.PORTFOLIO_USAGE)
        holding = Holding(ticker=tokens[0])
        name_parts: list[str] = []
        for i, token in enumerate(tokens[1:], start=1):
            low = token.lower()
            if low in ("etf", "stock"):
                holding.kind = low
            elif re.fullmatch(r"\d+([.,]\d+)?%", token):
                holding.weight = float(token[:-1].replace(",", "."))
            elif low.startswith("symbol="):
                holding.price_symbol = token.split("=", 1)[1]
            elif low.startswith("name="):
                name_parts = [token.split("=", 1)[1], *tokens[i + 1:]]
                break
            else:
                raise ValueError(f"не зрозумів «{token}». " + texts.PORTFOLIO_USAGE)
        holding.name = " ".join(name_parts)
        self._need_portfolio().add(holding)
        return f"{texts.SAVED} {esc(holding.ticker)} додано."

    def _portfolio_view(self) -> str:
        p = self.prefs.current
        holdings = self.portfolio.portfolio().holdings
        quiet = f"{p.portfolio_quiet_start}–{p.portfolio_quiet_end}" if p.portfolio_quiet_enabled else "вимкнено"
        lines = [
            "<b>💼 Портфель</b>",
            f"Пороги архіву: 🔴 ≥ {p.portfolio_urgent_threshold}, 🟠 ≥ {p.portfolio_important_threshold}; усе в "
            f"/news portfolio; тихі години: {quiet}",
            ("Сам бот пише лише про катастрофу (банкрутство, шахрайство, зупинка торгів…) у прямій позиції "
             f"≥ {p.portfolio_push_min_weight:g}% з оцінкою ≥ {p.portfolio_push_threshold} (/portfolio push)"
             if p.portfolio_push_enabled else "Автоматичних сповіщень по портфелю немає (/portfolio push on)"),
            "",
        ]
        if not holdings:
            lines.append("Порожньо. Додайте: /portfolio add AAPL 8% або імпортуйте CSV брокера (/import).")
        for h in sorted(holdings, key=lambda h: -(h.weight or 0)):
            weight = f"{h.weight:g}%" if h.weight is not None else "—"
            extra = ""
            if h.kind == "etf":
                extra = f" · ETF, складових: {len(h.constituents)}" if h.constituents else " · ETF, склад невідомий"
            feeds = " · SEC" if h.cik else ""
            lines.append(f"{esc(h.ticker)} {weight} {esc(h.name)}{extra}{feeds}")
        lines.append("\n" + texts.PORTFOLIO_USAGE)
        return "\n".join(lines)

    async def cmd_etf(self, args: str):
        from .handlers import Reply

        service = self._need_portfolio()
        ticker, _, rest = args.strip().partition(" ")
        if not ticker:
            raise ValueError(texts.ETF_USAGE)
        holding = service.portfolio().get(ticker)
        if holding is None or holding.kind != "etf":
            raise ValueError(f"{ticker.upper()} немає в портфелі як ETF. Додайте: /portfolio add {ticker.upper()} etf")
        action, _, value = rest.strip().partition(" ")
        action = action.lower()
        if action == "set":
            constituents = parse_manual(value)
            service.update_holding(ticker, lambda h: setattr(h, "constituents", constituents))
            return Reply(f"{texts.SAVED} Складових: {len(constituents)}.")
        if action == "url":
            url = value.strip()
            if not (url.startswith("https://") or re.fullmatch(r"nport:[A-Za-z]{2,6}", url)):
                raise ValueError("Потрібне посилання https:// на CSV чи XLSX зі складом фонду або nport:<тикер фонду США>, "
                                 "напр. nport:VOO для фонду на S&P 500")
            service.update_holding(ticker, lambda h: setattr(h, "holdings_url", url))
            outcome = await service.refresh_etfs(self.http, force=True) if self.http else {}
            return Reply(f"{texts.SAVED} Оновлення: {esc(outcome.get(holding.ticker, 'відкладено'))}")
        if action == "refresh":
            outcome = await service.refresh_etfs(self.http, force=True)
            return Reply(f"Оновлення: {esc(outcome.get(holding.ticker, 'немає джерела складу'))}")
        lines = [f"<b>{esc(holding.ticker)}</b> {esc(holding.name)}"]
        if not holding.constituents:
            lines.append("Склад невідомий. " + texts.ETF_USAGE)
        for c in holding.constituents[:15]:
            share = f" ≈ {holding.weight * c.weight / 100:.2f}% портфеля" if holding.weight else ""
            lines.append(f"{esc(c.ticker or '—')} {esc(c.name)}: {c.weight:.2f}% фонду{share}")
        if holding.constituents_updated:
            lines.append(f"Оновлено: {holding.constituents_updated[:10]}")
        return Reply("\n".join(lines))
