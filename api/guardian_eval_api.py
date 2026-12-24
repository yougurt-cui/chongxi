"""Admin-only API routes for Pet Guardian sidecar quality evaluation & monitoring."""
from __future__ import annotations

import logging
from flask import Blueprint, jsonify, request

from api.enterprise_api import admin_required
from services.guardian_answer_eval_service import (
    evaluate_conversation,
    evaluate_recent_messages,
    get_conversation_eval_detail,
    list_eval_conversations,
)

guardian_eval_api = Blueprint("guardian_eval_api", __name__, url_prefix="/api/admin/guardian-evals")
logger = logging.getLogger(__name__)


def _no_store(payload: dict, status: int = 200):
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "private, no-store"
    return resp, status


@guardian_eval_api.get("/conversations")
@admin_required
def list_guardian_eval_conversations():
    try:
        max_score_raw = request.args.get("max_score", "").strip()
        hours_raw = request.args.get("hours", "").strip()
        result = list_eval_conversations(
            q=request.args.get("q", ""),
            issue_type=request.args.get("issue_type", ""),
            max_score=int(max_score_raw) if max_score_raw else None,
            hours=int(hours_raw) if hours_raw else None,
            page=int(request.args.get("page", 1)),
            page_size=int(request.args.get("page_size", 20)),
        )
        return _no_store(result, 200)
    except ValueError as exc:
        return _no_store({"ok": False, "message": str(exc)}, 400)
    except Exception:
        logger.exception("guardian_eval_list_failed")
        return _no_store({"ok": False, "message": "质检列表加载失败"}, 500)


@guardian_eval_api.get("/conversations/<conversation_id>")
@admin_required
def get_guardian_eval_conversation_detail(conversation_id: str):
    try:
        result = get_conversation_eval_detail(conversation_id)
        return _no_store(result, 200)
    except LookupError as exc:
        return _no_store({"ok": False, "message": str(exc)}, 404)
    except ValueError as exc:
        return _no_store({"ok": False, "message": str(exc)}, 400)
    except Exception:
        logger.exception("guardian_eval_detail_failed")
        return _no_store({"ok": False, "message": "会话回放加载失败"}, 500)


@guardian_eval_api.post("/conversations/<conversation_id>/evaluate")
@admin_required
def trigger_conversation_evaluation(conversation_id: str):
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return _no_store({"ok": False, "message": "请求体必须为 JSON 对象"}, 400)
    use_llm = bool(payload.get("use_llm", True))
    force = bool(payload.get("force", True))
    try:
        result = evaluate_conversation(conversation_id, use_llm=use_llm, force=force)
        return _no_store(result, 200)
    except LookupError as exc:
        return _no_store({"ok": False, "message": str(exc)}, 404)
    except ValueError as exc:
        return _no_store({"ok": False, "message": str(exc)}, 400)
    except Exception:
        logger.exception("guardian_eval_single_failed")
        return _no_store({"ok": False, "message": "会话打分失败，请稍后重试"}, 500)


@guardian_eval_api.post("/run")
@admin_required
def trigger_batch_evaluation():
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return _no_store({"ok": False, "message": "请求体必须为 JSON 对象"}, 400)
    try:
        hours = int(payload.get("hours", 24))
        limit = int(payload.get("limit", 100))
        use_llm = bool(payload.get("use_llm", True))
        force = bool(payload.get("force", False))
        result = evaluate_recent_messages(hours=hours, limit=limit, use_llm=use_llm, force=force)
        return _no_store(result, 200)
    except ValueError as exc:
        return _no_store({"ok": False, "message": str(exc)}, 400)
    except Exception:
        logger.exception("guardian_eval_batch_failed")
        return _no_store({"ok": False, "message": "批量扫描打分失败，请稍后重试"}, 500)
