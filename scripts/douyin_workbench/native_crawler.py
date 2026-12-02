"""Run the native search and comment methods against per-task CSV checkpoints."""
import csv
import io
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.environ.get("DY_NATIVE_ROOT", "/opt/chongxi-douyin-crawler/current"))

import config
from media_platform.douyin import DouYinCrawler
from media_platform.douyin.exception import DataFetchError
from store import douyin
from var import crawler_type_var, data_save_mode_var, source_keyword_var


@contextmanager
def output_directory():
    # The original CSV writer uses paths relative to cwd. Serialize native operations.
    previous = Path.cwd()
    with tempfile.TemporaryDirectory(dir=previous) as scratch:
        try:
            os.chdir(scratch)
            yield Path(scratch)
        finally:
            os.chdir(previous)


def csv_output(directory, kind):
    files = list(directory.rglob(f"search_{kind}_*.csv"))
    if len(files) != 1:
        raise ValueError("原爬虫未输出完整的单词结果")
    return files[0].read_bytes().decode("utf-8-sig")


class CheckpointCrawler(DouYinCrawler):
    async def batch_get_note_comments(self, aweme_list):
        # Workbench schedules these same native comment calls from durable post checkpoints.
        self.discovered = list(aweme_list)


async def discover(crawler, term):
    if not term or "," in term or len(term) > 255:
        raise ValueError("原爬虫要求单个非空检索词，不能包含英文逗号")
    config.KEYWORDS = term
    crawler_type_var.set("search")
    data_save_mode_var.set("prod")
    # Native search normally swallows DataFetchError and may emit a partial CSV.
    original = crawler.dy_client.search_info_by_keyword
    async def checked(**params):
        try:
            answer = await original(**params)
        except DataFetchError as error:
            raise ValueError("原爬虫搜索失败，本词已暂停") from error
        if answer.get("status_code", 0) != 0 or not isinstance(answer.get("data"), list):
            raise ValueError("抖音未返回有效搜索结果，请检查账号状态")
        return answer
    crawler.dy_client.search_info_by_keyword = checked
    try:
        with output_directory() as directory:
            await crawler.search()
            contents = csv_output(directory, "contents")
    finally:
        crawler.dy_client.search_info_by_keyword = original
        douyin._aweme_info_cache.clear()
    records = list(csv.DictReader(io.StringIO(contents)))
    ids = [r["aweme_id"] for r in records]
    if (not ids or len(ids) > 10 or ids != crawler.discovered or
        any(not re.fullmatch(r"\d{1,64}", aid) for aid in ids) or
        any(r["source_keyword"] != term for r in records)):
        raise ValueError("原爬虫帖子导出与本词不符")
    return contents


async def collect_post(crawler, source):
    aid = source["aweme_id"]
    if not re.fullmatch(r"\d{1,64}", aid):
        raise ValueError("无效帖子编号")
    crawler_type_var.set("search")
    data_save_mode_var.set("prod")
    source_keyword_var.set(source["source_keyword"])
    douyin._aweme_info_cache[aid] = source
    comments = {}
    # The eight-column native CSV omits cid. Keep the real IDs for incremental storage.
    original = douyin.batch_update_dy_aweme_comments
    async def record_page(post_id, rows):
        saved = await original(post_id, rows)
        for row in rows:
            cid = str(row.get("cid") or "")
            body = (row.get("text") or row.get("content") or "").strip()
            if cid and body:
                comments[cid] = {"id": cid, "text": body}
        return saved
    douyin.batch_update_dy_aweme_comments = record_page
    try:
        with output_directory() as directory:
            await crawler.get_comments(aid)
            exported = csv_output(directory, "comments")
    finally:
        douyin.batch_update_dy_aweme_comments = original
        douyin._aweme_info_cache.pop(aid, None)
    rows = list(csv.DictReader(io.StringIO(exported)))
    if not rows or any(row["aweme_id"] != aid or row["检索词"] != source["source_keyword"] for row in rows):
        raise ValueError("原爬虫评论导出不完整")
    empty = len(rows) == 1 and rows[0]["评论"] == "none" and not comments
    if not (empty or comments):
        raise ValueError("未确认有效评论")
    published = ""
    if str(source.get("create_time", "")).isdigit():
        stamp = int(source["create_time"])
        published = datetime.fromtimestamp(stamp/1000 if stamp>10**12 else stamp, timezone.utc).strftime("%Y-%m-%d %H:%M")
    return {"id":aid,"title":source["title"] or source["desc"],"published":published,"comments":list(comments.values()),
            "empty_confirmed":empty,"native_comments":exported}
