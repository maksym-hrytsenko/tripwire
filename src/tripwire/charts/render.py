"""Position chart as a PNG: price, your average purchase price, individual buys, current price, profit,
the dates when lots pass the Czech 3-year test and your own target levels.

Drawn on the server with matplotlib (Agg, no display), so no third party sees your positions.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from ..portfolio.positions import Buy

COLORS = {"price": "#2a6fdb", "avg": "#e8890c", "buy": "#1f9d55", "now": "#111111", "tax": "#7a52c7",
          "target_up": "#1f9d55", "target_down": "#d64545", "grid": "#e6e6e6"}


@dataclass
class ChartData:
    ticker: str
    name: str
    currency: str
    closes: list[tuple[date, float]]
    quantity: Decimal = Decimal(0)
    average_price: Decimal | None = None
    buys: list[Buy] = field(default_factory=list)
    tax_free_dates: list[tuple[date, Decimal]] = field(default_factory=list)  # (first tax-free day, units)
    targets: list[float] = field(default_factory=list)

    @property
    def last(self) -> float | None:
        return self.closes[-1][1] if self.closes else None

    @property
    def profit_pct(self) -> float | None:
        if not self.average_price or self.last is None:
            return None
        return (self.last / float(self.average_price) - 1) * 100


def render(data: ChartData, *, today: date | None = None) -> bytes:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    today = today or date.today()
    fig, ax = plt.subplots(figsize=(9, 5), dpi=120)
    try:
        days = [datetime.combine(d, datetime.min.time()) for d, _ in data.closes]
        prices = [p for _, p in data.closes]
        ax.plot(days, prices, color=COLORS["price"], linewidth=1.6, label="Ціна")
        start = days[0] if days else datetime.combine(today - timedelta(days=365), datetime.min.time())
        end = datetime.combine(today, datetime.min.time())

        if data.average_price:
            avg = float(data.average_price)
            ax.axhline(avg, color=COLORS["avg"], linestyle="--", linewidth=1.3,
                       label=f"Середня ціна купівлі {avg:,.2f} {data.currency}")
        visible = [b for b in data.buys if datetime.combine(b.day, datetime.min.time()) >= start]
        if visible:
            biggest = max(float(b.quantity) for b in visible) or 1.0
            ax.scatter([datetime.combine(b.day, datetime.min.time()) for b in visible], [float(b.price) for b in visible],
                       s=[18 + 70 * float(b.quantity) / biggest for b in visible], marker="^", color=COLORS["buy"],
                       edgecolor="white", linewidth=0.6, zorder=5, label=f"Покупки ({len(visible)})")
        if data.last is not None:
            ax.scatter([days[-1]], [data.last], color=COLORS["now"], s=30, zorder=6)
            pct = data.profit_pct
            note = f" {data.last:,.2f}" + (f" ({pct:+.1f}%)" if pct is not None else "")
            ax.annotate(note, (days[-1], data.last), textcoords="offset points", xytext=(6, 4), fontsize=9,
                        color=COLORS["now"])
        horizon = datetime.combine(today + timedelta(days=45), datetime.min.time())
        later = []
        shown = 0
        for day, units in sorted(data.tax_free_dates):
            when = datetime.combine(day, datetime.min.time())
            if when < start:
                continue
            if when > horizon or shown >= 3:
                later.append((day, units))
                continue
            end = max(end, when + timedelta(days=5))
            ax.axvline(when, color=COLORS["tax"], linestyle=":", linewidth=1.2,
                       label="Лоти стають безподатковими" if shown == 0 else None)
            ax.annotate(f"{day.strftime('%d.%m')}: {units.normalize():f} шт.", (when, 1.0),
                        xycoords=("data", "axes fraction"), textcoords="offset points", xytext=(-3, -24 - 10 * shown), ha="right",
                        fontsize=7, color=COLORS["tax"])
            shown += 1
        if later:
            day, units = later[0]
            text = f"Наступні безподаткові: {units.normalize():f} шт. з {day.strftime('%d.%m.%Y')}"
            if len(later) > 1:
                text += f" (і ще {len(later) - 1} дат)"
            ax.text(0.99, 0.02, text, transform=ax.transAxes, ha="right", va="bottom", fontsize=8,
                    color=COLORS["tax"], bbox={"boxstyle": "round,pad=0.3", "fc": "white", "ec": COLORS["tax"],
                                               "lw": 0.6})
        for level in data.targets:
            above = data.last is None or level >= data.last
            color = COLORS["target_up" if above else "target_down"]
            ax.axhline(level, color=color, linestyle="-.", linewidth=1, alpha=0.8)
            ax.annotate(f"ціль {level:,.2f}", (1.0, level), xycoords=("axes fraction", "data"), textcoords="offset points",
                        xytext=(-2, 3), ha="right", fontsize=8, color=color)
        if end > datetime.combine(today, datetime.min.time()):
            ax.axvspan(datetime.combine(today, datetime.min.time()), end, color="#f4f1fb", zorder=0)
        ax.set_xlim(start, end)

        title = f"{data.ticker}" + (f" · {data.name}" if data.name and data.name != data.ticker else "")
        sub = []
        if data.quantity:
            sub.append(f"{data.quantity.normalize():f} шт.")
        if data.profit_pct is not None:
            sub.append(f"прибуток {data.profit_pct:+.1f}% до середньої ціни")
        ax.set_title(title + ("\n" + ", ".join(sub) if sub else ""), fontsize=11, loc="left")
        ax.set_ylabel(data.currency)
        ax.grid(True, color=COLORS["grid"], linewidth=0.7)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%m.%y"))
        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)
        ax.legend(loc="best", fontsize=8, framealpha=0.85, edgecolor="none")
        fig.text(0.99, 0.01, "Tripwire · ціни Yahoo Finance · не порада", ha="right", fontsize=7, color="#888888")
        fig.tight_layout()
        out = io.BytesIO()
        fig.savefig(out, format="png")
        return out.getvalue()
    finally:
        plt.close(fig)
