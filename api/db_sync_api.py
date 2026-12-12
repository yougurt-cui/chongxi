"""Database sync API -- incremental sync from local MySQL to remote server."""

from flask import Blueprint, jsonify, request, session

from api.enterprise_api import admin_required
from services.db_sync_service import SYNC_TABLES, sync_tables

db_sync_api = Blueprint("db_sync_api", __name__, url_prefix="/api/sync")

# 本接口允许同步的表：两张原始评论表 + 抖音帖子表
SYNCABLE_TABLES = (
    "douyin_raw_comments",
    "xiaohongshu_raw_comments",
    "douyin_raw_content",
)
# 兼容旧引用（2026-10-26 前只有两张评论表）
RAW_COMMENT_TABLES = SYNCABLE_TABLES


@db_sync_api.post('/cloud-douyin')
@admin_required
def pull_cloud_douyin():
    """Pull the configured Windows crawler files; optional dry_run validates only."""
    if (session.get('workbench_user') or {}).get('role') == 'member':
        return jsonify({'ok': False, 'error': '需要数据管理员权限'}), 403
    payload = request.get_json(silent=True) if request.get_data() else {}
    if not isinstance(payload, dict) or set(payload) - {'dry_run', 'filename'}:
        return jsonify({'ok': False, 'error': '仅支持 dry_run 和 filename'}), 400
    dry_run = payload.get('dry_run', False)
    if not isinstance(dry_run, bool):
        return jsonify({'ok': False, 'error': 'dry_run 必须为布尔值'}), 400
    try:
        from services.cloud_douyin_pull_service import pull_and_import, validate_filename
        if 'filename' in payload:
            validate_filename(payload['filename'])
        return jsonify(pull_and_import(dry_run=dry_run, filename=payload.get('filename')))
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 409
    except Exception:
        import logging
        logging.getLogger(__name__).exception('cloud_douyin_pull_failed')
        return jsonify({'ok': False, 'error': '拉取或导入失败，请检查服务日志；部分数据可能已经导入'}), 500



@db_sync_api.post('/experience-terms/reconcile')
@admin_required
def reconcile_experience_terms():
    if (session.get('workbench_user') or {}).get('role') == 'member':
        return jsonify({'ok': False, 'error': '需要数据管理员权限'}), 403
    payload = request.get_json(silent=True) if request.get_data() else {}
    if not isinstance(payload, dict) or set(payload) - {'dry_run', 'filename'} or type(payload.get('dry_run', False)) is not bool:
        return jsonify({'ok': False, 'error': '仅支持 dry_run 和 filename'}), 400
    try:
        from services.experience_csv_reconcile_service import reconcile
        return jsonify(reconcile(dry_run=payload.get('dry_run', False), filename=payload.get('filename')))
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 409
    except Exception:
        import logging
        logging.getLogger(__name__).exception('experience_terms_reconcile_failed')
        return jsonify({'ok': False, 'error': '检索词同步失败，请检查日志后重试'}), 500


def _normalize_raw_comment_tables(value):
    """Only allow the raw comment/content source tables through this endpoint."""
    if value in (None, []):
        return list(SYNCABLE_TABLES)
    if not isinstance(value, list):
        raise ValueError("tables 必须是数组")
    tables = list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))
    if not tables:
        return list(SYNCABLE_TABLES)
    unsupported = [table for table in tables if table not in SYNCABLE_TABLES]
    if unsupported:
        raise ValueError(
            "该接口只允许同步原始数据表: " + ", ".join(SYNCABLE_TABLES)
        )
    return tables


@db_sync_api.post("/db")
@admin_required
def sync_db():
    """Incrementally sync raw Douyin/Xiaohongshu comments and Douyin posts.

    POST /api/sync/db
    Body (optional):
        { "tables": ["douyin_raw_comments"], "dry_run": false }

    Sync strategy:
        Append-only key-based sync. The service checks remote rows by each
        table's business key and inserts only keys missing from the remote DB.
        This endpoint never runs extraction and never creates brand-health tables.
    """
    payload = request.get_json(silent=True) or {}
    dry_run = bool(payload.get("dry_run", False))

    try:
        tables = _normalize_raw_comment_tables(payload.get("tables"))
        result = sync_tables(tables=tables, dry_run=dry_run)
        status_code = 200 if result.get("ok") else 500
        return jsonify(result), status_code
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@db_sync_api.get("/db/tables")
@admin_required
def list_sync_tables():
    """List raw source tables accepted by this endpoint."""
    tables = []
    for name in SYNCABLE_TABLES:
        spec = SYNC_TABLES[name]
        tables.append({
            "table": name,
            "watermark_col": spec["watermark_col"],
            "key_cols": spec["key_cols"],
            "columns": spec["select_cols"],
        })
    return jsonify({"ok": True, "tables": tables}), 200
