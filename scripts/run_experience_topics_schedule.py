#!/usr/bin/env python3
"""Incremental scheduler for experience topics/search terms (req 60/61) and cleaning snapshot sync."""
from __future__ import annotations

import argparse
import dataclasses
import fcntl
import hashlib
import json
import logging
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_CONFIG_PATH = Path('/etc/chongxi/experience-topics-schedule.json')
DEFAULT_STATE_DIR = Path('/var/lib/chongxi-experience-topics')
DEFAULT_STATE_DB = DEFAULT_STATE_DIR / 'state.sqlite3'
DEFAULT_LOCK_FILE = DEFAULT_STATE_DIR / 'schedule.lock'
DEFAULT_CACHE_DIR = ROOT / 'var' / 'experience-topic-cache'
DEFAULT_SNAPSHOT_HOST = 'root@8.130.170.148'
DEFAULT_SNAPSHOT_PATH = '/opt/chongxi-comment-cleaning/search_terms.json'
DEFAULT_REMOTE_PYTHON = '/home/admin/projects/chongxi/.venv/bin/python'

LOG = logging.getLogger(__name__)


@dataclasses.dataclass
class ScheduleConfig:
    cache_dir: Path = DEFAULT_CACHE_DIR
    state_db: Path = DEFAULT_STATE_DB
    lock_file: Path = DEFAULT_LOCK_FILE
    workers: int = 4
    max_consecutive_failures: int = 3
    sync_snapshot_enabled: bool = True
    snapshot_target_host: str = DEFAULT_SNAPSHOT_HOST
    snapshot_target_path: str = DEFAULT_SNAPSHOT_PATH
    snapshot_ssh_key: str = ''
    snapshot_ssh_port: int = 22
    snapshot_remote_python: str = DEFAULT_REMOTE_PYTHON
    snapshot_sync_timeout_seconds: int = 60

    def validate(self) -> 'ScheduleConfig':
        if type(self.workers) is not int or not 1 <= self.workers <= 16:
            raise ValueError('workers must be an integer between 1 and 16')
        if type(self.max_consecutive_failures) is not int or self.max_consecutive_failures < 1:
            raise ValueError('max_consecutive_failures must be an integer >= 1')
        if not isinstance(self.sync_snapshot_enabled, bool):
            raise ValueError('sync_snapshot_enabled must be a boolean')
        if not isinstance(self.snapshot_target_host, str):
            raise ValueError('snapshot_target_host must be a string')
        if not isinstance(self.snapshot_target_path, str) or not self.snapshot_target_path.startswith('/'):
            raise ValueError('snapshot_target_path must be an absolute path')
        if not isinstance(self.snapshot_ssh_key, str):
            raise ValueError('snapshot_ssh_key must be a string')
        if type(self.snapshot_ssh_port) is not int or not 1 <= self.snapshot_ssh_port <= 65535:
            raise ValueError('snapshot_ssh_port must be an integer between 1 and 65535')
        if type(self.snapshot_sync_timeout_seconds) is not int or self.snapshot_sync_timeout_seconds < 5:
            raise ValueError('snapshot_sync_timeout_seconds must be an integer >= 5')
        return self


def load_config(config_path: Path | None = None) -> ScheduleConfig:
    path = config_path
    if path is None:
        env_path = os.environ.get('CHONGXI_EXPERIENCE_TOPICS_CONFIG', '').strip()
        path = Path(env_path) if env_path else DEFAULT_CONFIG_PATH
    cfg = ScheduleConfig()
    if path.is_file():
        raw = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(raw, dict):
            raise ValueError(f'Config file {path} must contain a JSON object')
        valid_fields = {f.name for f in dataclasses.fields(ScheduleConfig)}
        unknown = set(raw) - valid_fields
        if unknown:
            raise ValueError(f'Unsupported config keys: {sorted(unknown)}')
        for key, value in raw.items():
            if key in ('cache_dir', 'state_db', 'lock_file'):
                setattr(cfg, key, Path(value))
            else:
                setattr(cfg, key, value)
    return cfg.validate()


