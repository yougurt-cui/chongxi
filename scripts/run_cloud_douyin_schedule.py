"""Check the Windows export directory and POST changed files to the local backend."""
import logging
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import requests

from services.cloud_douyin_pull_service import source_manifest

ENDPOINT = 'http://127.0.0.1:15386/api/sync/cloud-douyin'
RECONCILE_ENDPOINT = 'http://127.0.0.1:15386/api/sync/experience-terms/reconcile'
# Destination-specific state: versions imported to the new server must not be
# treated as already imported to the old server after changing the destination.
STATE = Path('/var/lib/chongxi-cloud-douyin/imports-8.130.170.148.sqlite3')
LOG = logging.getLogger(__name__)


def import_file(name):
    token = os.environ.get('MINIPROGRAM_ADMIN_TOKEN', '').strip()
    if not token:
        raise RuntimeError('未配置后台管理员令牌')
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(ENDPOINT, json={'filename': name}, headers={'X-Admin-Token': token},
                                allow_redirects=False, timeout=(5, 600))
    response.raise_for_status()
    result = response.json()
    if result.get('ok') is not True or result.get('dry_run') is not False or result.get('files') != 1:
        raise RuntimeError('导入接口未确认单文件入库')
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
        LOG.error('调度未完成，稍后重试: %s', error)
        success = False
    sys.exit(0 if success else 1)
