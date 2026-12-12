#!/usr/bin/env python3
"""Serialize Douyin comment denoising and batch extraction via the cleaning API (req 68)."""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import fcntl
import json
import logging
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
CHONGXI_PROD_ROOT = Path('/home/admin/projects/chongxi')
if CHONGXI_PROD_ROOT.is_dir() and str(CHONGXI_PROD_ROOT) not in sys.path:
    sys.path.append(str(CHONGXI_PROD_ROOT))

DEFAULT_CONFIG_PATH = Path('/etc/chongxi/comment-cleaning-schedule.json')
DEFAULT_API_BASE = 'http://127.0.0.1:18765'
DEFAULT_TOKEN_FILE = Path('/etc/chongxi-comment-denoise-api.token')
DEFAULT_STATE_DIR = Path('/var/lib/chongxi-comment-cleaning-schedule')
DEFAULT_STATE_DB = DEFAULT_STATE_DIR / 'state.sqlite3'
DEFAULT_LOCK_FILE = DEFAULT_STATE_DIR / 'schedule.lock'

LOG = logging.getLogger(__name__)


class ApiBusyError(RuntimeError):
    """Raised when the cleaning API already has an active denoise or extract job (HTTP 409)."""


class ApiError(RuntimeError):
    """Raised on unexpected HTTP/network errors from the cleaning API."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclasses.dataclass
class ScheduleConfig:
    api_base: str = DEFAULT_API_BASE
    token_file: Path = DEFAULT_TOKEN_FILE
    state_db: Path = DEFAULT_STATE_DB
    lock_file: Path = DEFAULT_LOCK_FILE
    poll_interval_seconds: float = 5.0
    denoise_timeout_seconds: float = 900.0
    extract_timeout_seconds: float = 900.0
    denoise_enabled: bool = True
    extract_enabled: bool = True
    extract_limit: int = 50
    extract_skip_existing: bool = True
    extract_dry_run: bool = False
    extract_search_keyword: str = ''
    daily_extract_cap: int = 2000
    max_consecutive_failures: int = 3
    circuit_breaker_min_batch_size: int = 5
    extract_max_error_attempts: int = 2
    extract_error_cooldown_minutes: int = 60
    timezone: str = 'Asia/Shanghai'

    def validate(self) -> 'ScheduleConfig':
        self.api_base = str(self.api_base).strip().rstrip('/')
        if not self.api_base.startswith(('http://', 'https://')):
            raise ValueError('api_base must start with http:// or https://')
        if type(self.extract_limit) is not int or not 1 <= self.extract_limit <= 100:
            raise ValueError('extract_limit must be an integer between 1 and 100')
        if type(self.daily_extract_cap) is not int or self.daily_extract_cap < 0:
            raise ValueError('daily_extract_cap must be a non-negative integer')
        if type(self.max_consecutive_failures) is not int or self.max_consecutive_failures < 1:
            raise ValueError('max_consecutive_failures must be an integer >= 1')
        if type(self.circuit_breaker_min_batch_size) is not int or self.circuit_breaker_min_batch_size < 1:
            raise ValueError('circuit_breaker_min_batch_size must be an integer >= 1')
        if type(self.extract_max_error_attempts) is not int or self.extract_max_error_attempts < 0:
            raise ValueError('extract_max_error_attempts must be a non-negative integer')
        if type(self.extract_error_cooldown_minutes) is not int or self.extract_error_cooldown_minutes < 0:
            raise ValueError('extract_error_cooldown_minutes must be a non-negative integer')
        if not isinstance(self.extract_search_keyword, str) or len(self.extract_search_keyword) > 255:
            raise ValueError('extract_search_keyword must be a string <= 255 chars')
        if not isinstance(self.denoise_enabled, bool) or not isinstance(self.extract_enabled, bool):
            raise ValueError('denoise_enabled and extract_enabled must be booleans')
        if not isinstance(self.extract_skip_existing, bool) or not isinstance(self.extract_dry_run, bool):
            raise ValueError('extract_skip_existing and extract_dry_run must be booleans')
        if self.poll_interval_seconds <= 0 or self.denoise_timeout_seconds <= 0 or self.extract_timeout_seconds <= 0:
            raise ValueError('poll_interval_seconds and timeouts must be positive')
        ZoneInfo(self.timezone)
        return self


def load_config(config_path: Path | None = None) -> ScheduleConfig:
    path = config_path
    if path is None:
        env_path = os.environ.get('CHONGXI_COMMENT_CLEANING_CONFIG', '').strip()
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
            if key in ('token_file', 'state_db', 'lock_file'):
                setattr(cfg, key, Path(value))
            elif key in ('poll_interval_seconds', 'denoise_timeout_seconds', 'extract_timeout_seconds'):
                setattr(cfg, key, float(value))
            else:
                setattr(cfg, key, value)
    return cfg.validate()


def read_token(token_file: Path) -> str:
    env_token = os.environ.get('COMMENT_DENOISE_API_TOKEN', '').strip()
    if env_token:
        return env_token
    if not token_file.is_file():
        raise RuntimeError(f'API token file not found: {token_file}')
    token = token_file.read_text(encoding='utf-8').strip()
    if not token:
        raise RuntimeError(f'API token file is empty: {token_file}')
    return token


class DenoiseApiClient:
    """Loopback HTTP client for /api/comment-denoise and /api/comment-extract."""

    def __init__(self, api_base: str, token: str, request_timeout: float = 30.0):
        self.api_base = api_base.rstrip('/')
        self._token = token
        self.request_timeout = request_timeout
        # Bypass any environment proxy variables for local loopback calls.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f'{self.api_base}{path}'
        headers = {'Authorization': f'Bearer {self._token}'}
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.request_timeout) as resp:
                body = resp.read().decode('utf-8')
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode('utf-8', errors='replace')[:300]
            if exc.code == 409:
                raise ApiBusyError(f'API busy (409) on {method} {path}: {detail}') from exc
            raise ApiError(f'HTTP {exc.code} on {method} {path}: {detail}', status=exc.code) from exc
        except urllib.error.URLError as exc:
            raise ApiError(f'Network error on {method} {path}: {exc.reason}') from exc
        except json.JSONDecodeError as exc:
            raise ApiError(f'Invalid JSON response from {method} {path}: {exc}') from exc

    def get_snapshot(self) -> dict[str, Any]:
        return self._request('GET', '/api/comment-denoise/snapshot')

    def start_denoise(self) -> dict[str, Any]:
        return self._request('POST', '/api/comment-denoise/runs', {})

    def get_denoise_run(self, job_id: str) -> dict[str, Any]:
        return self._request('GET', f'/api/comment-denoise/runs/{job_id}')

    def start_extract(
        self,
        *,
        search_keyword: str,
        limit: int,
        skip_existing: bool,
        dry_run: bool,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'limit': limit,
            'skip_existing': skip_existing,
            'dry_run': dry_run,
        }
        if search_keyword:
            payload['search_keyword'] = search_keyword
        return self._request('POST', '/api/comment-extract/runs', payload)

    def get_extract_run(self, job_id: str) -> dict[str, Any]:
        return self._request('GET', f'/api/comment-extract/runs/{job_id}')


def build_pending_extract_query(
    *,
    search_keyword: str = '',
    skip_existing: bool = True,
    max_error_attempts: int = 2,
    error_cooldown_minutes: int = 60,
) -> tuple[str, list[Any]]:
    clauses = [
        "d.noise_status = 'keep'",
        'd.source_hash = SHA2(c.comment_text, 256)',
        'EXISTS (SELECT 1 FROM douyin_comment_search_term_map m WHERE m.comment_external_id = c.external_id)',
        'NOT EXISTS (SELECT 1 FROM douyin_comment_typed_extraction t WHERE t.comment_external_id = c.external_id AND BINARY t.comment_snapshot = BINARY d.clean_text)',
    ]
    args: list[Any] = []
    if search_keyword:
        clauses.append('c.search_keyword = %s')
        args.append(search_keyword)
    if skip_existing:
        clauses.append(
            'NOT EXISTS (SELECT 1 FROM douyin_comment_typed_extraction t '
            'WHERE t.comment_external_id = c.external_id AND t.source_hash = d.source_hash)'
        )
        having_parts: list[str] = []
        if max_error_attempts > 0:
            having_parts.append('COUNT(*) >= %s')
            args.append(max_error_attempts)
        if error_cooldown_minutes > 0:
            having_parts.append('MAX(e.updated_at) >= NOW() - INTERVAL %s MINUTE')
            args.append(error_cooldown_minutes)
        if having_parts:
            clauses.append(
                'NOT EXISTS ('
                'SELECT 1 FROM douyin_comment_typed_extraction_errors e '
                'WHERE e.comment_external_id = c.external_id '
                'GROUP BY e.comment_external_id '
                'HAVING ' + ' OR '.join(having_parts) + ')'
            )
    sql = (
        'SELECT COUNT(*) FROM douyin_raw_comments c '
        'JOIN douyin_comment_denoise d ON d.comment_external_id = c.external_id '
        'WHERE ' + ' AND '.join(clauses)
    )
    return sql, args


class MySQLBacklogProbe:
    """Read-only probe against local csv_labeling to avoid redundant denoise/extract runs."""

    def _connect(self):
        import pymysql  # Lazy import so offline unit tests without pymysql still run.
        from app_config import get_mysql_config

        cfg = get_mysql_config(database='csv_labeling')
        cfg.update(connect_timeout=5, read_timeout=60, write_timeout=60)
        return pymysql.connect(**cfg)

    def pending_denoise_count(self) -> int | None:
        sql = """
            SELECT COUNT(*)
            FROM douyin_raw_comments c
            WHERE EXISTS (
                SELECT 1
                FROM douyin_search_term_snapshot s
                WHERE s.search_term = c.search_keyword
            )
              AND (
                NOT EXISTS (
                    SELECT 1
                    FROM douyin_comment_search_term_map m
                    WHERE m.comment_external_id = c.external_id
                )
                OR NOT EXISTS (
                    SELECT 1
                    FROM douyin_comment_denoise d
                    WHERE d.comment_external_id = c.external_id
                      AND d.source_hash = SHA2(c.comment_text, 256)
                )
            )
        """
        try:
            with self._connect() as db, db.cursor() as cur:
                cur.execute(sql)
                row = cur.fetchone()
                return int(row[0]) if row else 0
        except Exception as exc:
            # Missing result tables on a first run should trigger denoise rather than crash.
            if getattr(exc, 'args', None) and exc.args[0] == 1146:
                return None
            raise

    def pending_extract_count(
        self,
        *,
        search_keyword: str = '',
        skip_existing: bool = True,
        max_error_attempts: int = 2,
        error_cooldown_minutes: int = 60,
    ) -> int | None:
        sql, args = build_pending_extract_query(
            search_keyword=search_keyword,
            skip_existing=skip_existing,
            max_error_attempts=max_error_attempts,
            error_cooldown_minutes=error_cooldown_minutes,
        )
        try:
            with self._connect() as db, db.cursor() as cur:
                cur.execute(sql, args)
                row = cur.fetchone()
                return int(row[0]) if row else 0
        except Exception as exc:
            if getattr(exc, 'args', None) and exc.args[0] == 1146:
                # Result or error table may not exist yet before the first run.
                if max_error_attempts > 0 or error_cooldown_minutes > 0:
                    return self.pending_extract_count(
                        search_keyword=search_keyword,
                        skip_existing=skip_existing,
                        max_error_attempts=0,
                        error_cooldown_minutes=0,
                    )
                if skip_existing:
                    return self.pending_extract_count(
                        search_keyword=search_keyword,
                        skip_existing=False,
                        max_error_attempts=0,
                        error_cooldown_minutes=0,
                    )
                return None
            raise

    def extract_error_backlog(
        self,
        *,
        max_error_attempts: int = 2,
        error_cooldown_minutes: int = 60,
    ) -> dict[str, int]:
        sql = """
            SELECT
                COALESCE(SUM(CASE WHEN %s > 0 AND fail_cnt >= %s THEN 1 ELSE 0 END), 0) AS quarantined,
                COALESCE(SUM(
                    CASE WHEN (%s = 0 OR fail_cnt < %s)
                          AND %s > 0
                          AND last_at >= NOW() - INTERVAL %s MINUTE
                         THEN 1 ELSE 0 END
                ), 0) AS cooling_down
            FROM (
                SELECT e.comment_external_id, COUNT(*) AS fail_cnt, MAX(e.updated_at) AS last_at
                FROM douyin_comment_typed_extraction_errors e
                WHERE NOT EXISTS (
                    SELECT 1 FROM douyin_comment_typed_extraction t
                    WHERE t.comment_external_id = e.comment_external_id
                )
                GROUP BY e.comment_external_id
            ) x
        """
        args = (
            max_error_attempts,
            max_error_attempts,
            max_error_attempts,
            max_error_attempts,
            error_cooldown_minutes,
            error_cooldown_minutes,
        )
        try:
            with self._connect() as db, db.cursor() as cur:
                cur.execute(sql, args)
                row = cur.fetchone()
                return {
                    'quarantined_extract_errors': int(row[0]) if row else 0,
                    'cooling_down_extract_errors': int(row[1]) if row else 0,
                }
        except Exception as exc:
            if getattr(exc, 'args', None) and exc.args[0] == 1146:
                return {'quarantined_extract_errors': 0, 'cooling_down_extract_errors': 0}
            raise


class StateStore:
    """SQLite state store for snapshot baseline, daily quota tracking, and failure circuit breaker."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)')
            db.execute(
                'CREATE TABLE IF NOT EXISTS daily_usage ('
                'day TEXT PRIMARY KEY, attempted INTEGER NOT NULL, '
                'completed INTEGER NOT NULL, failed INTEGER NOT NULL, runs INTEGER NOT NULL)'
            )
            db.execute(
                'CREATE TABLE IF NOT EXISTS run_history ('
                'id INTEGER PRIMARY KEY AUTOINCREMENT, created_at INTEGER NOT NULL, '
                'stage TEXT NOT NULL, job_id TEXT, status TEXT NOT NULL, summary_json TEXT NOT NULL)'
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

    def get_daily_usage(self, day: str) -> dict[str, int]:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                'SELECT attempted, completed, failed, runs FROM daily_usage WHERE day = ?',
                (day,),
            ).fetchone()
            if row is None:
                return {'attempted': 0, 'completed': 0, 'failed': 0, 'runs': 0}
            return {'attempted': row[0], 'completed': row[1], 'failed': row[2], 'runs': row[3]}

    def add_daily_usage(self, day: str, *, attempted: int, completed: int, failed: int) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                'INSERT INTO daily_usage(day, attempted, completed, failed, runs) VALUES (?, ?, ?, ?, 1) '
                'ON CONFLICT(day) DO UPDATE SET '
                'attempted = attempted + excluded.attempted, '
                'completed = completed + excluded.completed, '
                'failed = failed + excluded.failed, '
                'runs = runs + 1',
                (day, attempted, completed, failed),
            )

    def record_run(self, *, stage: str, job_id: str | None, status: str, summary: dict[str, Any]) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                'INSERT INTO run_history(created_at, stage, job_id, status, summary_json) VALUES (?, ?, ?, ?, ?)',
                (int(time.time()), stage, job_id, status, json.dumps(summary, ensure_ascii=False)),
            )

    def snapshot_status(self, day: str) -> dict[str, Any]:
        with closing(sqlite3.connect(self.path)) as db:
            kv = dict(db.execute('SELECT key, value FROM kv').fetchall())
            recent = [
                {
                    'created_at': row[0],
                    'stage': row[1],
                    'job_id': row[2],
                    'status': row[3],
                    'summary': json.loads(row[4]),
                }
                for row in db.execute(
                    'SELECT created_at, stage, job_id, status, summary_json '
                    'FROM run_history ORDER BY id DESC LIMIT 10'
                ).fetchall()
            ]
        return {
            'state': kv,
            'today': day,
            'today_usage': self.get_daily_usage(day),
            'recent_runs': recent,
        }


