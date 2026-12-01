"""Reddit posts around every detected move (Arctic Shift archive, exact UTC times, no key).

    python -m analysis.fetch_reddit --z 6

Posts are fetched in aligned 3-hour buckets per subreddit (a bucket with 100 posts is split in halves),
so events close in time share the cache: data/research/reddit-buckets.jsonl.
"""

from __future__ import annotations

import argparse
import json
import time

from .common import DATA, RESULTS, STUDY_END, STUDY_START, append_jsonl, client, ensure_dirs, get, read_jsonl

API = "https://arctic-shift.photon-reddit.com/api/posts/search"
SUBREDDITS = {"crypto": ("Bitcoin",), "nvda": ("NVDA_Stock",)}  # r/stocks needs too many requests
BUCKET = 3 * 3600
BEFORE, AFTER = 3 * 3600, 3 * 3600  # the window around the onset
CACHE = DATA / "reddit-buckets.jsonl"


def fetch_range(http, sub: str, after: int, before: int) -> list[dict] | None:
    response = get(http, API, params={"subreddit": sub, "after": after, "before": before, "limit": 100,
                                      "fields": "created_utc,title,score,num_comments,link_flair_text"},
                   pause=3.0)
    data = response.json() if response.status_code == 200 else {}
    if data.get("error") or data.get("data") is None:
        return None
    rows = data["data"]
    if len(rows) >= 100 and before - after > 900:
        mid = (after + before) // 2
        first, second = fetch_range(http, sub, after, mid), fetch_range(http, sub, mid, before)
        if first is None or second is None:
            return None
        return first + second
    return rows


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--z", type=float, default=6.0)
    args = ap.parse_args(argv)
    ensure_dirs()
    done = {(r["sub"], r["bucket"]) for r in read_jsonl(CACHE)}
    events = json.loads((RESULTS / "moves.json").read_text())["events"]
    todo: set[tuple[str, int]] = set()
    for e in events:
        if not (STUDY_START.timestamp() <= e["onset"] < STUDY_END.timestamp()) or e["strength"] < args.z:
            continue
        for sub in SUBREDDITS[e["group"]]:
            for b in range((e["onset"] - BEFORE) // BUCKET, (e["onset"] + AFTER) // BUCKET + 1):
                if (sub, b) not in done:
                    todo.add((sub, b))
    print("buckets to fetch:", len(todo))
    with client(60) as http:
        for n, (sub, b) in enumerate(sorted(todo, key=lambda x: (x[1], x[0]))):
            rows = fetch_range(http, sub, b * BUCKET, (b + 1) * BUCKET)
            if rows is None:
                time.sleep(10)
                continue
            append_jsonl(CACHE, [{"sub": sub, "bucket": b, "posts": rows}])
            if n % 100 == 0:
                print(n, sub, b, len(rows), flush=True)
            time.sleep(0.5)


if __name__ == "__main__":
    main()
