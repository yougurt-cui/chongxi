#!/usr/bin/env python3
"""Requirement 69 incremental scheduler: sync knowledge factors & aggregate community overviews.

Runs on the new production server (`chongxi.cloud`), reading:
  - local MySQL `chongxi_model_knowledge` + `chongxi_knowledge_dictionary`
  - old cleaning server (`8.130.170.148`) `csv_labeling.douyin_comment_typed_extraction` + `douyin_raw_comments`
    via read-only SSH (or local JSON export via `--comments-json` / `--knowledge-json` for offline tests).

Usage examples:
  # Offline dry-run from exported snapshots (no DB writes, writes JSON report)
  python scripts/run_community_issue_overview_schedule.py \
      --knowledge-json /tmp/kp.json --comments-json /tmp/comments.json \
      --issue STOOL_ODOR --species cat --mode rule --dry-run --export-json /tmp/overview.json

  # Production incremental run (on new server 8.130.163.165)
  python scripts/run_community_issue_overview_schedule.py --config /etc/chongxi/community-overview-schedule.json
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from datetime import date, datetime
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.community_issue_factor_service import (
    DEFAULT_MIN_SOLUTION_SAMPLES,
    DEFAULT_MIN_VALID_EXPERIENCE,
    DEFAULT_SAFE_SOLUTIONS,
    DEFAULT_WINDOW_DAYS,
    ISSUE_RELEVANCE_RULES,
    LLM_BATCH_SYSTEM_PROMPT,
    SCHEMA_VERSION,
    aggregate_issue_overview,
    classify_comment_rule_based,
    compute_comment_source_hash,
    deduplicate_comment_rows,
    ensure_tables,
    extract_issue_factors_from_knowledge,
    upsert_factors,
    upsert_mappings,
    upsert_overview,
    upsert_solutions,
    validate_llm_batch_mappings,
)

DEFAULT_STATE_PATH = Path("/var/lib/chongxi/community-overview-schedule-state.json")
DEFAULT_LOCK_PATH = Path("/var/lock/chongxi-community-overview.lock")

REMOTE_FETCH_SCRIPT = r"""
import json, sys
sys.path.insert(0, '/home/admin/projects/chongxi')
from dotenv import load_dotenv
load_dotenv('/home/admin/projects/chongxi/.env')
import pymysql
from app_config import get_mysql_config

payload = json.loads(sys.stdin.read() or '{}')
since = payload.get('since_created_at')
keywords = payload.get('keywords') or []
q_substrings = payload.get('question_substrings') or []

cfg = get_mysql_config(database='csv_labeling')
cfg.update(cursorclass=pymysql.cursors.SSDictCursor, connect_timeout=15, read_timeout=180)

clauses = ["e.comment_type IN ('用户经验', '混合')"]
params = []
if since:
    clauses.append("e.created_at > %s")
    params.append(since)

kw_clauses = []
if keywords:
    kw_clauses.append("e.search_keyword IN (" + ",".join(["%s"] * len(keywords)) + ")")
    params.extend(keywords)
for sub in q_substrings:
    kw_clauses.append("CAST(e.source_questions AS CHAR) LIKE %s")
    params.append("%" + sub + "%")
if kw_clauses:
    clauses.append("(" + " OR ".join(kw_clauses) + ")")

sql = (
    "SELECT e.run_id, e.comment_external_id, e.record_no, e.search_keyword, "
    "e.comment_snapshot, e.source_questions, e.comment_type, e.object, "
    "e.phenomenon, e.scenario, e.observation, e.cause, e.action, e.outcome, "
    "e.source_hash, e.created_at, r.comment_date "
    "FROM douyin_comment_typed_extraction e "
    "LEFT JOIN douyin_raw_comments r ON r.external_id = e.comment_external_id "
    "WHERE " + " AND ".join(clauses)
)
with pymysql.connect(**cfg) as conn, conn.cursor() as cur:
    cur.execute("SET SESSION TRANSACTION READ ONLY")
    cur.execute(sql, params)
    for row in cur:
        print(json.dumps(row, ensure_ascii=False, default=str))
