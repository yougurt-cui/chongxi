#!/usr/bin/env python3
"""Collect knowledge for consolidated comment questions using three online-search models."""
import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path("/home/admin/projects/chongxi")
sys.path.insert(0, str(ROOT))
import pymysql
from app_config import get_mysql_config
from services.multi_model_prompt_service import collection_bases

PROVIDERS = ['qwen', 'doubao', 'deepseek']
TERMINAL = {'completed', 'partial_failed', 'success', 'parse_failed', 'api_failed', 'failed', 'done', 'error'}


def fetch_questions(limit, include_review=False, topic_contains=None):
    cfg = get_mysql_config(database='csv_labeling')
    cfg.update(cursorclass=pymysql.cursors.DictCursor, read_timeout=120)
    with pymysql.connect(**cfg) as db, db.cursor() as cur:
        cur.execute('''SELECT knowledge_base_code,knowledge_base,knowledge_type,standard_question,original_questions,topics
                       FROM douyin_comment_question_routing_consolidated
                       ORDER BY knowledge_base_code,knowledge_type,standard_question''')
        rows = cur.fetchall()
    bases = {b['code']: b for b in collection_bases()['bases']}
    out, skipped = [], 0
    for row in rows:
        topics = row['topics']
        if isinstance(topics, str):
            topics = json.loads(topics)
        if topic_contains and not any(topic_contains in t for t in (topics or []) if isinstance(t, str)):
            continue
        sources = row['original_questions']
        if isinstance(sources, str):
            sources = json.loads(sources)
        if not isinstance(sources, list) or not sources:
            skipped += 1
            continue
        eligible = [s for s in sources if include_review or not (s.get('row_review_required') or s.get('item_review_required'))]
        base = bases.get(row['knowledge_base_code'])
        question = row['standard_question']
        if not eligible or not base or not isinstance(question, str) or not question.strip():
            skipped += 1
            continue
        templates = {s.get('template_code') for s in eligible}
        active = {t['code'] for t in base['templates']}
        # Conflicting or obsolete template recommendations require review.
        if len(templates) != 1 or not templates.issubset(active):
            skipped += 1
            continue
        key = hashlib.sha256(json.dumps([row['knowledge_base_code'], row['knowledge_type'], question], ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        out.append({'key': key, 'knowledge_base': row['knowledge_base_code'], 'knowledge_type': row['knowledge_type'],
                    'question': question, 'template_code': next(iter(templates)),
                    'source_question_ids': sorted({s['question_id'] for s in eligible})})
        if limit and len(out) >= limit:
            break
    return out, skipped


def request(method, url, token, payload=None):
    data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    req = Request(url, data=data, method=method, headers={'X-Admin-Token': token, 'Content-Type': 'application/json'})
    try:
        with urlopen(req, timeout=60) as response:
            body = response.read().decode('utf-8')
            return response.status, json.loads(body) if body else {}
    except HTTPError as exc:
        # A server error after POST may mean the task was created: do not retry blindly.
        return exc.code, {'error': exc.read().decode('utf-8', 'replace')[:500]}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--limit', type=int, default=10, help='最多提交的问题数，0 为全部，默认 10')
    p.add_argument('--topic-contains', help='仅处理主题包含指定文字的问题')
    p.add_argument('--include-review', action='store_true', help='包括需要复核的来源')
    p.add_argument('--snapshot', help='读取预先筛选的 JSON 快照，避免跨服务器访问数据库')
    p.add_argument('--export-snapshot', help='只读导出筛选后的问题快照')
    p.add_argument('--run', action='store_true', help='真实提交；默认只预览')
    p.add_argument('--ledger', default=str(ROOT / 'var/comment-question-collection/ledger.sqlite3'))
    p.add_argument('--poll-sec', type=int, default=10)
    p.add_argument('--timeout-sec', type=int, default=2100)
    args = p.parse_args()
    if args.limit < 0 or args.poll_sec < 1 or args.timeout_sec < 1:
        p.error('参数范围无效')
    if args.snapshot:
        if args.topic_contains or args.include_review:
            p.error('快照已筛选，不能同时指定主题或复核选项')
        questions = json.loads(Path(args.snapshot).read_text(encoding='utf-8'))['questions']
        if args.limit:
            questions = questions[:args.limit]
        skipped = 0
    else:
        questions, skipped = fetch_questions(args.limit, args.include_review, args.topic_contains)
    if args.export_snapshot:
        if args.run:
            p.error('导出快照不能与运行同时使用')
        target = Path(args.export_snapshot)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({'questions': questions}, ensure_ascii=False, indent=2), encoding='utf-8')
        os.chmod(target, 0o600)
    print('可处理: %d；跳过组: %d；模型: %s；联网搜索: 开' % (len(questions), skipped, ','.join(PROVIDERS)), flush=True)
    if not args.run:
        for q in questions:
            print(json.dumps(q, ensure_ascii=False))
        return 0
    token = os.getenv('MINIPROGRAM_ADMIN_TOKEN', '').strip()
    if not token:
        p.error('请通过环境变量提供 MINIPROGRAM_ADMIN_TOKEN')
    base = os.getenv('API_BASE', 'http://127.0.0.1:15386').rstrip('/')
    ledger = Path(args.ledger)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    lock = ledger.with_suffix('.lock').open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit('已有采集进程正在使用该台账')
    db = sqlite3.connect(ledger)
    db.execute('''CREATE TABLE IF NOT EXISTS tasks (key TEXT PRIMARY KEY, payload TEXT NOT NULL,
               state TEXT NOT NULL, task_id TEXT, detail TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)''')
    db.commit()
    for q in questions:
        prev = db.execute('SELECT state,task_id FROM tasks WHERE key=?', (q['key'],)).fetchone()
        if prev and prev[0] in ('submitting', 'submit_unknown'):
            print('提交结果不确定，需人工核对后处理:', q['key'], flush=True)
            continue
        if prev and prev[0] == 'finished':
            continue
        if prev and prev[0] == 'running' and prev[1]:
            task_id = prev[1]
        else:
            payload = {'question': q['question'], 'knowledge_base': q['knowledge_base'],
                       'template_code': q['template_code'], 'providers': PROVIDERS, 'web_search': True}
            db.execute('INSERT OR REPLACE INTO tasks(key,payload,state,task_id,detail,updated_at) VALUES(?,?,?,?,?,CURRENT_TIMESTAMP)',
                       (q['key'], json.dumps(q, ensure_ascii=False), 'submitting', None, None)); db.commit()
            try:
                status, body = request('POST', base + '/api/admin/multi-model/tasks', token, payload)
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                db.execute('UPDATE tasks SET state=?,detail=?,updated_at=CURRENT_TIMESTAMP WHERE key=?', ('submit_unknown', str(exc)[:500], q['key'])); db.commit()
                print('提交结果不确定，停止:', q['key'], flush=True); return 1
            task_id = body.get('task_id') or (body.get('task') or {}).get('id') if isinstance(body, dict) else None
            if status != 202 or not task_id:
                state = 'submit_rejected' if 400 <= status < 500 else 'submit_unknown'
                db.execute('UPDATE tasks SET state=?,detail=?,updated_at=CURRENT_TIMESTAMP WHERE key=?', (state, json.dumps(body, ensure_ascii=False), q['key'])); db.commit()
                print('提交失败，停止:', status, state, flush=True); return 1
            db.execute('UPDATE tasks SET state=?,task_id=?,updated_at=CURRENT_TIMESTAMP WHERE key=?', ('running', str(task_id), q['key'])); db.commit()
        print('任务 %s: %s' % (task_id, q['question']), flush=True)
        deadline = time.monotonic() + args.timeout_sec
        while time.monotonic() < deadline:
            try:
                status, detail = request('GET', base + '/api/admin/multi-model/tasks/' + str(task_id), token)
                task_status = str((detail.get('task') or {}).get('status') or '') if isinstance(detail, dict) else ''
                if status == 200 and task_status in TERMINAL:
                    responses = [{'provider': x.get('provider'), 'status': x.get('status'),
                                  'search_metadata': x.get('search_metadata'), 'prompt_tokens': x.get('prompt_tokens'),
                                  'completion_tokens': x.get('completion_tokens')} for x in detail.get('responses', [])]
                    db.execute('UPDATE tasks SET state=?,detail=?,updated_at=CURRENT_TIMESTAMP WHERE key=?',
                               ('finished', json.dumps({'status': task_status, 'responses': responses}, ensure_ascii=False), q['key'])); db.commit()
                    print('终态:', task_status, '联网状态:', json.dumps(responses, ensure_ascii=False), flush=True)
                    break
            except (URLError, TimeoutError, OSError, ValueError):
                pass
            time.sleep(args.poll_sec)
        else:
            print('轮询超时，保留任务号，下次可续接:', task_id, flush=True)
            db.close(); return 1
    db.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
