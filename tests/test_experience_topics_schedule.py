import fcntl
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import run_experience_topics_schedule as sched


def _import_community_service():
    """Import community_experience_service even in minimal offline Python envs without pymysql/yaml."""
    for mod_name, attrs in (
        ('pymysql', {'cursors': types.SimpleNamespace(DictCursor=object)}),
        ('yaml', {'safe_load': lambda *a, **k: {}}),
    ):
        if mod_name not in sys.modules:
            try:
                __import__(mod_name)
            except ModuleNotFoundError:
                stub = types.ModuleType(mod_name)
                for k, v in attrs.items():
                    setattr(stub, k, v)
                sys.modules[mod_name] = stub
    from services import community_experience_service as svc
    return svc


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self._cursor


class FakeCursor:
    def __init__(self, rows=None):
        self._rows = rows or []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.last_sql = sql
        self.last_params = params

    def fetchall(self):
        return self._rows


class FakeExperienceService:
    def __init__(self, svc_module):
        self._svc = svc_module
        self.source = {
            ('knowledge_point', 1): {
                'scope': ['cat', 'all_cat', 'adult'],
                'object': '成年猫',
                'material': {'观点': '换粮要循序渐进观察软便'},
            }
        }
        self.existing_classified = set()
        self.snapshot_items = [
            {
                'topic_key': 't1',
                'position_no': 1,
                'search_term': '猫换粮软便',
                'source_questions': ['猫咪换粮软便怎么办？'],
            }
        ]
        self.prepare_calls = 0
        self.classify_calls = 0
        self.publish_calls = 0
        self.store = types.SimpleNamespace(connect=lambda: FakeConn(FakeCursor()))

    def records(self, cur):
        return dict(self.source)

    def existing_classified_terms(self, cur):
        return set(self.existing_classified)

    def source_digest(self, source):
        return self._svc.source_digest(source)

    def prepare(self, source, cache, workers=4):
        self.prepare_calls += 1
        return {
            ref: [
                {
                    'scenario': '换粮',
                    'behavior': '循序渐进',
                    'result': '观察软便',
                    'evidence': '换粮要循序渐进观察软便',
                    'terms': ['猫换粮软便', '猫换粮拉稀', '换粮过渡期', '换粮便便', '猫咪换粮经验'],
                }
            ]
            for ref in source
        }

    def assemble(self, source, extracted):
        topics = {
            't1': ('["cat","all_cat","adult"]', '成年猫', '换粮', '循序渐进', '观察软便', ['猫换粮软便', '猫换粮拉稀', '换粮过渡期', '换粮便便', '猫咪换粮经验'])
        }
        links = {('knowledge_point', 1, 't1'): ['换粮要循序渐进观察软便']}
        return topics, links

    def prepare_classifications(self, topics, workers=4, existing=None):
        self.classify_calls += 1
        self.last_existing_arg = existing
        return {'t1': {}}

    def publish(self, conn, source, extracted, inferred=None):
        self.publish_calls += 1
        self.existing_classified = {
            ('t1', term)
            for term in ['猫换粮软便', '猫换粮拉稀', '换粮过渡期', '换粮便便', '猫咪换粮经验']
        }
        return {'knowledge_rows': len(source), 'topics': 1, 'source_links': 1, 'terms': 5}

    def export_search_terms_snapshot(self, cur):
        return list(self.snapshot_items)


