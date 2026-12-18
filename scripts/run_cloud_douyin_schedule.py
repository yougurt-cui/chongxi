"""Import stable CSV exports from the old server and reconcile search terms."""
import logging
import json
import shlex
import subprocess
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import requests

from services.cloud_douyin_pull_service import validate_filename
from scripts import run_experience_topics_schedule as topics_schedule

ENDPOINT = 'http://127.0.0.1:15386/api/sync/cloud-douyin'
RECONCILE_ENDPOINT = 'http://127.0.0.1:15386/api/sync/experience-terms/reconcile'
# Destination-specific state: versions imported to the new server must not be
# treated as already imported to the old server after changing the destination.
STATE = Path('/var/lib/chongxi-cloud-douyin/imports-8.130.170.148.sqlite3')
LOG = logging.getLogger(__name__)


REMOTE_MANIFEST = r"""
import json,re,time
from pathlib import Path
p=Path('/home/admin/data/chongxi/douyin_csv')
if not p.is_dir(): raise RuntimeError('CSV directory missing')
rows=[]
for f in sorted(p.iterdir()):
 if f.is_symlink() or not f.is_file() or not re.fullmatch(r'search_(?:comments|contents)_[A-Za-z0-9_.-]+\.csv',f.name): continue
 st=f.stat()
 rows.append({'name':f.name,'size':st.st_size,'ticks':str(st.st_mtime_ns),'ready':st.st_size>0 and time.time()-st.st_mtime>=60})
print(json.dumps(rows))
"""

REMOTE_IMPORT = r"""
import io,json,re,subprocess,sys,tempfile,time,zipfile
from pathlib import Path
name=sys.argv[1]
if not re.fullmatch(r'search_(?:comments|contents)_[A-Za-z0-9_.-]+\.csv',name): raise ValueError('invalid filename')
p=Path('/home/admin/data/chongxi/douyin_csv')/name
if p.is_symlink() or not p.is_file(): raise ValueError('invalid file')
a=p.stat()
if not 0<a.st_size<=200*1024*1024 or time.time()-a.st_mtime<60: raise ValueError('file not ready')
with tempfile.TemporaryFile() as archive:
 with zipfile.ZipFile(archive,'w',compression=zipfile.ZIP_DEFLATED) as z: z.write(p,name)
 b=p.stat()
 if (a.st_ino,a.st_size,a.st_mtime_ns)!=(b.st_ino,b.st_size,b.st_mtime_ns): raise ValueError('file changed during read')
 cmd=['/home/admin/projects/chongxi/.venv/bin/python','/opt/chongxi-comment-cleaning/import_cloud_douyin.py']
 archive.seek(0); check=subprocess.run(cmd+['--dry-run'],stdin=archive,capture_output=True,timeout=600,check=True)
 preview=json.loads(check.stdout)
 field='prepared_comments' if name.startswith('search_comments_') else 'prepared_contents'
 if preview.get('ok') is not True or preview.get(field,0)<1: raise ValueError('no valid records in CSV')
 archive.seek(0); result=subprocess.run(cmd,stdin=archive,capture_output=True,timeout=600,check=True)
 print(result.stdout.decode())
"""

def _old_server(script, *args, timeout=120):
    cfg = topics_schedule.load_config()
    if not cfg.snapshot_target_host.strip():
        raise ValueError('旧服务器未配置')
    cmd = ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
           '-o', 'ConnectTimeout=15', '-p', str(cfg.snapshot_ssh_port)]
    if cfg.snapshot_ssh_key.strip():
        cmd += ['-i', cfg.snapshot_ssh_key.strip(), '-o', 'IdentitiesOnly=yes']
    remote = ' '.join(shlex.quote(s) for s in (cfg.snapshot_remote_python, '-c', script, *args))
    cmd += [cfg.snapshot_target_host.strip(), remote]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('旧服务器操作超时，导入可能已部分完成') from exc
    if proc.returncode:
        raise RuntimeError('旧服务器扫描或导入失败，文件保留等待重试')
    try:
        return json.loads(proc.stdout)
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError('旧服务器返回无效结果') from exc


