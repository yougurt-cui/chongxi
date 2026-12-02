"""Server-only worker. Run from the project root with python -m scripts.douyin_workbench_worker."""
import csv
import io
import json
import logging
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

from services import douyin_workbench as ops
from services import douyin_incremental as inc
from services.model_knowledge_import_service import connect


def browser(action, **args):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(620 if action in ("search","post") else 15)
        conn.connect(os.environ["DY_BROWSER_SOCKET"])
        conn.sendall((json.dumps(dict(action=action, **args)) + "\n").encode())
        with conn.makefile("rb") as reader:
            line = reader.readline(16*1024*1024)
        result = json.loads(line)
        if "error" in result:
            raise ValueError(result["error"])
        return result["result"]


def pause(bid, reason):
    with ops.transaction() as c:
        c.execute(f"UPDATE {ops.BATCH} SET state='paused',message=%s WHERE id=%s AND state IN ('running','pausing')",
                  (reason[:240], bid))


def next_item(bid):
    with ops.transaction() as c:
        c.execute(f"SELECT * FROM {ops.ITEM} WHERE batch_id=%s AND done=0 ORDER BY task_id LIMIT 1 FOR UPDATE", bid)
        row = c.fetchone()
        if not row:
            c.execute(f"UPDATE {ops.BATCH} SET state='complete',message='' WHERE id=%s", bid)
            return None
        c.execute(f"SELECT last_ok,run_id,(lease_until>UTC_TIMESTAMP()) AS busy FROM {inc.TASK} WHERE id=%s FOR UPDATE", row["task_id"])
        job = c.fetchone()
        if job["last_ok"]:
            c.execute(f"UPDATE {ops.ITEM} SET done=1 WHERE run_id=%s", row["run_id"])
            return None
        if job["busy"] and job["run_id"] != row["run_id"]:
            raise ValueError("该检索词已由其他采集任务领取，请稍后继续")
        c.execute(f"UPDATE {inc.TASK} SET run_id=%s,lease_until=UTC_TIMESTAMP()+INTERVAL 15 MINUTE WHERE id=%s",
                  (row["run_id"], row["task_id"]))
        return row


def native_call(row, action, **args):
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(browser, action, **args)
        while True:
            try:
                return future.result(timeout=20)
            except FutureTimeout:
                if future.done():
                    return future.result()
                with ops.transaction() as c:
                    c.execute(f"UPDATE {inc.TASK} SET lease_until=UTC_TIMESTAMP()+INTERVAL 15 MINUTE WHERE id=%s AND run_id=%s",
                              (row["task_id"], row["run_id"]))
                    if not c.rowcount:
                        raise ValueError("任务租约已变更")
                    c.execute(f"UPDATE {ops.CONTROL} SET heartbeat=UTC_TIMESTAMP() WHERE id=1")


def combine_comments(term, posts):
    output = io.StringIO(newline="")
    writer = None
    for post in posts:
        rows = csv.DictReader(io.StringIO(post["native_comments"], newline=""), strict=True)
        if not rows.fieldnames or not {"aweme_id","检索词","评论"}.issubset(rows.fieldnames):
            raise ValueError("原爬虫评论 CSV 表头不完整")
        if writer is None:
            writer = csv.DictWriter(output,fieldnames=rows.fieldnames)
            writer.writeheader()
        if writer.fieldnames != rows.fieldnames:
            raise ValueError("原爬虫评论 CSV 字段发生变化")
        for record in rows:
            if record["aweme_id"] != post["id"]:
                raise ValueError("评论与帖子不匹配")
            record["检索词"] = term  # the post can also be linked to another term
            writer.writerow(record)
    return output.getvalue().encode("utf-8-sig")


