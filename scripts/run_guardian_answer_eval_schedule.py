#!/usr/bin/env python3
"""Incremental & single-conversation runner for Pet Guardian sidecar quality evaluation.

Examples:
  # Dry-run rules-only audit on last 24h replies (zero DB writes, zero LLM cost)
  python scripts/run_guardian_answer_eval_schedule.py --hours 24 --rules-only --dry-run

  # Incremental scheduled batch (rules + Qwen judge)
  python scripts/run_guardian_answer_eval_schedule.py --hours 24 --limit 100

  # Evaluate one specific conversation in detail
  python scripts/run_guardian_answer_eval_schedule.py --conversation-id <32-hex-id> --force
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.guardian_answer_eval_service import (  # noqa: E402
    evaluate_conversation,
    evaluate_recent_messages,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pet Guardian sidecar answer quality evaluator")
    parser.add_argument("--conversation-id", default="", help="Evaluate a single conversation ID (32-hex)")
    parser.add_argument("--hours", type=int, default=24, help="Lookback hours for batch scan (default: 24)")
    parser.add_argument("--limit", type=int, default=100, help="Max assistant messages per batch (default: 100)")
    parser.add_argument("--rules-only", action="store_true", help="Run Layer-1 rules only (skip LLM judge)")
    parser.add_argument("--force", action="store_true", help="Re-evaluate messages that already have eval records")
    parser.add_argument("--dry-run", action="store_true", help="Read-only preview without writing to MySQL")
    parser.add_argument("--json", action="store_true", help="Output full JSON payload")
    args = parser.parse_args(argv)

    use_llm = not args.rules_only
    if args.conversation_id.strip():
        result = evaluate_conversation(
            args.conversation_id.strip(),
            use_llm=use_llm,
            force=args.force,
            dry_run=args.dry_run,
        )
    else:
        result = evaluate_recent_messages(
            hours=args.hours,
            limit=args.limit,
            use_llm=use_llm,
            force=args.force,
            dry_run=args.dry_run,
        )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        mode = "DRY-RUN" if args.dry_run else "PERSISTED"
        print(
            f"[{mode}] evaluated={result.get('evaluated_count', 0)} "
            f"conversations={result.get('conversations_touched', 1)} "
            f"low_score={result.get('low_score_count', sum(1 for i in result.get('items', []) if i['overall_score'] <= 3))}"
        )
        if "issue_breakdown" in result:
            print("issue_breakdown:", json.dumps(result["issue_breakdown"], ensure_ascii=False))
        low_items = [i for i in result.get("items", []) if i["overall_score"] <= 3]
        for item in low_items[:15]:
            print(
                f"  - conv={item['conversation_id'][:8]} msg={item['assistant_message_id'][:8]} "
                f"score={item['overall_score']}(K{item['knowledge_score']}/F{item['flow_score']}/A{item['assembly_score']}) "
                f"[{item['primary_issue_label']}] {item['diagnosis']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
