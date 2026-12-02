"""Incremental Douyin queue, observations and transactional CSV receipts (MySQL 8)."""

import csv
import hashlib
import io
import json
import re
import sys
from datetime import datetime, timedelta

from services import model_knowledge_import_service as store

TASK = "douyin_collect_task"
POST = "douyin_collect_post"
COMMENT = "douyin_collect_comment"
LINK = "douyin_collect_term_post"
RUN = "douyin_collect_run"
DDL = [
    f"""CREATE TABLE IF NOT EXISTS {TASK} (
        id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, kind ENUM('term','post') NOT NULL,
        target VARCHAR(255) NOT NULL, term VARCHAR(255) NOT NULL, priority BOOLEAN DEFAULT 0,
        weekly BOOLEAN DEFAULT 0, due_at DATETIME NULL, last_ok DATETIME NULL,
        visits INT NOT NULL DEFAULT 0, quiet INT NOT NULL DEFAULT 0, failures INT NOT NULL DEFAULT 0,
        run_id CHAR(32) UNIQUE, lease_until DATETIME NULL, error VARCHAR(255),
        UNIQUE KEY target_kind (kind,target), KEY ready (kind,due_at)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {POST} (
        aweme_id VARCHAR(64) PRIMARY KEY,title TEXT NOT NULL,published VARCHAR(32) NOT NULL,
        first_seen DATETIME NOT NULL,last_seen DATETIME NOT NULL,max_window SMALLINT UNSIGNED NOT NULL DEFAULT 0
    )""",
    f"""CREATE TABLE IF NOT EXISTS {COMMENT} (
        aweme_id VARCHAR(64) NOT NULL, comment_id VARCHAR(64) NOT NULL, body TEXT NOT NULL,
        first_seen DATETIME NOT NULL, last_seen DATETIME NOT NULL, PRIMARY KEY(aweme_id,comment_id)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {LINK} (
        term VARCHAR(255) NOT NULL, aweme_id VARCHAR(64) NOT NULL, PRIMARY KEY(term,aweme_id)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {RUN} (
        run_id CHAR(32) PRIMARY KEY, task_id BIGINT UNSIGNED NOT NULL, completed_at DATETIME NOT NULL,
        digest CHAR(64) NOT NULL, contents_csv MEDIUMBLOB NOT NULL, comments_csv MEDIUMBLOB NOT NULL,
        receipt JSON NOT NULL, KEY history(task_id,completed_at)
    )""",
]


def sync(conn, weekly_terms):
    with conn.cursor() as c:
        for ddl in DDL:
            c.execute(
                ddl
                + " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci"
            )
        c.execute(f"""INSERT INTO {TASK}(kind,target,term,priority,due_at)
            SELECT 'term',search_term,search_term,MAX(IFNULL(knowledge_type IN ('问题类','措施类'),0)),UTC_TIMESTAMP()
            FROM experience_search_term WHERE TRIM(search_term)<>'' GROUP BY search_term
            ON DUPLICATE KEY UPDATE priority=VALUES(priority)""")
        for term in weekly_terms:
            c.execute(
                f"""UPDATE {TASK} SET weekly=1,due_at=COALESCE(due_at,DATE_ADD(last_ok,INTERVAL 7 DAY))
                WHERE kind='term' AND target=%s""",
                (term,),
            )
            c.execute(f"SELECT id FROM {TASK} WHERE kind='term' AND target=%s", (term,))
            if not c.fetchone():
                raise ValueError("重点词不在词库中")
        # Retain the ability to revisit pilot posts. The first ID-based visit is a baseline.
        c.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='douyin_pilot_task'"
        )
        if c.fetchone():
            c.execute("""SELECT p.search_term,p.contents_file,TIMESTAMPADD(SECOND,TIMESTAMPDIFF(SECOND,NOW(),UTC_TIMESTAMP()),p.imported_at) AS imported_at FROM douyin_pilot_task p
                WHERE p.imported_at IS NOT NULL AND EXISTS
                (SELECT 1 FROM douyin_collect_task t WHERE t.kind='term' AND t.weekly=1 AND t.term=p.search_term)
                AND NOT EXISTS (SELECT 1 FROM douyin_collect_term_post l WHERE l.term=p.search_term)""")
            for pilot in c.fetchall():
                from services.douyin_pilot import read_rows

                _, rows = read_rows(pilot["contents_file"])
                for row in rows:
                    aid = row["aweme_id"]
                    if re.fullmatch(r"[0-9]{1,64}", aid):
                        add_post_task(
                            c,
                            aid,
                            pilot["search_term"],
                            pilot["imported_at"] + timedelta(days=1),
                        )
                        c.execute(
                            f"INSERT IGNORE INTO {LINK} VALUES (%s,%s)",
                            (pilot["search_term"], aid),
                        )
        conn.commit()
    return {"synced": True}


def add_post_task(c, aid, term, due):
    c.execute(
        f"""INSERT INTO {TASK}(kind,target,term,due_at) VALUES ('post',%s,%s,%s)
        ON DUPLICATE KEY UPDATE id=id""",
        (aid, term, due),
    )


