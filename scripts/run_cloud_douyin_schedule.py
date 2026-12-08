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


def poll(state_path):
    manifest = source_manifest()
    failures = 0
    imported = 0
    with closing(sqlite3.connect(state_path)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS imported (name TEXT PRIMARY KEY, size INTEGER, ticks TEXT)')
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
            imported += 1
            LOG.info('已导入 %s %s', name, result)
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