class StateStore:
    """SQLite state store tracking last published source fingerprint and synced snapshot hash."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)')
            db.execute(
                'CREATE TABLE IF NOT EXISTS run_history ('
                'id INTEGER PRIMARY KEY AUTOINCREMENT, created_at INTEGER NOT NULL, '
                'stage TEXT NOT NULL, status TEXT NOT NULL, summary_json TEXT NOT NULL)'
            )
            db.commit()

    def get(self, key: str, default: str | None = None) -> str | None:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT value FROM kv WHERE key = ?', (key,)).fetchone()
            return row[0] if row is not None else default

    def set(self, key: str, value: str) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT OR REPLACE INTO kv(key, value) VALUES (?, ?)', (key, value))

    def get_int(self, key: str, default: int = 0) -> int:
        raw = self.get(key)
        return int(raw) if raw is not None else default

    def record_run(self, *, stage: str, status: str, summary: dict[str, Any]) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                'INSERT INTO run_history(created_at, stage, status, summary_json) VALUES (?, ?, ?, ?)',
                (int(time.time()), stage, status, json.dumps(summary, ensure_ascii=False)),
            )

    def snapshot_status(self) -> dict[str, Any]:
        with closing(sqlite3.connect(self.path)) as db:
            kv = dict(db.execute('SELECT key, value FROM kv').fetchall())
            recent = [
                {
                    'created_at': row[0],
                    'stage': row[1],
                    'status': row[2],
                    'summary': json.loads(row[3]),
                }
                for row in db.execute(
                    'SELECT created_at, stage, status, summary_json FROM run_history ORDER BY id DESC LIMIT 10'
                ).fetchall()
            ]
        return {'state': kv, 'recent_runs': recent}


def serialize_snapshot(items: list[dict[str, Any]]) -> tuple[bytes, str]:
    payload = (json.dumps(items, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    return payload, hashlib.sha256(payload).hexdigest()


_REMOTE_INSTALL_SCRIPT = (
    'import hashlib, json, os, sys; from pathlib import Path; '
    'target = Path(sys.argv[1]); raw = sys.stdin.buffer.read(); '
    'data = json.loads(raw.decode("utf-8")); '
    'assert isinstance(data, list) and len(data) > 0, "empty snapshot"; '
    'assert all(isinstance(x, dict) and x.get("topic_key") and x.get("search_term") '
    'and isinstance(x.get("source_questions"), list) and x["source_questions"] for x in data), "invalid item"; '
    'target.parent.mkdir(mode=0o700, parents=True, exist_ok=True); '
    'tmp = target.with_name(target.name + ".tmp"); tmp.write_bytes(raw); os.chmod(tmp, 0o600); os.replace(tmp, target); '
    'print(json.dumps({"ok": True, "count": len(data), "sha256": hashlib.sha256(raw).hexdigest()}))'
)


def sync_snapshot_atomic(cfg: ScheduleConfig, payload: bytes, expected_sha256: str) -> dict[str, Any]:
    """Atomically write validated search_terms.json locally or to the remote cleaning server over SSH."""
    if not cfg.snapshot_target_host.strip():
        target = Path(cfg.snapshot_target_path)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            tmp.write(payload)
            tmp_path = Path(tmp.name)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        return {'ok': True, 'mode': 'local', 'path': str(target), 'sha256': expected_sha256}

    cmd = [
        'ssh',
        '-o', 'BatchMode=yes',
        '-o', 'StrictHostKeyChecking=yes',
        '-o', 'ConnectTimeout=15',
        '-p', str(cfg.snapshot_ssh_port),
    ]
    if cfg.snapshot_ssh_key.strip():
        cmd.extend(['-i', cfg.snapshot_ssh_key.strip(), '-o', 'IdentitiesOnly=yes'])
    remote_cmd = (
        f'{shlex.quote(cfg.snapshot_remote_python)} -c '
        f'{shlex.quote(_REMOTE_INSTALL_SCRIPT)} '
        f'{shlex.quote(cfg.snapshot_target_path)}'
    )
    cmd.extend([cfg.snapshot_target_host.strip(), remote_cmd])

    proc = subprocess.run(
        cmd,
        input=payload,
        capture_output=True,
        timeout=cfg.snapshot_sync_timeout_seconds,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode('utf-8', errors='replace').strip()[:400]
        raise RuntimeError(f'远程快照同步失败（exit={proc.returncode}）: {err}')
    stdout = proc.stdout.decode('utf-8', errors='replace').strip()
    try:
        result = json.loads(stdout.splitlines()[-1]) if stdout else {}
    except json.JSONDecodeError as exc:
        raise RuntimeError(f'远程快照同步回执非合法 JSON: {stdout[:200]}') from exc
    if result.get('ok') is not True or result.get('sha256') != expected_sha256:
        raise RuntimeError(f'远程快照哈希校验不一致: {result}')
    return {
        'ok': True,
        'mode': 'ssh',
        'host': cfg.snapshot_target_host,
        'path': cfg.snapshot_target_path,
        'count': result.get('count'),
        'sha256': expected_sha256,
    }


def _increment_failure(state: StateStore, reason: str) -> int:
    count = state.get_int('consecutive_failures', 0) + 1
    state.set('consecutive_failures', str(count))
    state.set('last_error', reason[:500])
    return count


def run_cycle(
    cfg: ScheduleConfig,
    *,
    service,
    state: StateStore,
    sync_fn=sync_snapshot_atomic,
    force: bool = False,
    skip_sync: bool = False,
    dry_run: bool = False,
    reset_circuit: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Execute one incremental build + snapshot sync cycle under an exclusive file lock."""
    cfg.lock_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with cfg.lock_file.open('a', encoding='utf-8') as lock_fh:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.info('检索词调度跳过：上一轮任务仍在运行')
            return 0, {'status': 'skipped_locked'}

        if reset_circuit:
            state.set('consecutive_failures', '0')
            state.set('last_error', '')

        failures = state.get_int('consecutive_failures', 0)
        if failures >= cfg.max_consecutive_failures:
            report = {
                'status': 'circuit_open',
                'consecutive_failures': failures,
                'max_consecutive_failures': cfg.max_consecutive_failures,
                'last_error': state.get('last_error', ''),
            }
            LOG.error(
                '熔断已触发（连续失败 %d/%d），暂停自动调度；排查后请用 --reset-circuit 恢复',
                failures,
                cfg.max_consecutive_failures,
            )
            return 1, report

        summary: dict[str, Any] = {'status': 'ok', 'build': None, 'snapshot_sync': None}

        try:
            with service.store.connect() as conn, conn.cursor() as cur:
                source = service.records(cur)
                existing_classified = service.existing_classified_terms(cur)
                src_sha = service.source_digest(source)
        except Exception as exc:
            _increment_failure(state, f'read_source_failed: {exc}')
            state.record_run(stage='build', status='failed', summary={'error': str(exc)})
            return 1, {'status': 'failed', 'error': str(exc)}

        last_src_sha = state.get('last_published_source_sha256')
        need_build = force or (src_sha != last_src_sha) or not existing_classified

        if not need_build:
            summary['build'] = {
                'action': 'skipped',
                'reason': 'source_unchanged',
                'knowledge_rows': len(source),
                'source_sha256': src_sha,
            }
            LOG.info('检索词构建跳过：五张知识表无变化（rows=%d）', len(source))
        else:
            try:
                extracted = service.prepare(source, cfg.cache_dir, cfg.workers)
                topics, links = service.assemble(source, extracted)
                missing_terms = sum(
                    1
                    for key, (*_, terms) in topics.items()
                    for term in terms
                    if (key, term) not in existing_classified
                )
                if dry_run:
                    summary['build'] = {
                        'action': 'dry_run_would_publish',
                        'knowledge_rows': len(source),
                        'topics': len(topics),
                        'source_links': len(links),
                        'terms': len(topics) * 5,
                        'new_terms_to_classify': missing_terms,
                        'source_sha256': src_sha,
                    }
                    LOG.info(
                        '检索词预检（dry-run）：rows=%d topics=%d terms=%d new_to_classify=%d',
                        len(source),
                        len(topics),
                        len(topics) * 5,
                        missing_terms,
                    )
                else:
                    inferred = service.prepare_classifications(
                        topics,
                        cfg.workers,
                        existing=existing_classified,
                    )
                    with service.store.connect() as conn:
                        pub_report = service.publish(conn, source, extracted, inferred)
                    state.set('last_published_source_sha256', src_sha)
                    state.set('last_published_at', str(int(time.time())))
                    build_info = {
                        'action': 'published',
                        **pub_report,
                        'new_terms_classified': missing_terms,
                        'source_sha256': src_sha,
                    }
                    summary['build'] = build_info
                    state.record_run(stage='build', status='succeeded', summary=build_info)
                    LOG.info(
                        '检索词增量发布完成：rows=%d topics=%d terms=%d new_classified=%d',
                        pub_report['knowledge_rows'],
                        pub_report['topics'],
                        pub_report['terms'],
                        missing_terms,
                    )
            except Exception as exc:
                _increment_failure(state, f'build_failed: {exc}')
                state.record_run(stage='build', status='failed', summary={'error': str(exc)})
                summary['status'] = 'failed'
                summary['build'] = {'status': 'failed', 'error': str(exc)}
                LOG.error('检索词增量构建失败: %s', exc)
                return 1, summary

        # Retry CSV classifications independently even when the knowledge source is unchanged.
        classify = getattr(service, 'classify_external_terms', None)
        if classify is not None and not dry_run:
            try:
                summary['csv_classification'] = classify()
            except Exception as exc:
                LOG.warning('CSV 检索词分类暂未完成，将在下轮重试: %s', type(exc).__name__)
                summary['csv_classification'] = {'status': 'retry'}

        # Stage 2: Sync search_terms.json snapshot to the data-cleaning server when changed
        if not cfg.sync_snapshot_enabled or skip_sync:
            summary['snapshot_sync'] = {'action': 'disabled'}
            state.set('consecutive_failures', '0')
            return 0, summary

        try:
            with service.store.connect() as conn, conn.cursor() as cur:
                snapshot_items = service.export_search_terms_snapshot(cur)
        except Exception as exc:
            _increment_failure(state, f'snapshot_export_failed: {exc}')
            state.record_run(stage='snapshot_sync', status='failed', summary={'error': str(exc)})
            summary['status'] = 'failed'
            summary['snapshot_sync'] = {'status': 'failed', 'error': str(exc)}
            LOG.error('导出检索词快照失败: %s', exc)
            return 1, summary

        if not snapshot_items:
            summary['snapshot_sync'] = {'action': 'skipped', 'reason': 'empty_snapshot'}
            state.set('consecutive_failures', '0')
            return 0, summary

        payload, snap_sha = serialize_snapshot(snapshot_items)
        last_snap_sha = state.get('last_synced_snapshot_sha256')
        if not force and snap_sha == last_snap_sha:
            summary['snapshot_sync'] = {
                'action': 'skipped',
                'reason': 'snapshot_unchanged',
                'count': len(snapshot_items),
                'sha256': snap_sha,
            }
            state.set('consecutive_failures', '0')
            LOG.info('快照同步跳过：search_terms.json 无变化（count=%d）', len(snapshot_items))
            return 0, summary

        if dry_run:
            summary['snapshot_sync'] = {
                'action': 'dry_run_would_sync',
                'count': len(snapshot_items),
                'sha256': snap_sha,
                'target_host': cfg.snapshot_target_host,
                'target_path': cfg.snapshot_target_path,
            }
            LOG.info('快照同步预检（dry-run）：待同步 %d 条词到 %s:%s', len(snapshot_items), cfg.snapshot_target_host, cfg.snapshot_target_path)
            return 0, summary

        try:
            sync_res = sync_fn(cfg, payload, snap_sha)
        except Exception as exc:
            _increment_failure(state, f'snapshot_sync_failed: {exc}')
            state.record_run(stage='snapshot_sync', status='failed', summary={'error': str(exc)})
            summary['status'] = 'failed'
            summary['snapshot_sync'] = {'status': 'failed', 'error': str(exc)}
            LOG.error('检索词快照同步失败: %s', exc)
            return 1, summary

        state.set('last_synced_snapshot_sha256', snap_sha)
        state.set('last_synced_at', str(int(time.time())))
        state.set('consecutive_failures', '0')
        sync_info = {'action': 'synced', 'count': len(snapshot_items), **sync_res}
        summary['snapshot_sync'] = sync_info
        state.record_run(stage='snapshot_sync', status='succeeded', summary=sync_info)
        LOG.info('检索词快照同步完成：count=%d sha256=%s', len(snapshot_items), snap_sha[:12])
        return 0, summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=None, help='Path to JSON schedule config')
    parser.add_argument('--status', action='store_true', help='Print local schedule state and exit')
    parser.add_argument('--dry-run', action='store_true', help='Preview changes without publishing DB or syncing')
    parser.add_argument('--force', action='store_true', help='Force rebuild and snapshot sync even if unchanged')
    parser.add_argument('--skip-sync', action='store_true', help='Skip syncing search_terms.json to cleaning server')
    parser.add_argument('--reset-circuit', action='store_true', help='Reset consecutive failure counter before running')
    parser.add_argument('--workers', type=int, default=None, help='Override concurrent LLM worker count (1-16)')
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
        if args.workers is not None:
            cfg.workers = args.workers
        cfg.validate()
    except Exception as exc:
        LOG.error('配置无效: %s', exc)
        return 2

    state = StateStore(cfg.state_db)
    if args.status:
        payload = state.snapshot_status()
        payload['config'] = {
            'cache_dir': str(cfg.cache_dir),
            'workers': cfg.workers,
            'max_consecutive_failures': cfg.max_consecutive_failures,
            'sync_snapshot_enabled': cfg.sync_snapshot_enabled,
            'snapshot_target_host': cfg.snapshot_target_host,
            'snapshot_target_path': cfg.snapshot_target_path,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    from services import community_experience_service as service

    code, report = run_cycle(
        cfg,
        service=service,
        state=state,
        force=args.force,
        skip_sync=args.skip_sync,
        dry_run=args.dry_run,
        reset_circuit=args.reset_circuit,
    )
    print(json.dumps(report, ensure_ascii=False), flush=True)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
