"""Archive of public Telegram channels the bot reads (t.me/s web preview, no account).

    python -m analysis.fetch_telegram financialjuice wublockchainenglish --since 2024-10-01

Pages back from the newest post with ?before=<id>, 20 posts per page, one request per second.
Resumable: data/research/tg-<channel>.jsonl plus the lowest fetched id in tg-<channel>.state.
"""

from __future__ import annotations

import argparse
import time
from datetime import datetime

from tripwire.sources.telegram_web import _ChannelParser, clean_post_line

from .common import DATA, UTC, append_jsonl, client, ensure_dirs, get


def parse(html: str) -> list[dict]:
    parser = _ChannelParser()
    parser.feed(html)
    rows = []
    for post in parser.posts:
        text = "\n".join(clean_post_line(line) for line in "".join(post["text"]).strip().splitlines()).strip()
        if not text or not post["time"]:
            continue
        pid = int(post["post"].rsplit("/", 1)[1])
        when = datetime.fromisoformat(post["time"]).astimezone(UTC)
        rows.append({"id": pid, "t": int(when.timestamp()), "title": text.splitlines()[0][:300],
                     "text": text[:600]})
    return rows


def fetch(channel: str, since: datetime, pause: float = 1.0, *, before: int | None = None, stop_id: int = 1,
          part: str = "") -> None:
    """Pages back from `before` (the newest post by default) to `since` or to post id `stop_id`.

    Several id ranges can run in parallel with their own `part` (separate output and state files)."""
    suffix = f".{part}" if part else ""
    out = DATA / f"tg-{channel}{suffix}.jsonl"
    state = DATA / f"tg-{channel}{suffix}.state"
    before = int(state.read_text()) if state.exists() else before
    with client() as http:
        while True:
            url = f"https://t.me/s/{channel}" + (f"?before={before}" if before else "")
            response = get(http, url)
            rows = parse(response.text)
            if not rows:
                print(channel, "no posts before", before)
                break
            append_jsonl(out, rows)
            before = min(r["id"] for r in rows)
            state.write_text(str(before))
            oldest = min(r["t"] for r in rows)
            if oldest < since.timestamp() or before <= stop_id:
                print(channel, "reached", datetime.fromtimestamp(oldest, UTC).date())
                break
            time.sleep(pause)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("channels", nargs="+")
    ap.add_argument("--since", default="2024-10-01")
    ap.add_argument("--before", type=int, help="start below this post id")
    ap.add_argument("--stop-id", type=int, default=1, help="stop at this post id")
    ap.add_argument("--part", default="", help="name of a parallel id range")
    args = ap.parse_args(argv)
    ensure_dirs()
    since = datetime.fromisoformat(args.since).replace(tzinfo=UTC)
    for channel in args.channels:
        fetch(channel, since, before=args.before, stop_id=args.stop_id, part=args.part)


if __name__ == "__main__":
    main()
