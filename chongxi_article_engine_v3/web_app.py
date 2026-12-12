"""Local web interface for the article engine."""
import json
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from flask import Flask, jsonify, redirect, render_template, request, session
from werkzeug.middleware.proxy_fix import ProxyFix

ROOT = Path(__file__).resolve().parent
RUNS = ROOT / 'web_runs'
app = Flask(__name__)
if os.getenv('ARTICLE_REQUIRE_LOGIN') == '1':
    app.secret_key = os.environ['CHONGXI_SESSION_SECRET']
    app.wsgi_app = ProxyFix(app.wsgi_app, x_prefix=1)

    @app.before_request
    def require_workbench_login():
        if (session.get('workbench_user') or {}).get('role') in {'data_admin', 'member'}:
            return None
        if request.path.startswith('/api/'):
            return jsonify(error='请先登录工作台。'), 401
        return redirect('/login?return_to=/article/')
jobs = {}
lock = threading.Lock()


def execute(job_id, theme, category, mode, minimum):
    directory = RUNS / job_id
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    command = [sys.executable, str(ROOT / 'main.py'), '--source', 'servers',
               '--theme', theme, '--output-dir', str(directory), '--min-samples', str(minimum)]
    if category:
        command += ['--category', category]
    if mode == 'audit':
        command.append('--audit-only')
    elif mode == 'summary':
        command.append('--summarize-fields')
    try:
        p = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=86400)
        result = {'state': 'done' if p.returncode == 0 else 'failed',
                  'message': (p.stdout if p.returncode == 0 else p.stderr)[-4000:]}
        audit = directory / '01_join_audit.json'
        if audit.exists():
            a = json.loads(audit.read_text(encoding='utf-8'))
            result['audit'] = {'matched_rows': a['matched_rows'], 'unique_comments': a['unique_comments'],
                               'ambiguous_count': len(a['ambiguous_comment_ids'])}
        result['articles'] = [{'name': f.name, 'text': f.read_text(encoding='utf-8')}
                              for f in sorted(directory.glob('08_article_*.md'))]
        summary = directory / 'field_summary.json'
        if summary.exists():
            result['summary'] = json.loads(summary.read_text(encoding='utf-8'))
        if (directory / '06_topics.json').exists():
            result['topic_count'] = len(json.loads((directory / '06_topics.json').read_text(encoding='utf-8')))
    except Exception as exc:
        result = {'state': 'failed', 'message': str(exc)}
    with lock:
        jobs[job_id].update(result)


@app.get('/')
def index():
    return render_template('index.html')


@app.post('/api/jobs')
def create_job():
    body = request.get_json(silent=True) or {}
    theme = body.get('theme', '')
    category = body.get('category', '')
    mode = body.get('mode', 'audit')
    minimum = body.get('min_samples', 10)
    if not isinstance(theme, str) or not theme.strip() or len(theme) > 255:
        return jsonify(error='请输入有效的健康主题'), 400
    if category not in ('', '猫', '狗') or mode not in ('audit', 'summary'):
        return jsonify(error='请选择有效的分类和操作'), 400
    if not isinstance(minimum, int) or isinstance(minimum, bool) or not 1 <= minimum <= 10000:
        return jsonify(error='最低样本数须为 1 至 10000 的整数'), 400
    with lock:
        if any(j['state'] == 'running' for j in jobs.values()):
            return jsonify(error='已有任务运行中，请等待完成。'), 409
        job_id = uuid.uuid4().hex
        jobs[job_id] = {'state': 'running', 'mode': mode, 'theme': theme.strip()}
    threading.Thread(target=execute, args=(job_id, theme.strip(), category, mode, minimum), daemon=True).start()
    return jsonify(id=job_id)


@app.get('/api/jobs/<job_id>')
def get_job(job_id):
    with lock:
        result = jobs.get(job_id)
        if result is None:
            return jsonify(error='任务不存在，服务重启后任务状态不会保留。'), 404
        response = dict(result)
    progress = RUNS / job_id / 'progress.json'
    if response['state'] == 'running' and progress.exists():
        try:
            response['progress'] = json.loads(progress.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass
    return jsonify(response)


@app.get('/api/active')
def active_job():
    with lock:
        job_id = next((k for k,v in jobs.items() if v['state'] == 'running'), None)
        if job_id is None and jobs:
            job_id = next(reversed(jobs))
    return jsonify(id=job_id)


if __name__ == '__main__':
    app.run(host='127.0.0.1', port=15390, debug=False, threaded=True)