def source_manifest():
    rows = _old_server(REMOTE_MANIFEST)
    if not isinstance(rows, list):
        raise ValueError('旧服务器文件清单格式错误')
    manifest = {}
    for row in rows:
        validate_filename(row['name'])
        manifest[row['name']] = row
    return manifest


def import_file(name):
    validate_filename(name)
    result = _old_server(REMOTE_IMPORT, name, timeout=1300)
    if (result.get('ok') is not True or result.get('dry_run') is not False
            or result.get('files') != 1 or result.get('database') != 'csv_labeling'
            or result.get('server_uuid') != '31d6b18c-3327-11f1-95c6-00163e093882'):
        raise RuntimeError('目标服务器未确认导入结果')
    return result['results']



def reconcile_file(name):
    token = os.environ.get('MINIPROGRAM_ADMIN_TOKEN', '').strip()
    if not token:
        raise RuntimeError('未配置后台管理员令牌')
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(RECONCILE_ENDPOINT, json={'filename': name},
                                headers={'X-Admin-Token': token},
                                allow_redirects=False, timeout=(5, 300))
    response.raise_for_status()
    result = response.json()
    if result.get('ok') is not True or result.get('dry_run') is not False:
        raise RuntimeError('检索词同步接口未确认完成')
    return result


def retry_pending(db):
    failures = 0
    for (name,) in db.execute('SELECT name FROM pending_reconcile ORDER BY name').fetchall():
        try:
            result = reconcile_file(name)
        except (RuntimeError, ValueError, requests.RequestException) as exc:
            LOG.error('检索词同步失败，稍后重试 %s: %s', name, exc)
            failures += 1
            continue
        with db:
            db.execute('DELETE FROM pending_reconcile WHERE name=?', (name,))
        LOG.info('检索词同步完成 %s，待处理评论 %s', name, result.get('pending_comments'))
    return failures


def poll(state_path):
    try:
        manifest = source_manifest()
    except (OSError, ValueError, RuntimeError, requests.RequestException):
        # A temporarily offline source must not strand already imported files.
        if state_path.exists():
            with closing(sqlite3.connect(state_path)) as db:
                db.execute('CREATE TABLE IF NOT EXISTS pending_reconcile (name TEXT PRIMARY KEY)')
                retry_pending(db)
        raise
    failures = 0
    imported = 0
    with closing(sqlite3.connect(state_path)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS imported (name TEXT PRIMARY KEY, size INTEGER, ticks TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS pending_reconcile (name TEXT PRIMARY KEY)')
        for name, row in manifest.items():
            version = (row['size'], row['ticks'])
            saved = db.execute('SELECT size, ticks FROM imported WHERE name=?', (name,)).fetchone()
            if saved == version or not row['ready']:
                continue
            try:
                result = import_file(name)
            except (RuntimeError, ValueError, requests.RequestException) as exc:
                LOG.error('导入失败，稍后重试 %s: %s', name, exc)
                failures += 1
                continue
            with db:
                db.execute('INSERT OR REPLACE INTO imported VALUES (?, ?, ?)', (name, *version))
                if name.startswith('search_comments_'):
                    db.execute('INSERT OR IGNORE INTO pending_reconcile VALUES (?)', (name,))
            imported += 1
            LOG.info('已导入 %s %s', name, result)
        failures += retry_pending(db)
    LOG.info('发现 %d 个 CSV，本轮导入 %d 个，失败 %d 个', len(manifest), imported, failures)
    return failures == 0


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    try:
        success = poll(STATE)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        LOG.error('扫描旧服务器 CSV 未完成，稍后重试: %s', error)
        success = False
    sys.exit(0 if success else 1)
