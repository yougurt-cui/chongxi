"""Read-only API for Requirement 69 community issue-factor comparison and overview cards."""
from __future__ import annotations

from flask import Blueprint, jsonify, request

from services.community_issue_factor_service import (
    DEFAULT_WINDOW_DAYS,
    get_issue_community_overview,
    get_issue_factors_comparison,
)

community_overview_api = Blueprint("community_overview_api", __name__)


def _resolve_issue_code(issue_code: str, question: str) -> str:
    if issue_code:
        return issue_code.strip().upper()
    if question:
        from services.guardian_task_knowledge import identify_issues

        issues = identify_issues(question.strip())
        if issues:
            return str(issues[0].get("issue_code") or "").strip().upper()
    return ""


@community_overview_api.route("/api/community/issue-overview", methods=["GET"])
def api_community_issue_overview():
    species = (request.args.get("species") or "cat").strip().lower()
    if species not in ("cat", "dog"):
        return jsonify({"ok": False, "error": "invalid species; expected cat or dog"}), 400
    question = (request.args.get("question") or "").strip()
    issue_code = _resolve_issue_code(request.args.get("issue_code") or "", question)
    if not issue_code:
        return jsonify({"ok": False, "error": "missing or unrecognized issue_code / question"}), 400
    try:
        window_days = int(request.args.get("window_days") or DEFAULT_WINDOW_DAYS)
    except ValueError:
        return jsonify({"ok": False, "error": "invalid window_days"}), 400

    overview = get_issue_community_overview(
        species,
        issue_code,
        preferred_window_days=window_days,
    )
    if not overview:
        return jsonify(
            {
                "ok": True,
                "status": "no_data",
                "species_code": species,
                "issue_code": issue_code,
                "community_overview": None,
            }
        )
    return jsonify(
        {
            "ok": True,
            "status": "ready",
            "species_code": species,
            "issue_code": issue_code,
            "community_overview": overview,
        }
    )


@community_overview_api.route("/api/community/issue-factors", methods=["GET"])
def api_community_issue_factors():
    species = (request.args.get("species") or "cat").strip().lower()
    if species not in ("cat", "dog"):
        return jsonify({"ok": False, "error": "invalid species; expected cat or dog"}), 400
    question = (request.args.get("question") or "").strip()
    issue_code = _resolve_issue_code(request.args.get("issue_code") or "", question)
    if not issue_code:
        return jsonify({"ok": False, "error": "missing or unrecognized issue_code / question"}), 400
    try:
        window_days = int(request.args.get("window_days") or DEFAULT_WINDOW_DAYS)
    except ValueError:
        return jsonify({"ok": False, "error": "invalid window_days"}), 400

    data = get_issue_factors_comparison(
        species,
        issue_code,
        window_days=window_days,
    )
    return jsonify({"ok": True, **data})