def poll_until_done(
    fetch_fn,
    *,
    terminal_statuses: set[str],
    poll_interval: float,
    timeout_seconds: float,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
) -> dict[str, Any]:
    deadline = monotonic_fn() + timeout_seconds
    last: dict[str, Any] = {}
    while True:
        last = fetch_fn()
        status = last.get('status')
        if status in terminal_statuses:
            return last
        if monotonic_fn() >= deadline:
            raise TimeoutError(f'Job did not finish within {timeout_seconds}s; last status={status!r}')
        sleep_fn(poll_interval)


def today_str(tz_name: str, now_fn=None) -> str:
    now = now_fn() if now_fn else dt.datetime.now(ZoneInfo(tz_name))
    return now.strftime('%Y-%m-%d')


def _increment_failure(state: StateStore, reason: str) -> int:
    count = state.get_int('consecutive_failures', 0) + 1
    state.set('consecutive_failures', str(count))
    state.set('last_error', reason[:500])
    return count


def run_cycle(
    cfg: ScheduleConfig,
    *,
    api: DenoiseApiClient,
    state: StateStore,
    probe: MySQLBacklogProbe | None = None,
    force_denoise: bool = False,
    skip_denoise: bool = False,
    skip_extract: bool = False,
    dry_run_only: bool = False,
    reset_circuit: bool = False,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
    now_fn=None,
) -> tuple[int, dict[str, Any]]:
    """Run one serialized denoise -> extract cycle under an exclusive file lock."""
    cfg.lock_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with cfg.lock_file.open('a', encoding='utf-8') as lock_fh:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            report = {'status': 'skipped_locked'}
            LOG.info('调度跳过：上一轮任务仍在运行')
            return 0, report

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

        day = today_str(cfg.timezone, now_fn=now_fn)
        summary: dict[str, Any] = {'status': 'ok', 'day': day, 'denoise': None, 'extract': None}

        # Stage 1: On-demand denoise
        if cfg.denoise_enabled and not skip_denoise:
            try:
                snap = api.get_snapshot()
            except ApiError as exc:
                _increment_failure(state, f'snapshot_failed: {exc}')
                state.record_run(stage='denoise', job_id=None, status='failed', summary={'error': str(exc)})
                summary['status'] = 'failed'
                summary['denoise'] = {'status': 'failed', 'error': str(exc)}
                return 1, summary

            if not snap.get('available'):
                msg = 'search_terms.json snapshot unavailable'
                _increment_failure(state, msg)
                state.record_run(stage='denoise', job_id=None, status='failed', summary={'error': msg})
                summary['status'] = 'failed'
                summary['denoise'] = {'status': 'failed', 'error': msg}
                return 1, summary

            snap_sha = str(snap.get('sha256') or '')
            last_sha = state.get('last_denoise_snapshot_sha256')
            pending_denoise = probe.pending_denoise_count() if probe is not None else None
            snapshot_changed = bool(snap_sha) and snap_sha != last_sha
            need_denoise = force_denoise or snapshot_changed or pending_denoise is None or pending_denoise > 0

            if not need_denoise:
                summary['denoise'] = {
                    'action': 'skipped',
                    'reason': 'up_to_date',
                    'pending': pending_denoise,
                    'snapshot_sha256': snap_sha,
                }
                LOG.info('去噪跳过：快照未变且无待去噪评论')
            elif dry_run_only:
                summary['denoise'] = {
                    'action': 'dry_run_would_run',
                    'force': force_denoise,
                    'snapshot_changed': snapshot_changed,
                    'pending': pending_denoise,
                    'snapshot_sha256': snap_sha,
                }
                LOG.info('去噪预检（dry-run）：需触发去噪，pending=%s snapshot_changed=%s', pending_denoise, snapshot_changed)
            else:
                try:
                    created = api.start_denoise()
                    job_id = str(created['job_id'])
                    LOG.info('已提交去噪任务 job_id=%s（pending=%s, snapshot_changed=%s）', job_id, pending_denoise, snapshot_changed)
                    result = poll_until_done(
                        lambda: api.get_denoise_run(job_id),
                        terminal_statuses={'succeeded', 'failed'},
                        poll_interval=cfg.poll_interval_seconds,
                        timeout_seconds=cfg.denoise_timeout_seconds,
                        sleep_fn=sleep_fn,
                        monotonic_fn=monotonic_fn,
                    )
                except ApiBusyError as exc:
                    summary['status'] = 'skipped_busy'
                    summary['denoise'] = {'action': 'skipped_busy', 'detail': str(exc)}
                    LOG.info('去噪跳过：清洗 API 当前已有任务在运行（409）')
                    return 0, summary
                except (ApiError, TimeoutError, KeyError) as exc:
                    _increment_failure(state, f'denoise_error: {exc}')
                    state.record_run(stage='denoise', job_id=None, status='failed', summary={'error': str(exc)})
                    summary['status'] = 'failed'
                    summary['denoise'] = {'status': 'failed', 'error': str(exc)}
                    return 1, summary

                denoise_status = result.get('status', 'failed')
                denoise_info = {
                    'action': 'ran',
                    'job_id': job_id,
                    'status': denoise_status,
                    'progress': result.get('progress'),
                }
                summary['denoise'] = denoise_info
                state.record_run(stage='denoise', job_id=job_id, status=denoise_status, summary=denoise_info)
                if denoise_status != 'succeeded':
                    _increment_failure(state, f'denoise_job_failed: {job_id}')
                    summary['status'] = 'failed'
                    LOG.error('去噪任务失败 job_id=%s status=%s', job_id, denoise_status)
                    return 1, summary

                if snap_sha:
                    state.set('last_denoise_snapshot_sha256', snap_sha)
                state.set('last_denoise_job_id', job_id)
                state.set('last_denoise_at', str(int(time.time())))
                LOG.info('去噪任务完成 job_id=%s progress=%s', job_id, result.get('progress'))
        else:
            summary['denoise'] = {'action': 'disabled'}

        # Stage 2: Controlled batch extraction
        if not cfg.extract_enabled or skip_extract:
            summary['extract'] = {'action': 'disabled'}
            state.set('consecutive_failures', '0')
            return 0, summary

        usage = state.get_daily_usage(day)
        if cfg.daily_extract_cap > 0:
            remaining = max(0, cfg.daily_extract_cap - usage['attempted'])
            if remaining == 0:
                summary['extract'] = {
                    'action': 'skipped',
                    'reason': 'daily_cap_reached',
                    'daily_cap': cfg.daily_extract_cap,
                    'today_attempted': usage['attempted'],
                }
                LOG.info('标注跳过：今日已达上限 %d/%d', usage['attempted'], cfg.daily_extract_cap)
                return 0, summary
            effective_limit = min(cfg.extract_limit, remaining)
        else:
            effective_limit = cfg.extract_limit

        pending_extract = (
            probe.pending_extract_count(
                search_keyword=cfg.extract_search_keyword,
                skip_existing=cfg.extract_skip_existing,
                max_error_attempts=cfg.extract_max_error_attempts,
                error_cooldown_minutes=cfg.extract_error_cooldown_minutes,
            )
            if probe is not None
            else None
        )
        if pending_extract == 0:
            summary['extract'] = {
                'action': 'skipped',
                'reason': 'no_pending_comments',
                'pending': 0,
                'search_keyword': cfg.extract_search_keyword,
            }
            state.set('consecutive_failures', '0')
            LOG.info('标注跳过：无待标注评论（search_keyword=%r）', cfg.extract_search_keyword)
            return 0, summary

        effective_dry_run = cfg.extract_dry_run or dry_run_only
        try:
            created = api.start_extract(
                search_keyword=cfg.extract_search_keyword,
                limit=effective_limit,
                skip_existing=cfg.extract_skip_existing,
                dry_run=effective_dry_run,
            )
            job_id = str(created['job_id'])
            LOG.info(
                '已提交标注任务 job_id=%s（limit=%d, pending=%s, dry_run=%s, keyword=%r）',
                job_id,
                effective_limit,
                pending_extract,
                effective_dry_run,
                cfg.extract_search_keyword,
            )
            result = poll_until_done(
                lambda: api.get_extract_run(job_id),
                terminal_statuses={'succeeded', 'completed_with_errors', 'failed'},
                poll_interval=cfg.poll_interval_seconds,
                timeout_seconds=cfg.extract_timeout_seconds,
                sleep_fn=sleep_fn,
                monotonic_fn=monotonic_fn,
            )
        except ApiBusyError as exc:
            summary['status'] = 'skipped_busy'
            summary['extract'] = {'action': 'skipped_busy', 'detail': str(exc)}
            LOG.info('标注跳过：清洗 API 当前已有任务在运行（409）')
            return 0, summary
        except (ApiError, TimeoutError, KeyError) as exc:
            _increment_failure(state, f'extract_error: {exc}')
            state.record_run(stage='extract', job_id=None, status='failed', summary={'error': str(exc)})
            summary['status'] = 'failed'
            summary['extract'] = {'status': 'failed', 'error': str(exc)}
            return 1, summary

        extract_status = str(result.get('status', 'failed'))
        res_block = result.get('result') or result.get('progress') or {}
        completed = int(res_block.get('completed', 0) or 0)
        failed_count = int(res_block.get('failed', 0) or 0)
        total = int(res_block.get('total', 0) or 0)
        attempted = max(completed + failed_count, total if extract_status != 'failed' else completed + failed_count)

        if not effective_dry_run and attempted > 0:
            state.add_daily_usage(day, attempted=attempted, completed=completed, failed=failed_count)

        extract_info = {
            'action': 'ran',
            'job_id': job_id,
            'status': extract_status,
            'dry_run': effective_dry_run,
            'limit': effective_limit,
            'completed': completed,
            'failed': failed_count,
            'total': total,
            'types': res_block.get('types'),
            'today_attempted': state.get_daily_usage(day)['attempted'],
            'daily_cap': cfg.daily_extract_cap,
        }
        summary['extract'] = extract_info
        state.record_run(stage='extract', job_id=job_id, status=extract_status, summary=extract_info)

        if extract_status == 'succeeded':
            state.set('consecutive_failures', '0')
            LOG.info('标注任务完成 job_id=%s completed=%d total=%d', job_id, completed, total)
            return 0, summary
        if extract_status == 'completed_with_errors' and completed > 0:
            state.set('consecutive_failures', '0')
            LOG.warning(
                '标注任务部分失败 job_id=%s completed=%d failed=%d total=%d',
                job_id,
                completed,
                failed_count,
                total,
            )
            return 0, summary
        if (
            extract_status == 'completed_with_errors'
            and completed == 0
            and 0 < total < cfg.circuit_breaker_min_batch_size
        ):
            LOG.warning(
                '小批量长尾样本全败，不计入全局熔断 job_id=%s failed=%d total=%d (min_batch=%d)',
                job_id,
                failed_count,
                total,
                cfg.circuit_breaker_min_batch_size,
            )
            return 0, summary

        _increment_failure(
            state,
            f'extract_failed: job={job_id} status={extract_status} completed={completed} failed={failed_count}',
        )
        summary['status'] = 'failed'
        LOG.error(
            '标注任务未产出有效结果 job_id=%s status=%s completed=%d failed=%d',
            job_id,
            extract_status,
            completed,
            failed_count,
        )
        return 1, summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=None, help='Path to JSON schedule config')
    parser.add_argument('--status', action='store_true', help='Print local scheduler state and exit')
    parser.add_argument('--dry-run', action='store_true', help='Preview without running denoise or LLM writes')
    parser.add_argument('--force-denoise', action='store_true', help='Force denoise run even if unchanged')
    parser.add_argument('--skip-denoise', action='store_true', help='Skip denoise stage for this run')
    parser.add_argument('--skip-extract', action='store_true', help='Skip extraction stage for this run')
    parser.add_argument('--no-db-probe', action='store_true', help='Skip local MySQL pending-count checks')
    parser.add_argument('--reset-circuit', action='store_true', help='Reset consecutive failure counter before running')
    parser.add_argument('--limit', type=int, default=None, help='Override extract batch size (1-100)')
    parser.add_argument('--search-keyword', type=str, default=None, help='Override extract search_keyword filter')
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
        if args.limit is not None:
            cfg.extract_limit = args.limit
        if args.search_keyword is not None:
            cfg.extract_search_keyword = args.search_keyword
        cfg.validate()
    except Exception as exc:
        LOG.error('配置无效: %s', exc)
        return 2

    state = StateStore(cfg.state_db)
    day = today_str(cfg.timezone)
    probe = None if args.no_db_probe else MySQLBacklogProbe()

    if args.status:
        payload = state.snapshot_status(day)
        payload['config'] = {
            'api_base': cfg.api_base,
            'denoise_enabled': cfg.denoise_enabled,
            'extract_enabled': cfg.extract_enabled,
            'extract_limit': cfg.extract_limit,
            'extract_search_keyword': cfg.extract_search_keyword,
            'daily_extract_cap': cfg.daily_extract_cap,
            'max_consecutive_failures': cfg.max_consecutive_failures,
            'circuit_breaker_min_batch_size': cfg.circuit_breaker_min_batch_size,
            'extract_max_error_attempts': cfg.extract_max_error_attempts,
            'extract_error_cooldown_minutes': cfg.extract_error_cooldown_minutes,
        }
        if probe is not None:
            try:
                backlog = {
                    'pending_denoise': probe.pending_denoise_count(),
                    'pending_extract': probe.pending_extract_count(
                        search_keyword=cfg.extract_search_keyword,
                        skip_existing=cfg.extract_skip_existing,
                        max_error_attempts=cfg.extract_max_error_attempts,
                        error_cooldown_minutes=cfg.extract_error_cooldown_minutes,
                    ),
                }
                backlog.update(
                    probe.extract_error_backlog(
                        max_error_attempts=cfg.extract_max_error_attempts,
                        error_cooldown_minutes=cfg.extract_error_cooldown_minutes,
                    )
                )
                payload['backlog'] = backlog
            except Exception as exc:
                payload['backlog_error'] = str(exc)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    try:
        token = read_token(cfg.token_file)
    except Exception as exc:
        LOG.error('读取鉴权令牌失败: %s', exc)
        return 1

    api = DenoiseApiClient(cfg.api_base, token)
    code, report = run_cycle(
        cfg,
        api=api,
        state=state,
        probe=probe,
        force_denoise=args.force_denoise,
        skip_denoise=args.skip_denoise,
        skip_extract=args.skip_extract,
        dry_run_only=args.dry_run,
        reset_circuit=args.reset_circuit,
    )
    print(json.dumps(report, ensure_ascii=False), flush=True)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
