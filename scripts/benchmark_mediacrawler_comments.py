"""Replay a JSON pair of MediaCrawler exports with the installed native crawler, offline."""

import argparse
import asyncio
import csv
import hashlib
import json
import logging
import os
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--crawler", type=Path, required=True)
    p.add_argument("--fixture", type=Path, required=True)
    p.add_argument("--workers", type=int, choices=range(1, 5), required=True)
    p.add_argument("--delay-ms", type=int, default=100)
    p.add_argument("--check-errors", action="store_true")
    args = p.parse_args()
    fixture = json.loads(args.fixture.read_text())
    sys.path.insert(0, str(args.crawler.resolve()))
    import config
    from media_platform.douyin.client import DouYinClient
    from media_platform.douyin.core import DouYinCrawler
    from store import douyin

    from var import crawler_type_var

    logging.disable(logging.CRITICAL)
    os.environ["DOUYIN_COMMENT_WORKERS"] = str(args.workers)
    config.MAX_CONCURRENCY_NUM = args.workers
    config.ENABLE_GET_COMMENTS = True
    config.ENABLE_GET_SUB_COMMENTS = False
    config.CRAWLER_MAX_COMMENTS_COUNT_SINGLENOTES = len(fixture["comments"]) + 1
    config.CRAWLER_MAX_SLEEP_SEC = 0
    config.SAVE_DATA_OPTION = "csv"
    crawler_type_var.set("search")
    groups = defaultdict(list)
    for i, row in enumerate(fixture["comments"]):
        date = row["评论时间"][:10]
        groups[row["aweme_id"]].append(
            {
                "aweme_id": row["aweme_id"],
                "cid": str(i + 1),
                "text": row["评论"],
                "create_time": int(datetime.fromisoformat(date).timestamp())
                if date
                else "",
                "ip_label": row["评论IP地址"],
            }
        )
    aids = [post["aweme_id"] for post in fixture["contents"]]
    for post in fixture["contents"]:
        douyin._aweme_info_cache[post["aweme_id"]] = post
    state = {"active": 0, "peak": 0, "pages": 0}
    bad = set()

    async def page(aid, cursor=0):
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        state["pages"] += 1
        try:
            await asyncio.sleep(args.delay_ms / 1000)
            if aid in bad:
                return {"status_code": 1}
            rows = groups[aid][cursor : cursor + 20]
            return {
                "status_code": 0,
                "comments": rows,
                "cursor": cursor + len(rows),
                "has_more": int(cursor + len(rows) < len(groups[aid])),
            }
        finally:
            state["active"] -= 1

    crawler = DouYinCrawler()
    crawler.dy_client = object.__new__(DouYinClient)
    crawler.dy_client.get_aweme_comments = page
    original_callback = douyin.batch_update_dy_aweme_comments
    initial = Path.cwd()
    with tempfile.TemporaryDirectory() as scratch:
        os.chdir(scratch)
        try:
            started = time.perf_counter()
            await crawler.batch_get_note_comments(aids)
            elapsed = time.perf_counter() - started
            (path,) = Path("data").rglob("search_comments_*.csv")
            with path.open(encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                header = reader.fieldnames
                rows = list(reader)
            expected = sorted(tuple(r[h] for h in header) for r in fixture["comments"])
            actual = sorted(tuple(r[h] for h in header) for r in rows)
            if actual != expected or path.read_bytes().count(b"\xef\xbb\xbf") != 1:
                raise AssertionError("回放输出与历史行的多重集或 BOM 数量不符")
            if state["peak"] != min(args.workers, len(aids)) or state["active"] != 0:
                raise AssertionError("实测并发度与设置不符")
            summary = {
                "workers": args.workers,
                "delay_ms": args.delay_ms,
                "seconds": round(elapsed, 4),
                "posts": len(aids),
                "rows": len(rows),
                "pages": state["pages"],
                "peak": state["peak"],
                "sha256": hashlib.sha256(
                    json.dumps(actual, ensure_ascii=False).encode()
                ).hexdigest(),
            }
            if args.check_errors:
                bad.add("123")
                try:
                    await crawler.batch_get_note_comments(["123"])
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("错误响应被记成成功")
                if douyin.batch_update_dy_aweme_comments is not original_callback:
                    raise AssertionError("采集后全局回调发生变化")
                with path.open(encoding="utf-8-sig", newline="") as f:
                    assert len(list(csv.DictReader(f))) == len(rows)
                douyin._aweme_info_cache["456"] = {"title": "empty"}
                await crawler.batch_get_note_comments(["456"])
                with path.open(encoding="utf-8-sig", newline="") as f:
                    final = list(csv.DictReader(f))
                assert (
                    len(final) == len(rows) + 1
                    and final[-1]["评论"] == "none"
                    and final[-1]["aweme_id"] == "456"
                )
                summary["errors_and_empty_verified"] = True
            print(json.dumps(summary))
        finally:
            os.chdir(initial)


if __name__ == "__main__":
    asyncio.run(main())