def claim(conn, data):
    rid = data["run_id"]
    lanes = {
        "first": "last_ok IS NULL AND kind='term'",
        "weekly": "last_ok IS NOT NULL AND kind='term'",
        "post": "kind='post'",
    }
    predicate = lanes[data["lane"]]
    term = data.get("term")
    with conn.cursor() as c:
        c.execute("SELECT GET_LOCK(CONCAT(DATABASE(), ':dy_claim_v2'),10) AS acquired")
        if c.fetchone()["acquired"] != 1:
            raise RuntimeError("领任务繁忙")
        c.execute(f"SELECT receipt FROM {RUN} WHERE run_id=%s", (rid,))
        receipt = c.fetchone()
        if receipt:
            return {"receipt": json.loads(receipt["receipt"])}
        c.execute(f"SELECT * FROM {TASK} WHERE run_id=%s FOR UPDATE", (rid,))
        row = c.fetchone()
        if not row:
            c.execute(
                f"""SELECT id FROM {TASK} WHERE due_at<=UTC_TIMESTAMP()
                AND (lease_until IS NULL OR lease_until<UTC_TIMESTAMP()) AND (%s IS NULL OR term=%s)
                ORDER BY ({predicate}) DESC, priority DESC,(failures>0) DESC,due_at,id LIMIT 1""",
                (term, term),
            )
            selected = c.fetchone()
            if selected:
                c.execute(
                    f"""SELECT * FROM {TASK} WHERE id=%s AND due_at<=UTC_TIMESTAMP()
                    AND (lease_until IS NULL OR lease_until<UTC_TIMESTAMP()) FOR UPDATE""",
                    (selected["id"],),
                )
                row = c.fetchone()
        if not row:
            return None
        c.execute(
            f"UPDATE {TASK} SET run_id=%s,lease_until=UTC_TIMESTAMP()+INTERVAL 15 MINUTE WHERE id=%s",
            (rid, row["id"]),
        )
        seen = []
        if row["kind"] == "term":
            c.execute(f"SELECT aweme_id FROM {LINK} WHERE term=%s", (row["term"],))
            seen = [p["aweme_id"] for p in c.fetchall()]
        conn.commit()
        return {
            "id": row["id"],
            "kind": row["kind"],
            "target": row["target"],
            "term": row["term"],
            "seen": seen,
        }


def next_visit(now, kind, weekly, visits, quiet, gained, comparable=True):
    if kind == "term":
        return (now + timedelta(days=7) if weekly else None), 0
    quiet = 0 if gained else quiet + int(comparable)
    if quiet >= 2:
        return None, quiet
    return now + timedelta(days=2 if visits == 0 else 3), quiet


def to_csv(fields, rows):
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def validated(job, capture):
    posts = capture["posts"]
    if capture["target"] != job["target"] or capture["kind"] != job["kind"]:
        raise ValueError("结果与领取的目标不符")
    if not isinstance(posts, list) or len(posts) > 10:
        raise ValueError("帖子数异常")
    if not posts and (job["kind"] != "term" or capture.get("status") != "known_window"):
        raise ValueError("未得到可确认的搜索结果")
    ids = set()
    for p in posts:
        aid = p["id"]
        if (
            not re.fullmatch(r"[0-9]{1,64}", aid)
            or aid in ids
            or not p["title"].strip()
        ):
            raise ValueError("帖子标识或标题错误")
        ids.add(aid)
        if job["kind"] == "post" and aid != job["target"]:
            raise ValueError("回访帖子错配")
        if len(p["comments"]) > 200 or (
            not p["comments"] and not p.get("empty_confirmed")
        ):
            raise ValueError("评论窗口未确认")
        for comment in p["comments"]:
            if (
                not re.fullmatch(r"[0-9]{1,64}", comment["id"])
                or not comment["text"].strip()
            ):
                raise ValueError("评论缺少标识或正文")
    return posts