def process(bid):
    row = next_item(bid)
    if not row:
        return
    rid = row["run_id"]
    with ops.transaction() as c:
        c.execute(f"SELECT contents FROM {ops.SOURCE} WHERE run_id=%s",rid)
        checkpoint = c.fetchone()
    if checkpoint:
        contents = checkpoint["contents"].decode("utf-8-sig")
    else:
        contents = native_call(row, "search", term=row["term"])
    sources = list(csv.DictReader(io.StringIO(contents)))
    ids = [r["aweme_id"] for r in sources]
    if not ids or len(set(ids)) != len(ids) or len(ids)>10 or any(r["source_keyword"] != row["term"] for r in sources):
        raise ValueError("原爬虫的帖子文件与本次检索不一致")
    if not checkpoint:
        with ops.transaction() as c:
            c.execute(f"INSERT INTO {ops.SOURCE} VALUES (%s,%s)",(rid,contents.encode("utf-8-sig")))
            c.execute(f"UPDATE {ops.ITEM} SET candidates=%s WHERE run_id=%s",(json.dumps(ids),rid))
    with ops.transaction() as c:
        c.execute(f"SELECT aweme_id,post FROM {ops.CACHE} WHERE batch_id=%s AND aweme_id IN (" +
                  ",".join(["%s"]*len(ids))+")",(bid,*ids))
        posts = {r["aweme_id"]:json.loads(r["post"]) for r in c.fetchall()}
    for source in sources:
        aid = source["aweme_id"]
        if aid not in posts:
            post = native_call(row, "post", source=source)
            inc.validated({"kind":"post","target":aid},{"kind":"post","target":aid,"posts":[post]})
            with ops.transaction() as c:
                c.execute(f"INSERT INTO {ops.CACHE} VALUES(%s,%s,%s)",(bid,aid,json.dumps(post,ensure_ascii=False)))
            return
    raw_comments = combine_comments(row["term"], [posts[aid] for aid in ids])
    capture = {"kind":"term","target":row["term"],"posts":[posts[aid] for aid in ids],"candidates":ids}
    with connect() as db:
        receipt = inc.finish(db, {"run_id":rid,"capture":capture},
                             native_files=(contents.encode("utf-8-sig"),raw_comments))
    if receipt.get("stale"):
        raise ValueError("采集租约已变化，请核对批次")
    with ops.transaction() as c:
        c.execute(f"UPDATE {ops.ITEM} SET done=1 WHERE run_id=%s",rid)


def run():
    ops.install()
    with connect() as guard, guard.cursor() as lock:
        lock.execute("SELECT GET_LOCK(CONCAT(DATABASE(),':dy_workbench'),0) AS owned")
        if lock.fetchone()["owned"] != 1:
            raise RuntimeError("采集进程已运行")
        while True:
            guard.ping(reconnect=False)
            with ops.transaction() as c:
                ctl = ops.control(c, True)
                if ctl["login_request"]:
                    c.execute(f"UPDATE {ops.CONTROL} SET login_request=0 WHERE id=1")
            try:
                account = browser("login" if ctl["login_request"] else "status")
            except (OSError, ValueError):
                account = "offline"
            with ops.transaction() as c:
                c.execute(f"UPDATE {ops.CONTROL} SET account=%s, heartbeat=UTC_TIMESTAMP() WHERE id=1",account)
                bid = ctl["batch_id"]
                batch = None
                if bid:
                    c.execute(f"SELECT state FROM {ops.BATCH} WHERE id=%s",bid)
                    batch = c.fetchone()["state"]
            if batch == "pausing":
                pause(bid,"已按操作员要求暂停")
            elif batch == "running":
                if account != "ready":
                    pause(bid,"请打开登录窗口确认账号，再继续本批")
                else:
                    try:
                        process(bid)
                        continue
                    except Exception as error:
                        logging.exception("抖音批次 %s 暂停", bid)
                        pause(bid,str(error) if isinstance(error,ValueError) else "服务器处理失败，已保存进度")
            time.sleep(2)


if __name__ == "__main__":
    run()
