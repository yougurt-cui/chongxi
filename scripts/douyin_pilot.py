"""Collect one real search result via ego-browser and deliver a resumable pilot."""
import argparse
import base64
import csv
import fcntl
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
RECEIVER = "cd /home/admin/projects/chongxi && .venv/bin/python -m services.douyin_pilot"


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def rpc(host, **data):
    args = [sys.executable, "-m", "services.douyin_pilot"] if host == "local" else [
        "ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, RECEIVER]
    result = subprocess.run(args, input=json.dumps(data), text=True, cwd=ROOT,
                            stdout=subprocess.PIPE, check=True, timeout=120)
    return json.loads(result.stdout)


def csv_bytes(rows):
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def collect(job, directory, space):
    snapshot = directory / "capture.json"
    if not snapshot.exists():
        template = Path(__file__).with_name("douyin_pilot_capture.mjs").read_text()
        input_job = dict(job, space=space)
        script = (f"const job={json.dumps(input_job)},snapshotPath={json.dumps(str(snapshot))};\n"
                  + template)
        subprocess.run(["ego-browser", "nodejs"], input=script, text=True, check=True, timeout=150)
        if not snapshot.exists():
            raise RuntimeError("采集未生成完整结果，可用同一目录恢复")
        # Finishing in a separate round closes only this run's dedicated space.
        space_key = space or ("宠析试采 " + job["request_id"])
        subprocess.run(["ego-browser", "nodejs"], text=True, check=True,
                       input=f"const s=await taskSpace({json.dumps(space_key)});await s.finish({{keep:[]}});")
    capture = json.loads(snapshot.read_text())
    if capture["term"] != job["term"]:
        raise ValueError("本地留存的检索词与任务不符")
    aid, title = capture["id"], capture["title"]
    post = {"aweme_id": aid, "title": title, "desc": title, "source_keyword": job["term"],
            "aweme_url": f"https://www.douyin.com/video/{aid}"}
    comments = [{"aweme_id": aid, "标题": title, "内容": title, "帖子点赞量": "", "评论": comment,
                 "评论时间": "", "检索词": job["term"], "评论IP地址": ""} for comment in capture["comments"]]
    return csv_bytes([post]), csv_bytes(comments)


def run(args, directory):
    state = directory / "job.json"
    if not state.exists():
        save(state, {"request_id": uuid.uuid4().hex, "requested_term": args.term, "host": args.host})
    job = json.loads(state.read_text())
    if job["host"] != args.host or (args.term is not None and args.term != job["requested_term"]):
        raise ValueError("目录已绑定其他服务器或检索词")
    if "term" not in job:
        result = rpc(args.host, action="claim", request_id=job["request_id"], term=job["requested_term"])
        if not result:
            print("没有符合条件的未领取试跑词")
            return
        job["term"] = result["search_term"]
        save(state, job)
    print(f"本次检索词 {job['term']}", flush=True)
    files = [directory / f"search_{kind}.csv" for kind in ("contents", "comments")]
    if not all(path.exists() for path in files):
        if args.exports:
            blobs = [Path(name).read_bytes() for name in args.exports]
        else:
            blobs = collect(job, directory, args.space)
        for path, blob in zip(files, blobs):
            tmp = path.with_suffix(".part")
            tmp.write_bytes(blob)
            tmp.replace(path)
    if args.capture_only:
        print("采集文件已落盘，待回传")
        return
    receipt = rpc(args.host, action="upload", request_id=job["request_id"],
                  **{kind: base64.b64encode(path.read_bytes()).decode("ascii")
                     for kind, path in zip(("contents", "comments"), files)})
    save(directory / "receipt.json", receipt)
    print(json.dumps(receipt, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="chongxi", help="SSH 配置别名；local 用本机数据库")
    parser.add_argument("--dir", type=Path, required=True, help="每任务独立的恢复目录")
    parser.add_argument("--term", help="只领取词库内指定词；默认按优先级取一个")
    parser.add_argument("--exports", nargs=2, metavar=("CONTENTS", "COMMENTS"),
                        help="复用该词已有的 MediaCrawler 两份导出，无需再搜")
    parser.add_argument("--capture-only", action="store_true", help="文件落盘后暂停，模拟断网")
    parser.add_argument("--space", type=int, help="复用本任务的 ego-browser 空间")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", args.host):
        parser.error("请使用 SSH 配置别名")
    os.umask(0o077)
    directory = args.dir.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(args, directory)


if __name__ == "__main__":
    main()
