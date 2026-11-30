"""One-keyword Douyin pilot. Run via the authenticated project SSH connection."""
import base64
import csv
import hashlib
import io
import json
import re
import sys
import tempfile
from pathlib import Path

from openpyxl import load_workbook

from adapters import comment_data_adapter as adapter
from app_config import get_mysql_config
from services import model_knowledge_import_service as store


# Pilot receipts intentionally live outside the production full-depth crawl queue.
TABLE = "douyin_pilot_task"
DDL = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    request_id CHAR(32) PRIMARY KEY,
    search_term VARCHAR(255) NOT NULL UNIQUE,
    claimed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    imported_at DATETIME NULL,
    contents_file MEDIUMBLOB, comments_file MEDIUMBLOB,
    digest CHAR(64), receipt JSON
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci"""
MAX_FILE = 2 * 1024 * 1024


def prepare(conn, database):
    # A one-post pilot lacks fields such as author and timestamp. Keep these rows
    # separate so an abbreviated row cannot win a production unique-key insert.
    with conn.cursor() as cur:
        cur.execute(DDL)
        for name in ("douyin_raw_content", "douyin_raw_comments"):
            cur.execute(f"CREATE TABLE IF NOT EXISTS `{database}`.pilot66_{name} LIKE `{database}`.{name}")


def claim(conn, request_id, term):
    # Serialize only the short claim transaction. Collection never holds this lock.
    with conn.cursor() as cur:
        cur.execute("SELECT GET_LOCK(CONCAT(DATABASE(), ':dy_pilot_claim'), 8) AS acquired")
        if cur.fetchone()["acquired"] != 1:
            raise RuntimeError("领词繁忙，请重试")
        cur.execute(f"SELECT search_term FROM {TABLE} WHERE request_id=%s", (request_id,))
        row = cur.fetchone()
        if row is None:
            cur.execute(f"""SELECT t.search_term FROM experience_search_term t
                LEFT JOIN {TABLE} j ON j.search_term=t.search_term
                WHERE j.request_id IS NULL AND TRIM(t.search_term)<>''
                AND (%s IS NULL OR t.search_term=%s)
                GROUP BY t.search_term
                ORDER BY MAX(t.knowledge_type IN ('问题类','措施类')) DESC, t.search_term
                LIMIT 1""", (term, term))
            row = cur.fetchone()
            if row:
                cur.execute(f"INSERT INTO {TABLE} (request_id,search_term) VALUES (%s,%s)",
                            (request_id, row["search_term"]))
        elif term is not None and row["search_term"] != term:
            raise ValueError("该请求已绑定其他词")
        conn.commit()
        return row  # connection close releases GET_LOCK even on error


def read_rows(raw):
    if raw.startswith(b"PK\x03\x04"):
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        try:
            if len(wb.worksheets) != 1:
                raise ValueError("需要单表工作簿")
            rows = wb.active.values
            header = next(rows)
            result = []
            for values in rows:
                row = dict(zip(header, values))
                if not isinstance(row.get("aweme_id"), str):
                    raise ValueError("工作簿里的帖子 ID 必须保存为文本")
                result.append({k: str(v) if v is not None else "" for k, v in row.items()})
        finally:
            wb.close()
    else:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        header = reader.fieldnames or []
        result = list(reader)
    if not header or len(set(header)) != len(header) or any(None in r or None in r.values() for r in result):
        raise ValueError("文件表头或列数错误")
    return header, result


def parse_files(term, raw_posts, raw_comments):
    with tempfile.TemporaryDirectory() as path:
        directory = Path(path)
        post_ids = set()
        for kind, raw, word_col, required in [
            ("contents", raw_posts, "source_keyword", {"aweme_id", "title", "desc"}),
            ("comments", raw_comments, "检索词", {"aweme_id", "标题", "内容", "评论", "评论时间", "评论IP地址", "帖子点赞量"}),
        ]:
            header, rows = read_rows(raw)
            if not (required | {word_col}).issubset(header):
                raise ValueError(f"{kind} 缺少必要表头")
            with (directory / f"search_{kind}_pilot.csv").open("w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=header)
                writer.writeheader()
                for row in rows:
                    aid = row["aweme_id"]
                    if not re.fullmatch(r"[0-9]{1,64}", aid) or row[word_col] != term:
                        raise ValueError("帖子 ID 或文件内检索词与任务不符")
                    if kind == "contents":
                        post_ids.add(aid)
                    elif aid not in post_ids:
                        raise ValueError("评论对应的帖子不在本批结果中")
                    elif not row["评论"].strip() or row["评论"].strip().lower() == "none":
                        continue
                    writer.writerow(row)
        if not post_ids:
            raise ValueError("本轮只验收有帖子的样本，空文件需人工核实")
        return adapter.load_content_records(directory), adapter.douyin_loader.load_records(directory)


def insert_rows(cur, database, table, rows, key, source):
    if not rows:
        return 0
    columns = list(rows[0])
    names = ",".join(f"`{column}`" for column in columns)
    placeholders = ",".join(["%s"] * len(columns))
    sql = (f"INSERT INTO `{database}`.`{table}` ({names},ingest_ts) VALUES ({placeholders},NOW()) "
           f"ON DUPLICATE KEY UPDATE {key}={key}")
    values = [tuple(source if col == "source_file" else row[col] for col in columns) for row in rows]
    return cur.executemany(sql, values)


def upload(conn, database, request_id, data):
    blobs = [base64.b64decode(data[k], validate=True) for k in ("contents", "comments")]
    if any(not b or len(b) > MAX_FILE for b in blobs):
        raise ValueError("试跑文件必须在 2 MiB 以内")
    digest = hashlib.sha256(b"".join(hashlib.sha256(b).digest() for b in blobs)).hexdigest()
    with conn.cursor() as cur:
        cur.execute(f"SELECT search_term,digest,receipt FROM {TABLE} WHERE request_id=%s FOR UPDATE", (request_id,))
        job = cur.fetchone()
        if not job:
            raise ValueError("未找到领词记录")
        if job["receipt"]:
            if job["digest"] != digest:
                raise ValueError("本任务已有不同文件的回执")
            return json.loads(job["receipt"])
        posts, comments = parse_files(job["search_term"], *blobs)
        receipt = {"request_id": request_id, "term": job["search_term"], "sha256": digest,
                   "posts": len(posts), "comments": len(comments)}
        for kind, table, rows, key in [
            ("contents", "douyin_raw_content", posts, "aweme_id"),
            ("comments", "douyin_raw_comments", comments, "external_id"),
        ]:
            receipt[f"inserted_{kind}"] = insert_rows(cur, database, "pilot66_" + table, rows, key, f"search_{kind}_{request_id}.csv")
        cur.execute(f"""UPDATE {TABLE} SET contents_file=%s, comments_file=%s,
            digest=%s, receipt=%s, imported_at=NOW() WHERE request_id=%s""",
                    (*blobs, digest, json.dumps(receipt, ensure_ascii=False), request_id))
        conn.commit()
        return receipt


def main():
    raw = sys.stdin.buffer.read(6 * 1024 * 1024 + 1)
    if len(raw) > 6 * 1024 * 1024:
        raise ValueError("超过试跑传输上限")
    data = json.loads(raw)
    request_id = data["request_id"]
    if not re.fullmatch("[a-f0-9]{32}", request_id):
        raise ValueError("无效请求编号")
    database = get_mysql_config()["database"]
    if not re.fullmatch(r"[A-Za-z0-9_]+", database):
        raise ValueError("无效的业务库名称")
    with store.connect() as conn:
        if data["action"] == "claim":
            prepare(conn, database)
            result = claim(conn, request_id, data.get("term"))
        elif data["action"] == "upload":
            result = upload(conn, database, request_id, data)
        else:
            raise ValueError("未知动作")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
