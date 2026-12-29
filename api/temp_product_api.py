"""Internal pipeline API endpoints for the isolated temporary product workflow (Req 74)."""

from __future__ import annotations

from flask import Blueprint, jsonify, request

from services.temp_product_service import init_temp_product_tables, run_temp_product_node


temp_product_api = Blueprint("temp_product_api", __name__, url_prefix="/api/catfood/temp-products")


@temp_product_api.post("/init")
def temp_product_init():
    try:
        init_temp_product_tables()
        return jsonify({"ok": True}), 200
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@temp_product_api.post("/process")
def temp_product_process():
    """Pipeline node handler called by orchestrator worker after OCR completes."""
    try:
        payload = request.get_json(silent=True) or {}
        result = run_temp_product_node(payload)
        return jsonify(result), 200
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