class ExperienceTopicsServiceUnitTests(unittest.TestCase):
    def setUp(self):
        self.svc = _import_community_service()

    def test_source_digest_is_order_independent_and_change_sensitive(self):
        rec_a = {'scope': ['cat', 'all_cat', 'adult'], 'object': '猫', 'material': {'观点': 'A'}}
        rec_b = {'scope': ['dog', 'all_dog', 'adult'], 'object': '狗', 'material': {'观点': 'B'}}
        s1 = {('knowledge_point', 1): rec_a, ('health_knowledge_point', 2): rec_b}
        s2 = {('health_knowledge_point', 2): rec_b, ('knowledge_point', 1): rec_a}
        self.assertEqual(self.svc.source_digest(s1), self.svc.source_digest(s2))

        s3 = {('knowledge_point', 1): {**rec_a, 'material': {'观点': 'A2'}}, ('health_knowledge_point', 2): rec_b}
        self.assertNotEqual(self.svc.source_digest(s1), self.svc.source_digest(s3))

    def test_prepare_classifications_skips_existing_and_only_classifies_missing_terms(self):
        topics = {
            'topic_old': ('["cat"]', '猫', '场景1', '行为1', '', ['旧词1', '旧词2']),
            'topic_partial': ('["cat"]', '猫', '场景2', '行为2', '', ['旧词3', '新词4']),
        }
        existing = {('topic_old', '旧词1'), ('topic_old', '旧词2'), ('topic_partial', '旧词3')}
        called = []

        def fake_classify(fields, terms):
            called.append((fields[2], list(terms)))
            return {t: ('软便', '异常', '问题类', '观察现象', '症状与表现') for t in terms}

        with patch.object(self.svc, 'classify_terms', side_effect=fake_classify):
            result = self.svc.prepare_classifications(topics, workers=1, existing=existing)

        self.assertEqual(called, [('场景2', ['新词4'])])
        self.assertEqual(result['topic_old'], {})
        self.assertIn('新词4', result['topic_partial'])
        self.assertNotIn('旧词3', result['topic_partial'])

    def test_export_search_terms_snapshot_validates_schema(self):
        cur = FakeCursor([
            {
                'topic_key': 'k1',
                'position_no': 1,
                'search_term': '幼猫软便',
                'source_questions': '["幼猫软便怎么护理？"]',
            },
            {
                'topic_key': 'k1',
                'position_no': 2,
                'search_term': '小猫拉稀',
                'source_questions': ['幼猫软便怎么护理？'],
            },
        ])
        exported = self.svc.export_search_terms_snapshot(cur)
        self.assertEqual(
            exported,
            [
                {'topic_key': 'k1', 'position_no': 1, 'search_term': '幼猫软便', 'source_questions': ['幼猫软便怎么护理？']},
                {'topic_key': 'k1', 'position_no': 2, 'search_term': '小猫拉稀', 'source_questions': ['幼猫软便怎么护理？']},
            ],
        )

        bad_cur = FakeCursor([{'topic_key': 'k1', 'position_no': 1, 'search_term': '幼猫软便', 'source_questions': '[]'}])
        with self.assertRaises(ValueError):
            self.svc.export_search_terms_snapshot(bad_cur)