def finish(conn, data, *, native_files=None):
    rid = data["run_id"]
    capture = data["capture"]
    digest = hashlib.sha256(
        json.dumps(capture, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    if native_files is not None:
        checksum = hashlib.sha256(digest.encode())
        for raw in native_files:
            checksum.update(hashlib.sha256(raw).digest())
        digest = checksum.hexdigest()
    with conn.cursor() as c:
        c.execute(f"SELECT * FROM {TASK} WHERE run_id=%s FOR UPDATE", (rid,))
        job = c.fetchone()
        c.execute(
            f"SELECT receipt,digest FROM {RUN} WHERE run_id=%s FOR UPDATE", (rid,)
        )
        old = c.fetchone()
        if old:
            if old["digest"] != digest:
                raise ValueError("同一回执的文件摘要发生变化")
            return json.loads(old["receipt"])
        if not job:
            return {"stale": True}
        posts = validated(job, capture)
        if not posts:
            candidates = set(capture.get("candidates", []))
            c.execute(f"SELECT aweme_id FROM {LINK} WHERE term=%s", (job["term"],))
            if not candidates or candidates.difference(
                r["aweme_id"] for r in c.fetchall()
            ):
                raise ValueError("搜索结果包含未采集帖子，不能按已知窗口确认")
        c.execute("SELECT UTC_TIMESTAMP() AS now")
        now = c.fetchone()["now"]
        new_comments = new_posts = 0
        comparable = True
        contents, comments = [], []
        for p in sorted(posts, key=lambda p: p["id"]):
            aid, title = p["id"], p["title"]
            published = p.get("published", "")[:32]
            c.execute(
                f"""INSERT INTO {POST}(aweme_id,title,published,first_seen,last_seen) VALUES (%s,%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE title=VALUES(title),last_seen=VALUES(last_seen)""",
                (aid, title, published, now, now),
            )
            c.execute(f"SELECT max_window FROM {POST} WHERE aweme_id=%s", (aid,))
            window = len(p["comments"])
            comparable = window >= c.fetchone()["max_window"] and not p.get(
                "partial", False
            )
            c.execute(
                f"UPDATE {POST} SET max_window=GREATEST(max_window,%s) WHERE aweme_id=%s",
                (window, aid),
            )
            c.execute(f"INSERT IGNORE INTO {LINK} VALUES (%s,%s)", (job["term"], aid))
            new_posts += c.rowcount
            contents.append(
                {
                    "aweme_id": aid,
                    "title": title,
                    "desc": title,
                    "source_keyword": job["term"],
                }
            )
            for item in sorted(p["comments"], key=lambda item: item["id"]):
                # INSERT plus explicit last_seen update gives an unambiguous first-seen count.
                c.execute(
                    f"INSERT IGNORE INTO {COMMENT} VALUES (%s,%s,%s,%s,%s)",
                    (aid, item["id"], item["text"], now, now),
                )
                new_comments += c.rowcount
                if not c.rowcount:
                    c.execute(
                        f"UPDATE {COMMENT} SET body=%s,last_seen=%s WHERE aweme_id=%s AND comment_id=%s",
                        (item["text"], now, aid, item["id"]),
                    )
                comments.append(
                    {
                        "aweme_id": aid,
                        "comment_id": item["id"],
                        "标题": title,
                        "内容": title,
                        "评论": item["text"],
                        "检索词": job["term"],
                    }
                )
            try:
                published_date = datetime.strptime(published[:10], "%Y-%m-%d").date()
                recent = (
                    0 <= ((now + timedelta(hours=8)).date() - published_date).days <= 30
                )
            except ValueError:
                recent = False
            if job["kind"] == "term" and (job["weekly"] or recent):
                add_post_task(c, aid, job["term"], now + timedelta(days=1))
        due, quiet = next_visit(
            now,
            job["kind"],
            job["weekly"],
            job["visits"],
            job["quiet"],
            new_comments,
            comparable,
        )
        receipt = {
            "task": job["id"],
            "kind": job["kind"],
            "term": job["term"],
            "target": job["target"],
            "posts": len(contents),
            "observed_comments": len(comments),
            "new_term_posts": new_posts,
            "first_seen_comments": new_comments,
            "comparable_window": comparable,
            "next_due_utc": due.isoformat() if due else None,
        }
        c.execute(
            f"INSERT INTO {RUN} VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (
                rid,
                job["id"],
                now,
                digest,
                native_files[0] if native_files else to_csv(["aweme_id", "title", "desc", "source_keyword"], contents),
                native_files[1] if native_files else to_csv(
                    [
                        "aweme_id",
                        "comment_id",
                        "标题",
                        "内容",
                        "帖子点赞量",
                        "评论",
                        "评论时间",
                        "检索词",
                        "评论IP地址",
                    ],
                    comments,
                ),
                json.dumps(receipt, ensure_ascii=False),
            ),
        )
        c.execute(
            f"""UPDATE {TASK} SET last_ok=%s,due_at=%s,visits=visits+1,quiet=%s,failures=0,
            error=NULL,run_id=NULL,lease_until=NULL WHERE id=%s""",
            (now, due, quiet, job["id"]),
        )
        conn.commit()
        return receipt


def fail(conn, data):
    with conn.cursor() as c:
        c.execute(
            f"""UPDATE {TASK} SET run_id=NULL,lease_until=NULL,error=%s,
            due_at=TIMESTAMPADD(MINUTE,LEAST(1440,15*POW(2,LEAST(failures,7))),UTC_TIMESTAMP()),
            failures=failures+1 WHERE run_id=%s""",
            (data["error"][:255], data["run_id"]),
        )
        conn.commit()
    return {"released": True}


def main():
    raw = sys.stdin.buffer.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("超出采集窗口上限")
    data = json.loads(raw)
    with store.connect() as conn:
        if data["action"] == "sync":
            result = sync(conn, data.get("weekly_terms", []))
        else:
            if not re.fullmatch("[0-9a-f]{32}", data["run_id"]):
                raise ValueError("无效运行编号")
            result = {"claim": claim, "finish": finish, "fail": fail}[data["action"]](
                conn, data
            )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
