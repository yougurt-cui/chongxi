"""Durable batch control for the attended Douyin collection worker."""
import json
import os
import uuid
from contextlib import contextmanager

from services import douyin_incremental as incremental
from services.model_knowledge_import_service import connect

CONTROL = "douyin_workbench_control"
BATCH = "douyin_workbench_batch"
ITEM = "douyin_workbench_item"
CACHE = "douyin_workbench_native_post"
SOURCE = "douyin_workbench_native_search"

@contextmanager
def transaction():
    with connect() as db, db.cursor() as cur:
        yield cur
        db.commit()


def install():
    with connect() as db:
        incremental.sync(db, [])
    with transaction() as c:
        c.execute(f"""CREATE TABLE IF NOT EXISTS {CONTROL} (
            id INT PRIMARY KEY, account VARCHAR(30) NOT NULL DEFAULT 'offline',
            heartbeat DATETIME, login_request INT NOT NULL DEFAULT 0, batch_id CHAR(32)) ENGINE=InnoDB""")
        c.execute(f"INSERT IGNORE INTO {CONTROL}(id) VALUES(1)")
        c.execute(f"""CREATE TABLE IF NOT EXISTS {BATCH} (
            id CHAR(32) PRIMARY KEY, request_id CHAR(32) UNIQUE NOT NULL, operator VARCHAR(255) NOT NULL,
            state VARCHAR(30) NOT NULL, created DATETIME NOT NULL, post_limit INT NOT NULL,
            comment_limit INT NOT NULL, message VARCHAR(255) NOT NULL DEFAULT '') ENGINE=InnoDB""")
        c.execute(f"""CREATE TABLE IF NOT EXISTS {ITEM} (
            batch_id CHAR(32) NOT NULL, task_id BIGINT UNSIGNED NOT NULL, term VARCHAR(255) NOT NULL,
            run_id CHAR(32) NOT NULL UNIQUE, candidates JSON, done BOOLEAN NOT NULL DEFAULT 0,
            PRIMARY KEY(batch_id,task_id)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        c.execute(f"""CREATE TABLE IF NOT EXISTS {SOURCE} (
            run_id CHAR(32) PRIMARY KEY, contents MEDIUMBLOB NOT NULL) ENGINE=InnoDB""")
        c.execute(f"""CREATE TABLE IF NOT EXISTS {CACHE} (
            batch_id CHAR(32) NOT NULL, aweme_id VARCHAR(64) NOT NULL, post JSON NOT NULL,
            PRIMARY KEY(batch_id,aweme_id)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")


def control(c, lock=False):
    c.execute(f"SELECT *, heartbeat >= UTC_TIMESTAMP()-INTERVAL 90 SECOND AS online FROM {CONTROL} WHERE id=1" +
              (" FOR UPDATE" if lock else ""))
    return c.fetchone()


def status():
    with transaction() as c:
        ctl = control(c)
        c.execute(f"""SELECT COUNT(*) AS n FROM {incremental.TASK} WHERE kind='term' AND last_ok IS NULL
                    AND due_at<=UTC_TIMESTAMP()""")
        result = {"account": ctl["account"] if ctl["online"] else "offline",
                  "pending": c.fetchone()["n"], "batch": None}
        if ctl["batch_id"]:
            c.execute(f"SELECT id,state,operator,post_limit,comment_limit,message FROM {BATCH} WHERE id=%s", ctl["batch_id"])
            batch = c.fetchone()
            c.execute(f"""SELECT i.term,i.done,JSON_LENGTH(i.candidates) AS discovered,
                (SELECT COUNT(*) FROM {CACHE} p WHERE p.batch_id=i.batch_id
                AND JSON_CONTAINS(i.candidates,JSON_QUOTE(p.aweme_id))) AS saved,
                CAST(r.receipt AS CHAR) AS receipt FROM {ITEM} i
                LEFT JOIN {incremental.RUN} r ON r.run_id=i.run_id WHERE i.batch_id=%s ORDER BY i.task_id""", batch["id"])
            items = c.fetchall()
            for item in items:
                receipt = json.loads(item.pop("receipt") or "{}")
                item["posts"] = receipt.get("posts", 0)
                item["comments"] = receipt.get("first_seen_comments", 0)
            batch["items"] = items
            result["batch"] = batch
        return result


def request_login():
    with transaction() as c:
        if not control(c, True)["online"]:
            raise ValueError("服务器采集服务离线")
        c.execute(f"UPDATE {CONTROL} SET login_request=login_request+1 WHERE id=1")


def start(count, request_id, operator):
    if type(count) is not int or not 1 <= count <= int(os.getenv("DY_BATCH_LIMIT", "20")):
        raise ValueError("词数超出本次开放范围")
    with connect() as db:
        incremental.sync(db, [])
    with transaction() as c:
        ctl = control(c, True)
        c.execute(f"SELECT id FROM {BATCH} WHERE request_id=%s", request_id)
        existing = c.fetchone()
        if existing:
            return existing["id"]
        if ctl["batch_id"]:
            c.execute(f"SELECT state FROM {BATCH} WHERE id=%s", ctl["batch_id"])
            if c.fetchone()["state"] != "complete":
                return ctl["batch_id"]
        if not ctl["online"] or ctl["account"] != "ready":
            raise ValueError("请先在服务器登录抖音，并等待工作台确认")
        c.execute(f"""SELECT id,term FROM {incremental.TASK}
            WHERE kind='term' AND last_ok IS NULL AND due_at<=UTC_TIMESTAMP()
            AND (lease_until IS NULL OR lease_until<UTC_TIMESTAMP())
            ORDER BY priority DESC,due_at,id LIMIT %s FOR UPDATE""", count)
        terms = c.fetchall()
        if not terms:
            raise ValueError("没有待首采检索词")
        bid = uuid.uuid4().hex
        c.execute(f"INSERT INTO {BATCH} VALUES(%s,%s,%s,'running',UTC_TIMESTAMP(),10,200,'')",
                  (bid, request_id, operator))
        for row in terms:
            c.execute(f"INSERT INTO {ITEM}(batch_id,task_id,term,run_id) VALUES(%s,%s,%s,%s)",
                      (bid, row["id"], row["term"], uuid.uuid4().hex))
        c.execute(f"UPDATE {CONTROL} SET batch_id=%s WHERE id=1", bid)
        return bid


def change_state(bid, action):
    with transaction() as c:
        ctl = control(c, True)
        if bid != ctl["batch_id"]:
            raise ValueError("批次已变化，请刷新")
        c.execute(f"SELECT state FROM {BATCH} WHERE id=%s FOR UPDATE", bid)
        state = c.fetchone()["state"]
        if action == "resume" and state == "paused":
            if not ctl["online"] or ctl["account"] != "ready":
                raise ValueError("请先完成登录或验证")
            c.execute(f"UPDATE {BATCH} SET state='running',message='' WHERE id=%s", bid)
        elif action == "pause" and state == "running":
            c.execute(f"UPDATE {BATCH} SET state='pausing' WHERE id=%s", bid)
