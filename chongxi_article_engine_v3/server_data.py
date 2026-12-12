"""Read existing production tables over SSH; database credentials stay on servers."""
import base64
import json
import os
import shlex
import subprocess
import sys


REMOTE = r'''
import json, re, sys
import pymysql
from dotenv import load_dotenv
sys.path.insert(0, '/home/admin/projects/chongxi')
load_dotenv('/home/admin/projects/chongxi/.env')
from app_config import get_mysql_config
kind = sys.argv[1]
payload = json.loads(sys.stdin.read())
cfg = get_mysql_config(database='chongxi_model_knowledge' if kind == 'terms' else 'csv_labeling')
cfg.update(cursorclass=pymysql.cursors.SSDictCursor, connect_timeout=15, read_timeout=120)
norm = lambda x: re.sub(r'\s+', '', str(x or '')).casefold()
keys = set(payload.get('keywords', []))
sql = ('SELECT * FROM experience_search_term' if kind == 'terms' else
       'SELECT * FROM douyin_comment_typed_extraction')
with pymysql.connect(**cfg) as db, db.cursor() as cur:
    cur.execute('SET SESSION TRANSACTION READ ONLY')
    cur.execute(sql)
    for row in cur:
        if kind == 'comments' and norm(row.get('search_keyword')) not in keys:
            continue
        print(json.dumps(row, ensure_ascii=False, default=str))
'''


def read_server(host, kind, keywords=()):
    if not host or host.startswith('-'):
        raise ValueError('无效 SSH 主机')
    # Encode the fixed program to avoid shell interpolation of queries or terms.
    encoded = base64.b64encode(REMOTE.encode()).decode('ascii')
    program = "import base64;exec(base64.b64decode(%r))" % encoded
    remote = '/home/admin/projects/chongxi/.venv/bin/python -c %s %s' % (
        shlex.quote(program), shlex.quote(kind))
    if kind == 'terms' and os.getenv('ARTICLE_TERMS_LOCAL') == '1':
        command = [sys.executable, '-c', program, kind]
    else:
        command = ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                   '-o', 'ConnectTimeout=15', '-o', 'ServerAliveInterval=15',
                   '-o', 'ServerAliveCountMax=4']
        key = os.getenv('ARTICLE_OLD_SSH_KEY') if kind == 'comments' else None
        if key:
            command.extend(['-i', key, '-o', 'IdentitiesOnly=yes'])
        command.extend([host, remote])
    proc = subprocess.run(command, input=json.dumps({'keywords': list(keywords)}, ensure_ascii=False),
                          text=True, capture_output=True, timeout=300)
    if proc.returncode:
        raise RuntimeError('无法读取 %s 的 %s 表: %s' % (host, kind, proc.stderr.strip()))
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


def load_server_data(theme, category, new_host='chongxi', old_host='chongxi-old'):
    from main import JSON_FIELDS, norm
    new_host = os.getenv('ARTICLE_NEW_HOST', new_host)
    old_host = os.getenv('ARTICLE_OLD_HOST', old_host)
    terms = read_server(new_host, 'terms')
    keys = {norm(t['search_term']) for t in terms if t.get('health_topic') == theme
            and (not category or t.get('category') == category)}
    comments = read_server(old_host, 'comments', keys) if keys else []
    for row in terms + comments:
        for name in JSON_FIELDS & row.keys():
            value = row[name]
            if isinstance(value, str) and value.strip().startswith(('[', '{')):
                row[name] = json.loads(value)
    return terms, comments