"""


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def fetch_old_server_comments(
    old_host: str,
    *,
    ssh_key: str | None = None,
    keywords: list[str] | None = None,
    question_substrings: list[str] | None = None,
    since_created_at: str | None = None,
    timeout: int = 300,
) -> list[dict[str, Any]]:
    encoded = base64.b64encode(REMOTE_FETCH_SCRIPT.encode("utf-8")).decode("ascii")
    remote_cmd = (
        "/home/admin/projects/chongxi/.venv/bin/python -c "
        + shlex.quote(f"import base64;exec(base64.b64decode({encoded!r}))")
    )
    cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
    ]
    if ssh_key:
        cmd.extend(["-i", ssh_key, "-o", "IdentitiesOnly=yes"])
    cmd.extend([old_host, remote_cmd])

    req = {
        "since_created_at": since_created_at,
        "keywords": keywords or [],
        "question_substrings": question_substrings or [],
    }
    proc = subprocess.run(
        cmd,
        input=json.dumps(req, ensure_ascii=False),
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"SSH fetch from {old_host} failed: {proc.stderr.strip()}")
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


def make_llm_batch_caller(model_override: str | None = None):
    from dotenv import load_dotenv
    from openai import OpenAI

    load_dotenv(REPO_ROOT / ".env", override=False)
    api_key = os.getenv("DEEPSEEK_API_KEY") or os.getenv("LLM_API_KEY") or os.getenv("DASHSCOPE_API_KEY")
    base_url = os.getenv("DEEPSEEK_BASE_URL") or os.getenv("LLM_BASE_URL") or "https://api.deepseek.com"
    model = model_override or os.getenv("DEEPSEEK_MODEL") or os.getenv("LLM_MODEL") or "deepseek-chat"
    if not api_key:
        raise RuntimeError("Missing DEEPSEEK_API_KEY / LLM_API_KEY for llm mode")
    client = OpenAI(api_key=api_key, base_url=base_url, timeout=90, max_retries=2)

    def call(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
        res = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": LLM_BATCH_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False, default=str)},
            ],
            response_format={"type": "json_object"},
            temperature=0,
        )
        content = res.choices[0].message.content or "{}"
        return json.loads(content), model

    return call, model


def load_local_knowledge_and_issues(conn: Any, target_species: list[str], target_issues: list[str] | None):
    dict_db = os.getenv("GUARDIAN_DICTIONARY_DATABASE", "chongxi_knowledge_dictionary")
    with conn.cursor() as cur:
        cur.execute(f"SELECT issue_code, issue_name FROM `{dict_db}`.dict_health_issue")
        issue_names = {r["issue_code"]: r["issue_name"] for r in cur.fetchall()}

        clauses = ["species_code IN (" + ",".join(["%s"] * len(target_species)) + ")"]
        params: list[Any] = list(target_species)
        if target_issues:
            clauses.append("issue_code IN (" + ",".join(["%s"] * len(target_issues)) + ")")
            params.extend(target_issues)
        cur.execute(
            "SELECT id, species_code, issue_code, cause_type, cause, review_status "
            "FROM health_knowledge_point WHERE " + " AND ".join(clauses) + " ORDER BY id ASC",
            params,
        )
        knowledge_rows = cur.fetchall()
    return issue_names, knowledge_rows


def load_existing_mappings(conn: Any, species_code: str, issue_code: str) -> dict[str, dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT species_code, issue_code, comment_external_id, mapping_version,
                   search_keyword, comment_type, comment_date, is_relevant,
                   factor_codes_json, action_outcomes_json, evidence_quotes_json,
                   source_hash, model_name
            FROM community_comment_factor_mapping
            WHERE species_code=%s AND issue_code=%s AND mapping_version=%s
            """,
            (species_code, issue_code, SCHEMA_VERSION),
        )
        rows = cur.fetchall()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        out[str(r["comment_external_id"])] = {
            "species_code": r["species_code"],
            "issue_code": r["issue_code"],
            "comment_external_id": str(r["comment_external_id"]),
            "mapping_version": r["mapping_version"],
            "search_keyword": r["search_keyword"],
            "comment_type": r["comment_type"],
            "comment_date": r["comment_date"].isoformat() if hasattr(r["comment_date"], "isoformat") else r["comment_date"],
            "is_relevant": int(r["is_relevant"]),
            "factor_codes": json.loads(r["factor_codes_json"]) if isinstance(r["factor_codes_json"], str) else (r["factor_codes_json"] or []),
            "action_outcomes": json.loads(r["action_outcomes_json"]) if isinstance(r["action_outcomes_json"], str) else (r["action_outcomes_json"] or []),
            "evidence_quotes": json.loads(r["evidence_quotes_json"]) if isinstance(r["evidence_quotes_json"], str) else (r["evidence_quotes_json"] or []),
            "source_hash": r["source_hash"],
            "model_name": r["model_name"],
        }
    return out