class ExperienceTopicsScheduleTests(unittest.TestCase):
    def setUp(self):
        self.svc = _import_community_service()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _cfg(self, **overrides):
        cfg = sched.ScheduleConfig(
            cache_dir=self.root / 'cache',
            state_db=self.root / 'state.sqlite3',
            lock_file=self.root / 'schedule.lock',
            workers=2,
            max_consecutive_failures=2,
            sync_snapshot_enabled=True,
            snapshot_target_host='',
            snapshot_target_path=str(self.root / 'search_terms.json'),
        )
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return cfg.validate()

    def test_first_run_publishes_and_syncs_then_second_run_skips_both_with_zero_work(self):
        cfg = self._cfg()
        state = sched.StateStore(cfg.state_db)
        fake_svc = FakeExperienceService(self.svc)
        sync_calls = []

        def fake_sync(c, payload, sha):
            sync_calls.append(sha)
            return sched.sync_snapshot_atomic(c, payload, sha)

        code1, rep1 = sched.run_cycle(cfg, service=fake_svc, state=state, sync_fn=fake_sync)
        self.assertEqual(code1, 0)
        self.assertEqual(rep1['build']['action'], 'published')
        self.assertEqual(rep1['snapshot_sync']['action'], 'synced')
        self.assertEqual((fake_svc.prepare_calls, fake_svc.classify_calls, fake_svc.publish_calls), (1, 1, 1))
        self.assertEqual(len(sync_calls), 1)
        self.assertTrue(Path(cfg.snapshot_target_path).is_file())

        # Second cycle with unchanged source and unchanged snapshot skips both stages completely
        code2, rep2 = sched.run_cycle(cfg, service=fake_svc, state=state, sync_fn=fake_sync)
        self.assertEqual(code2, 0)
        self.assertEqual(rep2['build']['action'], 'skipped')
        self.assertEqual(rep2['snapshot_sync']['action'], 'skipped')
        self.assertEqual((fake_svc.prepare_calls, fake_svc.classify_calls, fake_svc.publish_calls), (1, 1, 1))
        self.assertEqual(len(sync_calls), 1)

    def test_failed_snapshot_sync_retries_without_rebuilding_unchanged_source(self):
        cfg = self._cfg()
        state = sched.StateStore(cfg.state_db)
        fake_svc = FakeExperienceService(self.svc)
        attempts = []

        def flaky_sync(c, payload, sha):
            attempts.append(sha)
            if len(attempts) == 1:
                raise RuntimeError('ssh timeout')
            return {'ok': True, 'mode': 'ssh', 'sha256': sha}

        code1, rep1 = sched.run_cycle(cfg, service=fake_svc, state=state, sync_fn=flaky_sync)
        self.assertEqual(code1, 1)
        self.assertEqual(rep1['build']['action'], 'published')
        self.assertEqual(rep1['snapshot_sync']['status'], 'failed')
        self.assertEqual(state.get_int('consecutive_failures'), 1)

        # Next cycle skips rebuild and retries only snapshot sync
        code2, rep2 = sched.run_cycle(cfg, service=fake_svc, state=state, sync_fn=flaky_sync)
        self.assertEqual(code2, 0)
        self.assertEqual(rep2['build']['action'], 'skipped')
        self.assertEqual(rep2['snapshot_sync']['action'], 'synced')
        self.assertEqual(fake_svc.publish_calls, 1)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(state.get_int('consecutive_failures'), 0)

    def test_dry_run_does_not_publish_or_sync(self):
        cfg = self._cfg()
        state = sched.StateStore(cfg.state_db)
        fake_svc = FakeExperienceService(self.svc)
        sync_called = []

        code, rep = sched.run_cycle(
            cfg,
            service=fake_svc,
            state=state,
            sync_fn=lambda *a: sync_called.append(a),
            dry_run=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(rep['build']['action'], 'dry_run_would_publish')
        self.assertEqual(rep['snapshot_sync']['action'], 'dry_run_would_sync')
        self.assertEqual(fake_svc.publish_calls, 0)
        self.assertEqual(fake_svc.classify_calls, 0)
        self.assertEqual(sync_called, [])

    def test_flock_prevents_overlapping_execution(self):
        cfg = self._cfg()
        state = sched.StateStore(cfg.state_db)
        fake_svc = FakeExperienceService(self.svc)
        with cfg.lock_file.open('a', encoding='utf-8') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, rep = sched.run_cycle(cfg, service=fake_svc, state=state)
            self.assertEqual(code, 0)
            self.assertEqual(rep['status'], 'skipped_locked')
            self.assertEqual(fake_svc.prepare_calls, 0)

    def test_circuit_breaker_trips_and_recovers(self):
        cfg = self._cfg(max_consecutive_failures=2)
        state = sched.StateStore(cfg.state_db)
        fake_svc = FakeExperienceService(self.svc)

        def boom(*a):
            raise RuntimeError('remote unreachable')

        self.assertEqual(sched.run_cycle(cfg, service=fake_svc, state=state, sync_fn=boom)[0], 1)
        self.assertEqual(sched.run_cycle(cfg, service=fake_svc, state=state, sync_fn=boom)[0], 1)
        code3, rep3 = sched.run_cycle(cfg, service=fake_svc, state=state, sync_fn=boom)
        self.assertEqual(code3, 1)
        self.assertEqual(rep3['status'], 'circuit_open')

        code4, rep4 = sched.run_cycle(
            cfg,
            service=fake_svc,
            state=state,
            sync_fn=sched.sync_snapshot_atomic,
            reset_circuit=True,
        )
        self.assertEqual(code4, 0)
        self.assertEqual(rep4['snapshot_sync']['action'], 'synced')
        self.assertEqual(state.get_int('consecutive_failures'), 0)

    def test_ssh_sync_enforces_strict_host_key_and_verifies_hash(self):
        cfg = self._cfg(
            snapshot_target_host='root@8.130.170.148',
            snapshot_target_path='/opt/chongxi-comment-cleaning/search_terms.json',
            snapshot_ssh_key='/root/.ssh/id_test',
            snapshot_ssh_port=2222,
        )
        payload, sha = sched.serialize_snapshot([
            {'topic_key': 't1', 'position_no': 1, 'search_term': '猫软便', 'source_questions': ['猫软便怎么办']}
        ])
        ok_stdout = json.dumps({'ok': True, 'count': 1, 'sha256': sha}).encode('utf-8')
        fake_proc = types.SimpleNamespace(returncode=0, stdout=ok_stdout, stderr=b'')
        with patch.object(sched.subprocess, 'run', return_value=fake_proc) as run_mock:
            res = sched.sync_snapshot_atomic(cfg, payload, sha)
            self.assertEqual(res['mode'], 'ssh')
            self.assertEqual(res['sha256'], sha)
            cmd = run_mock.call_args.args[0]
            self.assertIn('StrictHostKeyChecking=yes', cmd)
            self.assertIn('IdentitiesOnly=yes', cmd)
            self.assertIn('-i', cmd)
            self.assertIn('/root/.ssh/id_test', cmd)
            self.assertIn('2222', cmd)

        bad_stdout = json.dumps({'ok': True, 'count': 1, 'sha256': 'wrong'}).encode('utf-8')
        with patch.object(sched.subprocess, 'run', return_value=types.SimpleNamespace(returncode=0, stdout=bad_stdout, stderr=b'')):
            with self.assertRaises(RuntimeError):
                sched.sync_snapshot_atomic(cfg, payload, sha)

    def test_config_validation_rejects_bad_values(self):
        for payload in (
            {'workers': 0},
            {'workers': 17},
            {'snapshot_target_path': 'relative/path.json'},
            {'snapshot_ssh_port': 70000},
            {'unknown_field': 1},
        ):
            p = self.root / 'bad.json'
            p.write_text(json.dumps(payload), encoding='utf-8')
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    sched.load_config(p)


if __name__ == '__main__':
    unittest.main()
