import datetime as dt
import fcntl
import json
import threading
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from scripts import run_comment_cleaning_schedule as sched


class FakeProbe:
    def __init__(self, pending_denoise=0, pending_extract=0):
        self.pending_denoise = pending_denoise
        self.pending_extract = pending_extract

    def pending_denoise_count(self):
        return self.pending_denoise

    def pending_extract_count(
        self,
        *,
        search_keyword='',
        skip_existing=True,
        max_error_attempts=2,
        error_cooldown_minutes=60,
    ):
        return self.pending_extract


class FakeCleaningServer:
    """In-process loopback HTTP server mimicking 127.0.0.1:18765 denoise_api.py."""

    def __init__(self, token='test-secret-token'):
        self.token = token
        self.snapshot = {
            'available': True,
            'modified_at_unix': 1796725700,
            'sha256': 'aaa111',
            'refresh': 'manual',
        }
        self.denoise_busy = False
        self.extract_busy = False
        self.denoise_final_status = 'succeeded'
        self.extract_final_status = 'succeeded'
        self.extract_result = {'completed': 5, 'failed': 0, 'total': 5, 'types': {'用户经验': 3, '用户问题': 2}}
        self.calls = []
        self._jobs = {}
        self._polls = {}
        self._counter = 0

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send(self, code, obj):
                raw = json.dumps(obj, ensure_ascii=False).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _auth(self):
                return self.headers.get('Authorization') == f'Bearer {outer.token}'

            def do_GET(self):
                if not self._auth():
                    return self._send(401, {'error': 'unauthorized'})
                outer.calls.append(('GET', self.path, None))
                if self.path == '/api/comment-denoise/snapshot':
                    return self._send(200, outer.snapshot)
                if self.path.startswith('/api/comment-denoise/runs/'):
                    jid = self.path.rsplit('/', 1)[-1]
                    outer._polls[jid] = outer._polls.get(jid, 0) + 1
                    if outer._polls[jid] == 1:
                        return self._send(200, {'job_id': jid, 'status': 'running'})
                    return self._send(200, {
                        'job_id': jid,
                        'status': outer.denoise_final_status,
                        'progress': {'phase': 'completed', 'comments': 10},
                    })
                if self.path.startswith('/api/comment-extract/runs/'):
                    jid = self.path.rsplit('/', 1)[-1]
                    outer._polls[jid] = outer._polls.get(jid, 0) + 1
                    if outer._polls[jid] == 1:
                        return self._send(200, {'job_id': jid, 'status': 'running'})
                    return self._send(200, {
                        'job_id': jid,
                        'kind': 'extract',
                        'status': outer.extract_final_status,
                        'result': outer.extract_result,
                    })
                return self._send(404, {'error': 'not found'})

            def do_POST(self):
                if not self._auth():
                    return self._send(401, {'error': 'unauthorized'})
                length = int(self.headers.get('Content-Length', '0'))
                body = json.loads(self.rfile.read(length)) if length else {}
                outer.calls.append(('POST', self.path, body))
                if self.path == '/api/comment-denoise/runs':
                    if body != {}:
                        return self._send(400, {'error': 'body must be an empty JSON object'})
                    if outer.denoise_busy:
                        return self._send(409, {'error': 'a job is already running'})
                    outer._counter += 1
                    jid = f'{outer._counter:032x}'
                    outer._jobs[jid] = 'denoise'
                    return self._send(202, {'job_id': jid, 'status': 'queued'})
                if self.path == '/api/comment-extract/runs':
                    if outer.extract_busy:
                        return self._send(409, {'error': 'a job is already running'})
                    outer._counter += 1
                    jid = f'{outer._counter:032x}'
                    outer._jobs[jid] = 'extract'
                    return self._send(202, {'job_id': jid, 'status': 'queued', 'params': body})
                return self._send(404, {'error': 'not found'})

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.base_url = f'http://127.0.0.1:{self.httpd.server_address[1]}'
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class CommentCleaningScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.token_file = self.root / 'api.token'
        self.token_file.write_text('test-secret-token\n', encoding='utf-8')
        self.server = FakeCleaningServer(token='test-secret-token')
        self.addCleanup(self.server.close)

    def _cfg(self, **overrides):
        cfg = sched.ScheduleConfig(
            api_base=self.server.base_url,
            token_file=self.token_file,
            state_db=self.root / 'state.sqlite3',
            lock_file=self.root / 'schedule.lock',
            poll_interval_seconds=0.01,
            denoise_timeout_seconds=5.0,
            extract_timeout_seconds=5.0,
            extract_limit=50,
            daily_extract_cap=200,
            max_consecutive_failures=3,
        )
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return cfg.validate()

    def _fixed_now(self):
        return dt.datetime(2026, 12, 8, 22, 30, 0, tzinfo=ZoneInfo('Asia/Shanghai'))

    def test_first_run_denoises_and_extracts_then_second_run_skips_denoise(self):
        cfg = self._cfg(extract_limit=20)
        state = sched.StateStore(cfg.state_db)
        api = sched.DenoiseApiClient(cfg.api_base, sched.read_token(cfg.token_file))
        probe = FakeProbe(pending_denoise=12, pending_extract=50)

        code1, report1 = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        self.assertEqual(code1, 0)
        self.assertEqual(report1['denoise']['action'], 'ran')
        self.assertEqual(report1['denoise']['status'], 'succeeded')
        self.assertEqual(report1['extract']['action'], 'ran')
        self.assertEqual(report1['extract']['limit'], 20)
        self.assertEqual(state.get('last_denoise_snapshot_sha256'), 'aaa111')
        self.assertEqual(state.get_daily_usage('2026-12-08')['attempted'], 5)

        # Second cycle with no new pending denoise and same snapshot skips denoise
        probe.pending_denoise = 0
        self.server.calls.clear()
        code2, report2 = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        self.assertEqual(code2, 0)
        self.assertEqual(report2['denoise']['action'], 'skipped')
        self.assertEqual(report2['extract']['action'], 'ran')
        post_paths = [p for m, p, _ in self.server.calls if m == 'POST']
        self.assertEqual(post_paths, ['/api/comment-extract/runs'])
        self.assertEqual(state.get_daily_usage('2026-12-08')['attempted'], 10)

        # Updating snapshot hash triggers denoise again even if pending_denoise == 0
        self.server.snapshot['sha256'] = 'bbb222'
        self.server.calls.clear()
        code3, report3 = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        self.assertEqual(code3, 0)
        self.assertEqual(report3['denoise']['action'], 'ran')
        self.assertEqual(state.get('last_denoise_snapshot_sha256'), 'bbb222')

    def test_daily_cap_clamps_limit_and_stops_when_exhausted(self):
        cfg = self._cfg(extract_limit=50, daily_extract_cap=12)
        state = sched.StateStore(cfg.state_db)
        state.set('last_denoise_snapshot_sha256', 'aaa111')
        state.add_daily_usage('2026-12-08', attempted=10, completed=10, failed=0)
        api = sched.DenoiseApiClient(cfg.api_base, sched.read_token(cfg.token_file))
        probe = FakeProbe(pending_denoise=0, pending_extract=100)
        self.server.extract_result = {'completed': 2, 'failed': 0, 'total': 2}

        code1, report1 = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        self.assertEqual(code1, 0)
        self.assertEqual(report1['extract']['limit'], 2)
        extract_posts = [body for m, p, body in self.server.calls if m == 'POST' and p == '/api/comment-extract/runs']
        self.assertEqual(extract_posts[0]['limit'], 2)

        # Now daily quota 12/12 is reached -> skipped without POST
        self.server.calls.clear()
        code2, report2 = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        self.assertEqual(code2, 0)
        self.assertEqual(report2['extract']['action'], 'skipped')
        self.assertEqual(report2['extract']['reason'], 'daily_cap_reached')
        self.assertEqual([m for m, _, _ in self.server.calls if m == 'POST'], [])

    def test_409_busy_is_skipped_without_incrementing_failures(self):
        cfg = self._cfg()
        state = sched.StateStore(cfg.state_db)
        api = sched.DenoiseApiClient(cfg.api_base, sched.read_token(cfg.token_file))
        probe = FakeProbe(pending_denoise=3, pending_extract=10)
        self.server.denoise_busy = True

        code, report = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        self.assertEqual(code, 0)
        self.assertEqual(report['status'], 'skipped_busy')
        self.assertEqual(state.get_int('consecutive_failures', 0), 0)

    def test_all_failed_extract_batches_trip_circuit_breaker(self):
        cfg = self._cfg(max_consecutive_failures=2)
        state = sched.StateStore(cfg.state_db)
        state.set('last_denoise_snapshot_sha256', 'aaa111')
        api = sched.DenoiseApiClient(cfg.api_base, sched.read_token(cfg.token_file))
        probe = FakeProbe(pending_denoise=0, pending_extract=10)
        self.server.extract_final_status = 'completed_with_errors'
        self.server.extract_result = {'completed': 0, 'failed': 5, 'total': 5}

        code1, _ = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        code2, _ = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        self.assertEqual((code1, code2), (1, 1))
        self.assertEqual(state.get_int('consecutive_failures'), 2)

        # Third call stops at circuit breaker without hitting API
        self.server.calls.clear()
        code3, report3 = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        self.assertEqual(code3, 1)
        self.assertEqual(report3['status'], 'circuit_open')
        self.assertEqual(self.server.calls, [])

        # Resetting circuit allows recovery
        self.server.extract_final_status = 'succeeded'
        self.server.extract_result = {'completed': 5, 'failed': 0, 'total': 5}
        code4, report4 = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, reset_circuit=True, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        self.assertEqual(code4, 0)
        self.assertEqual(report4['extract']['status'], 'succeeded')
        self.assertEqual(state.get_int('consecutive_failures'), 0)

    def test_partial_errors_with_progress_does_not_trip_circuit(self):
        cfg = self._cfg(max_consecutive_failures=2)
        state = sched.StateStore(cfg.state_db)
        state.set('last_denoise_snapshot_sha256', 'aaa111')
        api = sched.DenoiseApiClient(cfg.api_base, sched.read_token(cfg.token_file))
        probe = FakeProbe(pending_denoise=0, pending_extract=10)
        self.server.extract_final_status = 'completed_with_errors'
        self.server.extract_result = {'completed': 4, 'failed': 1, 'total': 5}

        code, report = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        self.assertEqual(code, 0)
        self.assertEqual(report['extract']['status'], 'completed_with_errors')
        self.assertEqual(state.get_int('consecutive_failures'), 0)

    def test_tiny_tail_batch_all_failed_does_not_trip_circuit_breaker(self):
        cfg = self._cfg(max_consecutive_failures=2, circuit_breaker_min_batch_size=5)
        state = sched.StateStore(cfg.state_db)
        state.set('last_denoise_snapshot_sha256', 'aaa111')
        api = sched.DenoiseApiClient(cfg.api_base, sched.read_token(cfg.token_file))
        probe = FakeProbe(pending_denoise=0, pending_extract=3)
        self.server.extract_final_status = 'completed_with_errors'
        self.server.extract_result = {'completed': 0, 'failed': 3, 'total': 3}

        for _ in range(3):
            code, report = sched.run_cycle(
                cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
            )
            self.assertEqual(code, 0)
            self.assertEqual(report['extract']['status'], 'completed_with_errors')
            self.assertEqual(state.get_int('consecutive_failures'), 0)

    def test_dry_run_skips_denoise_post_and_does_not_consume_daily_quota(self):
        cfg = self._cfg(extract_limit=10)
        state = sched.StateStore(cfg.state_db)
        api = sched.DenoiseApiClient(cfg.api_base, sched.read_token(cfg.token_file))
        probe = FakeProbe(pending_denoise=4, pending_extract=10)
        self.server.extract_result = {'completed': 0, 'failed': 0, 'total': 10, 'dry_run': True}

        code, report = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, dry_run_only=True, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        self.assertEqual(code, 0)
        self.assertEqual(report['denoise']['action'], 'dry_run_would_run')
        self.assertTrue(report['extract']['dry_run'])
        self.assertEqual(state.get_daily_usage('2026-12-08')['attempted'], 0)
        post_calls = [(p, b) for m, p, b in self.server.calls if m == 'POST']
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(post_calls[0][0], '/api/comment-extract/runs')
        self.assertTrue(post_calls[0][1]['dry_run'])

    def test_flock_skips_overlapping_execution(self):
        cfg = self._cfg()
        state = sched.StateStore(cfg.state_db)
        api = sched.DenoiseApiClient(cfg.api_base, sched.read_token(cfg.token_file))
        probe = FakeProbe(pending_denoise=1, pending_extract=1)

        with cfg.lock_file.open('a', encoding='utf-8') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, report = sched.run_cycle(
                cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
            )
            self.assertEqual(code, 0)
            self.assertEqual(report['status'], 'skipped_locked')
            self.assertEqual(self.server.calls, [])

    def test_config_validation_rejects_invalid_limit_and_unknown_keys(self):
        bad_cfg = self.root / 'bad.json'
        bad_cfg.write_text(json.dumps({'extract_limit': 101}), encoding='utf-8')
        with self.assertRaises(ValueError):
            sched.load_config(bad_cfg)

        unknown_cfg = self.root / 'unknown.json'
        unknown_cfg.write_text(json.dumps({'mystery_key': 1}), encoding='utf-8')
        with self.assertRaises(ValueError):
            sched.load_config(unknown_cfg)

        neg_err_cfg = self.root / 'neg_err.json'
        neg_err_cfg.write_text(json.dumps({'extract_max_error_attempts': -1}), encoding='utf-8')
        with self.assertRaises(ValueError):
            sched.load_config(neg_err_cfg)

        neg_cool_cfg = self.root / 'neg_cool.json'
        neg_cool_cfg.write_text(json.dumps({'extract_error_cooldown_minutes': -5}), encoding='utf-8')
        with self.assertRaises(ValueError):
            sched.load_config(neg_cool_cfg)

    def test_pending_extract_query_includes_error_quarantine_and_cooldown(self):
        sql, args = sched.build_pending_extract_query(
            search_keyword='猫粮推荐',
            skip_existing=True,
            max_error_attempts=2,
            error_cooldown_minutes=60,
        )
        self.assertIn('douyin_comment_typed_extraction_errors', sql)
        self.assertIn('COUNT(*) >= %s', sql)
        self.assertIn('INTERVAL %s MINUTE', sql)
        self.assertEqual(args, ['猫粮推荐', 2, 60])

        sql_no_skip, args_no_skip = sched.build_pending_extract_query(
            skip_existing=False,
            max_error_attempts=2,
            error_cooldown_minutes=60,
        )
        self.assertNotIn('douyin_comment_typed_extraction_errors', sql_no_skip)
        self.assertIn('BINARY t.comment_snapshot = BINARY d.clean_text', sql_no_skip)
        self.assertEqual(args_no_skip, [])

        sql_no_err, args_no_err = sched.build_pending_extract_query(
            skip_existing=True,
            max_error_attempts=0,
            error_cooldown_minutes=0,
        )
        self.assertNotIn('douyin_comment_typed_extraction_errors', sql_no_err)
        self.assertEqual(args_no_err, [])

    def test_no_pending_extract_skips_extract_post(self):
        cfg = self._cfg()
        state = sched.StateStore(cfg.state_db)
        state.set('last_denoise_snapshot_sha256', 'aaa111')
        api = sched.DenoiseApiClient(cfg.api_base, sched.read_token(cfg.token_file))
        probe = FakeProbe(pending_denoise=0, pending_extract=0)

        code, report = sched.run_cycle(
            cfg, api=api, state=state, probe=probe, sleep_fn=lambda _: None, now_fn=self._fixed_now
        )
        self.assertEqual(code, 0)
        self.assertEqual(report['extract']['action'], 'skipped')
        self.assertEqual(report['extract']['reason'], 'no_pending_comments')
        self.assertEqual([m for m, _, _ in self.server.calls if m == 'POST'], [])


if __name__ == '__main__':
    unittest.main()
