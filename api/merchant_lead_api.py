"""Public enquiry intake and existing-admin-only retrieval & follow-up."""
from flask import Blueprint, current_app, jsonify, request, session
from api.enterprise_api import admin_required
from services.merchant_lead_service import (
    TooManyLeads,
    list_leads,
    query_leads,
    save_lead,
    update_lead,
)

merchant_lead_api = Blueprint('merchant_lead_api', __name__, url_prefix='/api')


def _client_ip() -> str:
    """Resolve real client IP when behind local Nginx reverse proxy."""
    remote = (request.remote_addr or '').strip()
    if remote in ('127.0.0.1', '::1'):
        real_ip = (request.headers.get('X-Real-IP') or '').strip()
        if real_ip:
            return real_ip
        forwarded = (request.headers.get('X-Forwarded-For') or '').strip()
        if forwarded:
            first = forwarded.split(',', 1)[0].strip()
            if first:
                return first
    return remote


def _admin_actor() -> str:
    user = session.get('workbench_user') or {}
    return str(user.get('name') or user.get('username') or 'admin-token').strip()


@merchant_lead_api.post('/merchant-leads')
def submit_merchant_lead():
    if not request.is_json:
        return jsonify(ok=False, message='请使用 JSON 提交'), 415
    # Bounded read also covers streamed requests without Content-Length.
    raw = request.stream.read(16385)
    if len(raw) > 16384:
        return jsonify(ok=False, message='提交内容过长'), 413
    try:
        payload = current_app.json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return jsonify(ok=False, message='提交格式不正确'), 400
    try:
        lead_id = save_lead(payload, _client_ip())
    except TooManyLeads as exc:
        return jsonify(ok=False, message=str(exc)), 429
    except ValueError as exc:
        return jsonify(ok=False, message=str(exc)), 400
    except Exception:
        return jsonify(ok=False, message='暂时无法保存，请稍后重试'), 503
    return jsonify(ok=True, id=lead_id), 201


@merchant_lead_api.get('/admin/merchant-leads')
@admin_required
def merchant_leads_list():
    has_filter_or_paging = any(
        request.args.get(key) not in (None, '')
        for key in ('q', 'merchant_type', 'category', 'status', 'page', 'page_size')
    )
    try:
        if has_filter_or_paging:
            page = int(request.args.get('page', 1))
            page_size = int(request.args.get('page_size', 20))
            result = query_leads(
                q=request.args.get('q', ''),
                merchant_type=request.args.get('merchant_type', ''),
                category=request.args.get('category', ''),
                status=request.args.get('status', ''),
                page=page,
                page_size=page_size,
            )
        else:
            limit = min(500, max(1, int(request.args.get('limit', 100))))
            result = query_leads(limit=limit)
    except ValueError as exc:
        return jsonify(ok=False, message=str(exc)), 400
    response = jsonify(ok=True, **result)
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@merchant_lead_api.patch('/admin/merchant-leads/<lead_id>')
@admin_required
def merchant_lead_update(lead_id):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(ok=False, message='提交格式不正确'), 400
    try:
        item = update_lead(
            lead_id,
            status=payload.get('status') if 'status' in payload else None,
            note=payload.get('note') if 'note' in payload else None,
            actor=_admin_actor(),
        )
    except LookupError as exc:
        return jsonify(ok=False, message=str(exc)), 404
    except ValueError as exc:
        return jsonify(ok=False, message=str(exc)), 400
    except Exception:
        return jsonify(ok=False, message='更新失败，请稍后重试'), 503
    response = jsonify(ok=True, item=item)
    response.headers['Cache-Control'] = 'private, no-store'
    return response
