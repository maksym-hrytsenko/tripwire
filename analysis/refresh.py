"""Quarterly review of the urgent filter: fresh data first, then the whole study on it.

    STUDY_END=2027-03-01 python -m analysis.refresh     # or: make study-refresh STUDY_END=2027-03-01

1. New posts of the Telegram channels since the newest cached one (t.me/s, one request per second).
2. Minute closes of BTC and ETH up to STUDY_END (resumed), Yahoo bars of NVDA and QQQ downloaded again.
3. Sharp moves on the new data, then Reddit windows around the new moves (Arctic Shift).

Then `make study` (attribution, exemplars, backtest, report) and `python -m analysis.macro` recompute everything
for the 24 months before STUDY_END; compare the tables with docs/URGENT_STUDY.md and update data/urgent.toml only
where the numbers changed for a reason. The analytics page keeps its own live history (analytics/update.py);
`python -m analytics.build --skip-candles` refreshes its study events after the review.
"""

from __future__ import annotations

import json

from . import fetch_prices, fetch_reddit, fetch_telegram, moves
from .common import DATA, STUDY_END

CHANNELS = ("financialjuice", "wublockchainenglish")


def newest_id(channel: str) -> int:
    newest = 1
    for path in DATA.glob(f"tg-{channel}*.jsonl"):
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    newest = max(newest, int(json.loads(line)["id"]))
    return newest


def main() -> None:
    print("study end:", STUDY_END.date())
    for channel in CHANNELS:
        stop = newest_id(channel)
        print(f"{channel}: new posts after #{stop}")
        fetch_telegram.main([channel, "--stop-id", str(stop), "--part", f"to{STUDY_END:%Y%m%d}"])
    fetch_prices.main(["--refresh"])
    moves.main([])
    fetch_reddit.main([])


if __name__ == "__main__":
    main()
