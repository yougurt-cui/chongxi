"""Run a bounded batch with durable per-slot work and independent browser pages."""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from douyin_pilot import ROOT, save

MODULE = "services.douyin_incremental"
LANES = ("first", "post", "first", "weekly")


def rpc(host, **data):
    cmd = (
        [sys.executable, "-m", MODULE]
        if host == "local"
        else [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            host,
            "cd /home/admin/projects/chongxi && .venv/bin/python -m " + MODULE,
        ]
    )
    result = subprocess.run(
        cmd,
        cwd=ROOT,
        input=json.dumps(data),
        text=True,
        stdout=subprocess.PIPE,
        timeout=90,
        check=True,
    )
    return json.loads(result.stdout)


def browser(script, timeout):
    return subprocess.run(
        ["ego-browser", "nodejs"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
        timeout=timeout,
    )


def capture(job, path, args, rid):
    name = "宠析增量 " + rid
    js = Path(__file__).with_name("douyin_incremental_capture.mjs").read_text()
    config = {
        "job": job,
        "destination": str(path),
        "spaceName": name,
        "limits": {"posts": args.posts, "comments": args.comments},
    }
    prefix = "\n".join(f"const {k}={json.dumps(v)};" for k, v in config.items())
    try:
        result = browser(prefix + "\n" + js, 60 + args.posts * 75)
        diagnostic = result.stderr or result.stdout
    except subprocess.TimeoutExpired:
        diagnostic = "浏览器采集超时"
    if not path.exists():
        # Leave human-verification pages with the user. Never automatically retry a challenge.
        outcome = browser(
            f"""const s=await taskSpace({json.dumps(name)}); const p=s.page("p1");
            const blocked=await p.evaluate(()=> /验证码|完成验证|验证后继续|登录后即可查看/.test(document.body.innerText)
            || /验证码|验证中心/.test(document.title) || [...document.querySelectorAll('iframe')].some(e=>/captcha/.test(e.src)));
            if(blocked){{await s.handOff(); console.log("MANUAL",s.spaceId)}}else await s.finish({{keep:[]}});""",
            30,
        )
        if "MANUAL" in outcome.stdout:
            raise PermissionError(outcome.stdout.strip())
        raise RuntimeError((diagnostic or "没有生成采集文件")[-1000:])
    browser(
        f"const s=await taskSpace({json.dumps(name)});await s.finish({{keep:[]}});", 30
    )


def one(args, directory, lane, term):
    directory.mkdir(parents=True, exist_ok=True)
    state_path = directory / "pending.json"
    if not state_path.exists():
        save(
            state_path,
            {"run_id": uuid.uuid4().hex, "lane": lane, "term": term, "host": args.host},
        )
    state = json.loads(state_path.read_text())
    if args.host != state["host"]:
        raise ValueError("工作目录绑定到其他服务器")
    rid = state["run_id"]
    path = directory / (rid + ".json")
    if "job" not in state:
        job = rpc(
            args.host,
            action="claim",
            run_id=rid,
            lane=state["lane"],
            term=state["term"],
        )
        if not job or "receipt" in job:
            state_path.unlink()
            return {"idle": True} if not job else job["receipt"]
        state["job"] = job
        save(state_path, state)
    if not path.exists():
        try:
            capture(state["job"], path, args, rid)
        except PermissionError as exc:
            save(
                directory / "needs-user",
                {"reason": str(exc), "space_name": "宠析增量 " + rid},
            )
            raise
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            rpc(args.host, action="fail", run_id=rid, error=str(exc)[-245:])
            state_path.unlink()
            raise
    result = rpc(
        args.host, action="finish", run_id=rid, capture=json.loads(path.read_text())
    )
    if result.get("stale"):
        # Keep an intact local copy for reconciliation if another worker has taken over.
        state_path.replace(directory / (rid + ".stale.json"))
        raise RuntimeError(f"租约已由其他节点接手，原始结果保存在 {path}")
    save(directory / (rid + ".receipt.json"), result)
    state_path.unlink()
    path.unlink()
    return result


def batch(args):
    rpc(args.host, action="sync", weekly_terms=args.weekly_term)
    cursor = args.dir / "cursor.json"
    offset = json.loads(cursor.read_text()) if cursor.exists() else 0
    previous_path = args.dir / "last-batch.json"
    previous = json.loads(previous_path.read_text()) if previous_path.exists() else {}
    clean_needed = previous.get(
        "serial_batches_remaining", 3 if previous.get("failed") else 0
    )
    workers = 1 if clean_needed else args.workers
    started = time.monotonic()
    results = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {}
        submitted = 0

        def submit(slot):
            nonlocal submitted
            n = submitted
            term = args.term[n] if args.term else None
            future = pool.submit(
                one,
                args,
                args.dir / f"slot-{slot}",
                LANES[(offset + n) % len(LANES)],
                term,
            )
            pending[future] = slot
            submitted += 1

        slots = sorted(
            range(args.workers),
            key=lambda slot: not (args.dir / f"slot-{slot}" / "pending.json").exists(),
        )
        for slot in slots[: min(workers, args.jobs)]:
            submit(slot)
        while pending:
            completed, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in completed:
                slot = pending.pop(future)
                try:
                    result = future.result()
                except (
                    OSError,
                    ValueError,
                    RuntimeError,
                    subprocess.SubprocessError,
                ) as exc:
                    result = {"failed": str(exc)[-400:]}
                results.append(result)
                print(json.dumps(result, ensure_ascii=False), flush=True)
                if (
                    submitted < args.jobs
                    and not any("failed" in item for item in results)
                    and not any(args.dir.glob("slot-*/needs-user"))
                    and (args.term or not result.get("idle"))
                ):
                    submit(slot)
        save(cursor, offset + submitted)
    summary = {
        "workers": workers,
        "configured_workers": args.workers,
        "elapsed_s": round(time.monotonic() - started, 2),
        "completed": sum("task" in r for r in results),
        "failed": sum("failed" in r for r in results),
        "posts": sum(r.get("posts", 0) for r in results),
        "comments": sum(r.get("observed_comments", 0) for r in results),
    }
    summary["serial_batches_remaining"] = (
        3 if summary["failed"] else max(0, clean_needed - int(summary["completed"] > 0))
    )
    print(json.dumps(summary), flush=True)
    save(args.dir / "last-batch.json", summary)
    return bool(summary["failed"])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dir", type=Path, required=True)
    p.add_argument("--host", default="chongxi")
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--workers", type=int, choices=(1, 2), default=1)
    p.add_argument("--posts", type=int, choices=range(1, 11), default=1)
    p.add_argument("--comments", type=int, choices=range(1, 101), default=10)
    p.add_argument(
        "--resume-after-login",
        action="store_true",
        help="完成网页人工验证后恢复这一批次",
    )
    p.add_argument("--weekly-term", action="append", default=[])
    p.add_argument(
        "--term",
        action="append",
        default=[],
        help="每个任务指定一个线上词，默认使用服务端队列",
    )
    args = p.parse_args()
    if (
        not 1 <= args.jobs <= 100
        or (args.term and len(args.term) != args.jobs)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.host)
    ):
        p.error("请核对批次数量、关键词数量和 SSH 别名")
    os.umask(0o077)
    args.dir = args.dir.resolve()
    args.dir.mkdir(parents=True, exist_ok=True)
    with (args.dir / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for marker in args.dir.glob("slot-*/needs-user"):
            if not args.resume_after_login:
                sys.exit("该批次已暂停，完成网页验证后使用 --resume-after-login 恢复")
            name = json.loads(marker.read_text())["space_name"]
            resume = browser(
                f"""const e=(await listTaskSpaces()).find(s=>s.name==={json.dumps(name)});
                if(e?.ownership==="agentDelegatedToUser") await takeOverTaskSpace(e.id);
                console.log("READY");""",
                30,
            )
            if "READY" not in resume.stdout:
                sys.exit("尚未恢复浏览器控制")
            marker.unlink()
        sys.exit(batch(args))


if __name__ == "__main__":
    main()
