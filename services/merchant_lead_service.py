"""Durable, bounded merchant enquiries; no contact data is written to logs."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

CATEGORIES = ('宠物食品', '宠物用品', '宠物服务', '其他')

MERCHANT_TYPE_LABELS = {
    'brand': '品牌方 / 渠道商',
    'store': '线下门店',
}
MERCHANT_TYPE_ALIASES = {
    'brand': 'brand',
    '品牌方': 'brand',
    '渠道商': 'brand',
    '品牌方 / 渠道商': 'brand',
    '品牌方/渠道商': 'brand',
    'store': 'store',
    '线下门店': 'store',
    '门店': 'store',
}

LEAD_STATUSES = ('pending', 'contacted', 'onboarded', 'archived')
LEAD_STATUS_LABELS = {
    'pending': '待跟进',
    'contacted': '已联系',
    'onboarded': '已入驻',
    'archived': '已归档',
}

_MESSAGE_TYPE_PREFIX_RE = re.compile(r'^【(品牌方\s*/\s*渠道商|线下门店)】\s*')
_CN_TZ = timezone(timedelta(hours=8))


class TooManyLeads(ValueError):
    pass


def _connect():
    path = Path(os.environ.get('MERCHANT_LEADS_DB') or
                Path(__file__).resolve().parents[1] / 'var' / 'merchant-leads.sqlite3')
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('''CREATE TABLE IF NOT EXISTS merchant_leads (
        id TEXT PRIMARY KEY, created_at INTEGER NOT NULL,
        payload TEXT NOT NULL, fingerprint TEXT NOT NULL, client_hash TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        note TEXT NOT NULL DEFAULT '',
        updated_at INTEGER NOT NULL DEFAULT 0,
        updated_by TEXT NOT NULL DEFAULT '')''')
    cols = {row['name'] for row in db.execute('PRAGMA table_info(merchant_leads)').fetchall()}
    if 'status' not in cols:
        db.execute("ALTER TABLE merchant_leads ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
    if 'note' not in cols:
        db.execute("ALTER TABLE merchant_leads ADD COLUMN note TEXT NOT NULL DEFAULT ''")
    if 'updated_at' not in cols:
        db.execute('ALTER TABLE merchant_leads ADD COLUMN updated_at INTEGER NOT NULL DEFAULT 0')
    if 'updated_by' not in cols:
        db.execute("ALTER TABLE merchant_leads ADD COLUMN updated_by TEXT NOT NULL DEFAULT ''")
    db.execute('CREATE INDEX IF NOT EXISTS leads_created ON merchant_leads(created_at)')
    db.execute('CREATE INDEX IF NOT EXISTS leads_fingerprint ON merchant_leads(fingerprint, created_at)')
    db.execute('CREATE INDEX IF NOT EXISTS leads_client ON merchant_leads(client_hash, created_at)')
    db.execute('CREATE INDEX IF NOT EXISTS leads_status ON merchant_leads(status, created_at)')
    db.commit()
    return db


def _normalize_merchant_type(raw_type, message=''):
    if raw_type is not None and str(raw_type).strip():
        key = str(raw_type).strip()
        mapped = MERCHANT_TYPE_ALIASES.get(key.lower()) or MERCHANT_TYPE_ALIASES.get(key)
        if not mapped:
            raise ValueError('请选择有效的商家类型')
        return mapped
    match = _MESSAGE_TYPE_PREFIX_RE.match(str(message or '').strip())
    if match:
        label = re.sub(r'\s+', '', match.group(1))
        return 'brand' if '品牌' in label else 'store'
    return ''


def _strip_message_prefix(message: str) -> str:
    return _MESSAGE_TYPE_PREFIX_RE.sub('', str(message or '').strip()).strip()


def _format_ts(ts: int | None) -> str:
    if not ts:
        return ''
    return datetime.fromtimestamp(int(ts), tz=_CN_TZ).strftime('%Y-%m-%d %H:%M:%S')


def validate(payload):
    if not isinstance(payload, dict):
        raise ValueError('请填写完整的合作信息')
    if payload.get('consent') is not True:
        raise ValueError('请同意我们为本次合作联系您')
    result = {}
    for key, label, limit, required in (
        ('company', '商家名称', 100, True), ('contact', '联系人', 50, True),
        ('phone', '手机号', 20, True), ('category', '经营品类', 20, True),
        ('message', '合作需求', 1000, False),
    ):
        value = payload.get(key, '')
        if not isinstance(value, str):
            raise ValueError(label + '格式不正确')
        value = value.strip()
        if (required and not value) or len(value) > limit:
            raise ValueError('请检查' + label + '（最多 %s 字）' % limit)
        result[key] = value
    compact_phone = re.sub(r'[\s-]+', '', result['phone'])
    if compact_phone.startswith('+86'):
        compact_phone = compact_phone[3:]
    elif compact_phone.startswith('86') and len(compact_phone) == 13:
        compact_phone = compact_phone[2:]
    if not re.fullmatch(r'1[3-9][0-9]{9}', compact_phone):
        raise ValueError('请输入正确的 11 位大陆手机号')
    result['phone'] = compact_phone
    if result['category'] not in CATEGORIES:
        raise ValueError('请选择经营品类')
    raw_merchant_type = payload.get('merchant_type')
    if raw_merchant_type is not None and not isinstance(raw_merchant_type, str):
        raise ValueError('商家类型格式不正确')
    merchant_type = _normalize_merchant_type(raw_merchant_type, result['message'])
    if merchant_type:
        result['merchant_type'] = merchant_type
    result['consent'] = True
    result['consent_version'] = 'merchant-contact-v1'
    result['source'] = 'merchant-cooperation'
    return result


def _format_row(row) -> dict:
    payload = json.loads(row['payload'])
    raw_message = str(payload.get('message') or '')
    mtype = _normalize_merchant_type(payload.get('merchant_type'), raw_message)
    status = str(row['status'] or 'pending') if 'status' in row.keys() else 'pending'
    if status not in LEAD_STATUSES:
        status = 'pending'
    note = str(row['note'] or '') if 'note' in row.keys() else ''
    created_at = int(row['created_at'])
    updated_at = int(row['updated_at'] or 0) if 'updated_at' in row.keys() else 0
    updated_by = str(row['updated_by'] or '') if 'updated_by' in row.keys() else ''
    effective_updated = updated_at or created_at
    return {
        'id': row['id'],
        'created_at': created_at,
        'created_at_text': _format_ts(created_at),
        'updated_at': effective_updated,
        'updated_at_text': _format_ts(effective_updated),
        'updated_by': updated_by,
        'status': status,
        'status_label': LEAD_STATUS_LABELS.get(status, status),
        'note': note,
        'merchant_type': mtype,
        'merchant_type_label': MERCHANT_TYPE_LABELS.get(mtype, '未指定'),
        'clean_message': _strip_message_prefix(raw_message),
        **payload,
    }


def save_lead(payload, client_address):
    data = validate(payload)
    serialized = json.dumps(data, ensure_ascii=False, sort_keys=True)
    fingerprint = hashlib.sha256(serialized.encode()).hexdigest()
    client_hash = hashlib.sha256(str(client_address).encode()).hexdigest()
    now = int(time.time())
    db = _connect()
    try:
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT id FROM merchant_leads WHERE fingerprint=? AND created_at>?',
                              (fingerprint, now - 86400)).fetchone()
        if previous:
            return previous['id']
        count = db.execute('SELECT COUNT(*) FROM merchant_leads WHERE client_hash=? AND created_at>?',
                           (client_hash, now - 3600)).fetchone()[0]
        if count >= 10:
            raise TooManyLeads('提交较频繁，请稍后再试')
        lead_id = uuid.uuid4().hex
        db.execute(
            '''INSERT INTO merchant_leads
               (id, created_at, payload, fingerprint, client_hash, status, note, updated_at, updated_by)
               VALUES (?, ?, ?, ?, ?, 'pending', '', ?, '')''',
            (lead_id, now, serialized, fingerprint, client_hash, now),
        )
        db.commit()
        return lead_id
    finally:
        db.close()


def list_leads(limit=100):
    db = _connect()
    try:
        rows = db.execute(
            'SELECT id, created_at, payload, status, note, updated_at, updated_by '
            'FROM merchant_leads ORDER BY created_at DESC LIMIT ?',
            (limit,),
        ).fetchall()
        return [_format_row(row) for row in rows]
    finally:
        db.close()


def query_leads(*, q='', merchant_type='', category='', status='', page=1, page_size=20, limit=None):
    """Filter, count, and paginate merchant cooperation leads for the admin console."""
    q_norm = str(q or '').strip().lower()
    mtype_filter = _normalize_merchant_type(merchant_type) if str(merchant_type or '').strip() else ''
    cat_filter = str(category or '').strip()
    if cat_filter and cat_filter not in CATEGORIES:
        raise ValueError('无效的经营品类筛选')
    status_filter = str(status or '').strip()
    if status_filter and status_filter not in LEAD_STATUSES:
        raise ValueError('无效的跟进状态筛选')

    db = _connect()
    try:
        rows = db.execute(
            'SELECT id, created_at, payload, status, note, updated_at, updated_by '
            'FROM merchant_leads ORDER BY created_at DESC'
        ).fetchall()
    finally:
        db.close()

    all_items = [_format_row(row) for row in rows]
    counts = {'all': len(all_items), **{st: 0 for st in LEAD_STATUSES}}
    for item in all_items:
        st = item['status']
        if st in counts:
            counts[st] += 1

    filtered = []
    for item in all_items:
        if status_filter and item['status'] != status_filter:
            continue
        if mtype_filter and item['merchant_type'] != mtype_filter:
            continue
        if cat_filter and item.get('category') != cat_filter:
            continue
        if q_norm:
            haystack = ' '.join([
                str(item.get('company') or ''),
                str(item.get('contact') or ''),
                str(item.get('phone') or ''),
                str(item.get('message') or ''),
                str(item.get('note') or ''),
                str(item.get('merchant_type_label') or ''),
            ]).lower()
            if q_norm not in haystack:
                continue
        filtered.append(item)

    total = len(filtered)
    if limit is not None:
        capped = min(500, max(1, int(limit)))
        sliced = filtered[:capped]
        return {
            'items': sliced,
            'total': total,
            'page': 1,
            'page_size': capped,
            'counts': counts,
        }

    p = max(1, int(page))
    ps = min(100, max(1, int(page_size)))
    start = (p - 1) * ps
    return {
        'items': filtered[start : start + ps],
        'total': total,
        'page': p,
        'page_size': ps,
        'counts': counts,
    }


def update_lead(lead_id, *, status=None, note=None, actor=''):
    """Update follow-up status and/or operator note on a merchant cooperation lead."""
    lid = str(lead_id or '').strip()
    if not lid or len(lid) > 64:
        raise LookupError('线索不存在')

    sets = []
    params = []
    if status is not None:
        st = str(status).strip()
        if st not in LEAD_STATUSES:
            raise ValueError('无效的跟进状态')
        sets.append('status=?')
        params.append(st)
    if note is not None:
        if not isinstance(note, str):
            raise ValueError('备注必须为文本')
        cleaned_note = note.strip()
        if len(cleaned_note) > 500:
            raise ValueError('备注最多 500 字')
        sets.append('note=?')
        params.append(cleaned_note)
    if not sets:
        raise ValueError('请至少提供 status 或 note')

    now = int(time.time())
    sets.append('updated_at=?')
    params.append(now)
    sets.append('updated_by=?')
    params.append(str(actor or '').strip()[:128])
    params.append(lid)

    db = _connect()
    try:
        db.execute('BEGIN IMMEDIATE')
        cur = db.execute(f"UPDATE merchant_leads SET {', '.join(sets)} WHERE id=?", tuple(params))
        if cur.rowcount == 0:
            db.rollback()
            raise LookupError('线索不存在')
        row = db.execute(
            'SELECT id, created_at, payload, status, note, updated_at, updated_by '
            'FROM merchant_leads WHERE id=?',
            (lid,),
        ).fetchone()
        db.commit()
        return _format_row(row)
    finally:
        db.close()
