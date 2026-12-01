"""Server-only worker. Run from the project root with python -m scripts.douyin_workbench_worker."""
import json
import logging
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from services import douyin_workbench as ops
from services import douyin_incremental as inc
from services.model_knowledge_import_service import connect


def browser(action, **args):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(150)
        conn.connect(os.environ["DY_BROWSER_SOCKET"])
        conn.sendall((json.dumps(dict(action=action, **args)) + "\n").encode())
        with conn.makefile("rb") as reader:
            line = reader.readline(4*1024*1024)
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


def process(bid):
    row = next_item(bid)
    if not row:
        return
    rid = row["run_id"]
    ids = json.loads(row["candidates"]) if row["candidates"] is not None else None
    if ids is None:
        ids = browser("search", term=row["term"])
        if not ids:
            raise ValueError("未确认搜索结果，请核对后继续")
        with ops.transaction() as c:
            c.execute(f"UPDATE {ops.ITEM} SET candidates=%s WHERE run_id=%s",(json.dumps(ids),rid))
    with ops.transaction() as c:
        c.execute(f"SELECT aweme_id,post FROM {ops.CACHE} WHERE batch_id=%s AND aweme_id IN (" +
                  ",".join(["%s"]*len(ids))+")",(bid,*ids))
        posts = {r["aweme_id"]:json.loads(r["post"]) for r in c.fetchall()}
    missing = [aid for aid in ids if aid not in posts]
    if missing:
        # Each call checkpoints at most two posts; the outer loop rechecks pause and login.
        failure = None
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = {pool.submit(browser,"post",id=aid):aid for aid in missing[:2]}
            for future in as_completed(tasks):
                aid = tasks[future]
                try:
                    post = future.result()
                    inc.validated({"kind":"post","target":aid},{"kind":"post","target":aid,"posts":[post]})
                    with ops.transaction() as c:
                        c.execute(f"INSERT IGNORE INTO {ops.CACHE} VALUES(%s,%s,%s)",(bid,aid,json.dumps(post,ensure_ascii=False)))
                except Exception as error:
                    failure = error
        if failure:
            raise failure
        return
    capture = {"kind":"term","target":row["term"],"posts":[posts[aid] for aid in ids],"candidates":ids}
    with connect() as db:
        receipt = inc.finish(db, {"run_id":rid,"capture":capture})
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