def process_issue(
    species_code: str,
    issue_code: str,
    issue_name: str,
    knowledge_rows: list[dict[str, Any]],
    raw_comment_rows: list[dict[str, Any]],
    *,
    existing_mappings: dict[str, dict[str, Any]] | None = None,
    mode: str = "rule",
    llm_caller=None,
    batch_size: int = 20,
    window_days: int = DEFAULT_WINDOW_DAYS,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Pure computation pipeline for one (species, issue), usable offline and online."""
    factors = extract_issue_factors_from_knowledge(
        species_code, issue_code, issue_name, knowledge_rows
    )
    deduped = deduplicate_comment_rows(raw_comment_rows)
    existing = existing_mappings or {}

    to_classify: list[dict[str, Any]] = []
    reused: list[dict[str, Any]] = []
    for row in deduped:
        cid = str(row["comment_external_id"])
        shash = compute_comment_source_hash(row)
        prev = existing.get(cid)
        if prev and prev.get("source_hash") == shash:
            reused.append(prev)
        else:
            to_classify.append(row)

    newly_mapped: list[dict[str, Any]] = []
    llm_batches = 0
    if mode == "llm" and llm_caller is not None and to_classify:
        for idx in range(0, len(to_classify), batch_size):
            batch = to_classify[idx : idx + batch_size]
            payload = {
                "species_code": species_code,
                "issue_code": issue_code,
                "issue_name": issue_name,
                "factors": [
                    {"factor_code": f["factor_code"], "label": f["factor_label"], "aliases": f.get("aliases", [])}
                    for f in factors
                ],
                "solutions": [
                    {"solution_code": s["solution_code"], "label": s["solution_label"]}
                    for s in DEFAULT_SAFE_SOLUTIONS
                ],
                "comments": [
                    {
                        "comment_external_id": str(r["comment_external_id"]),
                        "search_keyword": r.get("search_keyword"),
                        "comment_snapshot": str(r.get("comment_snapshot") or "")[:500],
                        "phenomenon": r.get("phenomenon"),
                        "scenario": r.get("scenario"),
                        "cause": r.get("cause"),
                        "action": r.get("action"),
                        "outcome": r.get("outcome"),
                    }
                    for r in batch
                ],
            }
            try:
                raw_resp, model_name = llm_caller(payload)
                llm_batches += 1
                newly_mapped.extend(
                    validate_llm_batch_mappings(
                        raw_resp, batch, species_code, issue_code, factors, DEFAULT_SAFE_SOLUTIONS, model_name
                    )
                )
            except Exception as exc:
                print(f"[warn] LLM batch failed for {species_code}/{issue_code} ({exc}); falling back to rule-v1", file=sys.stderr)
                for row in batch:
                    newly_mapped.append(
                        classify_comment_rule_based(row, species_code, issue_code, issue_name, factors, DEFAULT_SAFE_SOLUTIONS)
                    )
    else:
        for row in to_classify:
            newly_mapped.append(
                classify_comment_rule_based(row, species_code, issue_code, issue_name, factors, DEFAULT_SAFE_SOLUTIONS)
            )

    # Merge existing untouched mappings + updated mappings
    merged_by_id = dict(existing)
    for item in reused:
        merged_by_id[item["comment_external_id"]] = item
    for item in newly_mapped:
        merged_by_id[item["comment_external_id"]] = item
    all_mappings = list(merged_by_id.values())

    overview_window = aggregate_issue_overview(
        species_code,
        issue_code,
        issue_name,
        factors,
        all_mappings,
        solutions_dict=DEFAULT_SAFE_SOLUTIONS,
        window_days=window_days,
        reference_date=reference_date,
        min_valid_experience=DEFAULT_MIN_VALID_EXPERIENCE,
        min_solution_samples=DEFAULT_MIN_SOLUTION_SAMPLES,
    )
    overview_all = aggregate_issue_overview(
        species_code,
        issue_code,
        issue_name,
        factors,
        all_mappings,
        solutions_dict=DEFAULT_SAFE_SOLUTIONS,
        window_days=0,
        reference_date=reference_date,
        min_valid_experience=DEFAULT_MIN_VALID_EXPERIENCE,
        min_solution_samples=DEFAULT_MIN_SOLUTION_SAMPLES,
    )
    max_at = max((str(r.get("created_at") or "") for r in deduped), default=None) or None
    return {
        "species_code": species_code,
        "issue_code": issue_code,
        "issue_name": issue_name,
        "factors": factors,
        "newly_mapped": newly_mapped,
        "reused_count": len(reused),
        "deduped_input_count": len(deduped),
        "total_mapped_count": len(all_mappings),
        "llm_batches": llm_batches,
        "overview_window": overview_window,
        "overview_all": overview_all,
        "source_comment_max_at": max_at,
    }


def _candidate_filters_for_issue(issue_code: str, issue_name: str) -> tuple[list[str], list[str]]:
    rule = ISSUE_RELEVANCE_RULES.get(issue_code)
    if rule:
        return list(rule.get("search_keywords") or []), list(rule.get("question_substrings") or [])
    return [], [issue_name] if issue_name else []


def run(args: argparse.Namespace) -> dict[str, Any]:
    config = read_json_file(Path(args.config), {}) if args.config else {}
    state_path = Path(args.state_file or config.get("state_file") or DEFAULT_STATE_PATH)

    if args.status:
        state = read_json_file(state_path, {"status": "never_run"})
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return state

    target_species = [s.strip() for s in (args.species or config.get("species") or "cat,dog").split(",") if s.strip()]
    target_issues = [s.strip().upper() for s in args.issue.split(",") if s.strip()] if args.issue else config.get("issues")
    mode = args.mode or config.get("mode") or "rule"
    window_days = int(args.window_days or config.get("window_days") or DEFAULT_WINDOW_DAYS)
    batch_size = int(args.batch_size or config.get("batch_size") or 20)
    old_host = args.old_host or config.get("old_host") or "root@8.130.170.148"
    old_ssh_key = args.old_ssh_key or config.get("old_ssh_key") or None
    offline_mode = bool(args.knowledge_json and args.comments_json)

    llm_caller = None
    if mode == "llm":
        llm_caller, _ = make_llm_batch_caller(args.model or config.get("model"))

    results: list[dict[str, Any]] = []
    if offline_mode:
        knowledge_payload = json.loads(Path(args.knowledge_json).read_text(encoding="utf-8"))
        if isinstance(knowledge_payload, dict):
            issue_names = knowledge_payload.get("issue_names") or {}
            knowledge_rows = knowledge_payload.get("knowledge_rows") or []
        else:
            issue_names = {"STOOL_ODOR": "便便臭", "SOFT_STOOL": "软便", "VOMITING": "呕吐"}
            knowledge_rows = knowledge_payload
        raw_comments = json.loads(Path(args.comments_json).read_text(encoding="utf-8"))

        pairs = sorted(
            {
                (r["species_code"], r["issue_code"])
                for r in knowledge_rows
                if r.get("species_code") in target_species
                and (not target_issues or r.get("issue_code") in target_issues)
            }
        )
        for sp, ic in pairs:
            res = process_issue(
                sp,
                ic,
                issue_names.get(ic, ic),
                knowledge_rows,
                raw_comments,
                mode=mode,
                llm_caller=llm_caller,
                batch_size=batch_size,
                window_days=window_days,
            )
            results.append(res)
    else:
        from dotenv import load_dotenv
        import pymysql
        from app_config import get_mysql_config

        load_dotenv(REPO_ROOT / ".env", override=False)
        db_name = os.getenv("GUARDIAN_KNOWLEDGE_DATABASE", "chongxi_model_knowledge")
        cfg = get_mysql_config(database=db_name)
        cfg.update(cursorclass=pymysql.cursors.DictCursor)
        with pymysql.connect(**cfg) as conn:
            if not args.dry_run:
                ensure_tables(conn)
            issue_names, knowledge_rows = load_local_knowledge_and_issues(conn, target_species, target_issues)
            pairs = sorted({(r["species_code"], r["issue_code"]) for r in knowledge_rows})
            for sp, ic in pairs:
                iname = issue_names.get(ic, ic)
                kws, qsubs = _candidate_filters_for_issue(ic, iname)
                raw_comments = fetch_old_server_comments(
                    old_host,
                    ssh_key=old_ssh_key,
                    keywords=kws,
                    question_substrings=qsubs,
                )
                existing = {} if args.dry_run else load_existing_mappings(conn, sp, ic)
                res = process_issue(
                    sp,
                    ic,
                    iname,
                    knowledge_rows,
                    raw_comments,
                    existing_mappings=existing,
                    mode=mode,
                    llm_caller=llm_caller,
                    batch_size=batch_size,
                    window_days=window_days,
                )
                if not args.dry_run:
                    upsert_factors(conn, res["factors"])
                    upsert_solutions(conn, sp, ic, DEFAULT_SAFE_SOLUTIONS)
                    upsert_mappings(conn, res["newly_mapped"])
                    upsert_overview(conn, res["overview_window"], res["source_comment_max_at"])
                    upsert_overview(conn, res["overview_all"], res["source_comment_max_at"])
                results.append(res)

    summary = {
        "schema_version": SCHEMA_VERSION,
        "ran_at": datetime.now().isoformat(timespec="seconds"),
        "dry_run": bool(args.dry_run),
        "mode": mode,
        "issues_processed": len(results),
        "total_newly_mapped": sum(len(r["newly_mapped"]) for r in results),
        "total_reused": sum(r["reused_count"] for r in results),
        "total_llm_batches": sum(r["llm_batches"] for r in results),
        "issues": [
            {
                "species_code": r["species_code"],
                "issue_code": r["issue_code"],
                "issue_name": r["issue_name"],
                "factor_count": len(r["factors"]),
                "deduped_input_count": r["deduped_input_count"],
                "newly_mapped": len(r["newly_mapped"]),
                "reused": r["reused_count"],
                "overview_window": r["overview_window"],
                "overview_all": r["overview_all"],
            }
            for r in results
        ],
    }

    if args.export_json:
        atomic_write_json(Path(args.export_json), summary)
    if not args.dry_run and not offline_mode:
        atomic_write_json(state_path, {k: v for k, v in summary.items() if k != "issues"} | {
            "issues_summary": [
                {
                    "species_code": i["species_code"],
                    "issue_code": i["issue_code"],
                    "window_valid": i["overview_window"]["valid_experience_count"],
                    "all_valid": i["overview_all"]["valid_experience_count"],
                    "status_window": i["overview_window"]["status"],
                }
                for i in summary["issues"]
            ]
        })

    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return summary


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Requirement 69 community issue-factor incremental scheduler")
    p.add_argument("--config", help="Optional JSON config file path")
    p.add_argument("--state-file", help="State file path")
    p.add_argument("--lock-file", help="Lock file path")
    p.add_argument("--status", action="store_true", help="Print scheduler status and exit")
    p.add_argument("--dry-run", action="store_true", help="Compute without writing DB tables or state")
    p.add_argument("--species", help="Comma-separated species codes, e.g. cat or cat,dog")
    p.add_argument("--issue", help="Comma-separated issue codes, e.g. STOOL_ODOR,SOFT_STOOL")
    p.add_argument("--mode", choices=["rule", "llm"], help="Attribution mode (default: rule)")
    p.add_argument("--model", help="Optional LLM model override when --mode llm")
    p.add_argument("--batch-size", type=int, default=20)
    p.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS)
    p.add_argument("--old-host", help="SSH host for old cleaning server (default root@8.130.170.148)")
    p.add_argument("--old-ssh-key", help="SSH identity file path for old cleaning server")
    p.add_argument("--knowledge-json", help="Offline exported knowledge rows JSON")
    p.add_argument("--comments-json", help="Offline exported comments JSON")
    p.add_argument("--export-json", help="Write full run output JSON to path")
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.status or (args.knowledge_json and args.comments_json):
        run(args)
        return 0

    lock_path = Path(args.lock_file or DEFAULT_LOCK_PATH)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"status": "skipped_locked", "lock_file": str(lock_path)}, ensure_ascii=False))
            return 0
        run(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
