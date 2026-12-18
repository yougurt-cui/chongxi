import base64
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from api.db_sync_api import db_sync_api
from scripts import run_cloud_douyin_schedule as scheduler
from services import cloud_douyin_pull_service as source

COMMENT = 'search_comments_demo.csv'
POST = 'search_contents_demo.csv'


def version(name, ticks='1', ready=True):
    return {'name': name, 'size': 40, 'ticks': ticks, 'ready': ready}


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / 'state.db'

    def test_new_changed_and_busy_files_and_persistent_checkpoint(self):
        manifest = {POST: version(POST), COMMENT: version(COMMENT, ready=False)}
        with patch.object(scheduler, 'source_manifest', return_value=manifest), patch.object(scheduler, 'reconcile_file', return_value={'ok': True}), patch.object(scheduler, 'import_file') as send:
            self.assertTrue(scheduler.poll(self.state))
            self.assertTrue(scheduler.poll(self.state))
            send.assert_called_once_with(POST)
            manifest[COMMENT]['ready'] = True
            manifest[POST]['ticks'] = '2'
            self.assertTrue(scheduler.poll(self.state))
            self.assertEqual([c.args[0] for c in send.call_args_list], [POST, POST, COMMENT])

    def test_failed_file_retries_and_does_not_block_other_files(self):
        manifest = {POST: version(POST), COMMENT: version(COMMENT)}
        with patch.object(scheduler, 'source_manifest', return_value=manifest), patch.object(scheduler, 'reconcile_file', return_value={'ok': True}), patch.object(
            scheduler, 'import_file', side_effect=[RuntimeError('busy'), {}, {}]
        ) as send:
            self.assertFalse(scheduler.poll(self.state))
            self.assertTrue(scheduler.poll(self.state))
            self.assertEqual([c.args[0] for c in send.call_args_list], [POST, COMMENT, POST])

    def test_reconcile_failure_is_retried_without_reimport(self):
        manifest = {COMMENT: version(COMMENT)}
        with patch.object(scheduler, 'source_manifest', return_value=manifest), patch.object(
            scheduler, 'import_file', return_value={}
        ) as imported, patch.object(scheduler, 'reconcile_file', side_effect=[RuntimeError('busy'), {'ok': True}]) as sync:
            self.assertFalse(scheduler.poll(self.state))
            self.assertTrue(scheduler.poll(self.state))
            imported.assert_called_once_with(COMMENT)
            self.assertEqual(sync.call_count, 2)

    def test_reconcile_retries_even_when_source_is_offline(self):
        manifest = {COMMENT: version(COMMENT)}
        with patch.object(scheduler, 'source_manifest', return_value=manifest), patch.object(
            scheduler, 'import_file', return_value={}
        ), patch.object(scheduler, 'reconcile_file', side_effect=RuntimeError('busy')):
            self.assertFalse(scheduler.poll(self.state))
        with patch.object(scheduler, 'source_manifest', side_effect=RuntimeError('offline')), patch.object(
            scheduler, 'reconcile_file', return_value={'ok': True}
        ) as sync:
            with self.assertRaises(RuntimeError):
                scheduler.poll(self.state)
            sync.assert_called_once_with(COMMENT)

    def test_offline_source_leaves_checkpoint_untouched(self):
        with patch.object(scheduler, 'source_manifest', side_effect=RuntimeError('offline')):
            with self.assertRaises(RuntimeError):
                scheduler.poll(self.state)
            self.assertFalse(self.state.exists())

    def test_dry_run_response_does_not_count_as_ingested(self):
        with patch.object(scheduler, '_old_server', return_value={
            'ok': True, 'files': 1, 'dry_run': True, 'database': 'csv_labeling',
            'server_uuid': '31d6b18c-3327-11f1-95c6-00163e093882',
        }):
            with self.assertRaises(RuntimeError):
                scheduler.import_file(POST)

    def test_old_server_manifest_and_name_validation(self):
        with patch.object(scheduler, '_old_server', return_value=[version(COMMENT)]):
            self.assertEqual(scheduler.source_manifest()[COMMENT]['size'], 40)
        with self.assertRaises(ValueError):
            scheduler.import_file('../secret.csv')


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = 'offline-test'
        self.app.register_blueprint(db_sync_api)
        self.client = self.app.test_client()
        self.url = '/api/sync/cloud-douyin'
        self.headers = {'X-Admin-Token': 'offline-test'}
        token_patch = patch.dict(os.environ, MINIPROGRAM_ADMIN_TOKEN='offline-test')
        token_patch.start()
        self.addCleanup(token_patch.stop)
        cfg_patch = patch.object(source, '_source_config', return_value={'windows_dir': 'C:\\Exports'})
        cfg_patch.start()
        self.addCleanup(cfg_patch.stop)

    def test_unauthorized_and_member_cannot_import(self):
        self.assertEqual(self.client.post(self.url, json={}).status_code, 401)
        with self.client.session_transaction() as session:
            session['workbench_user'] = {'role': 'member'}
        self.assertEqual(self.client.post(self.url, json={}).status_code, 403)

    def test_invalid_requests_do_not_start_import(self):
        for payload in ([], {'filename': '../other.csv'}, {'filename': None}, {'dry_run': 'false'}, {'path': '/'}):
            with self.subTest(payload=payload), patch.object(source, 'pull_and_import') as pull:
                self.assertEqual(self.client.post(self.url, json=payload, headers=self.headers).status_code, 400)
                pull.assert_not_called()

    def test_legacy_full_pull_and_optional_dry_run(self):
        with patch.object(source, 'pull_and_import', return_value={'ok': True}) as pull:
            for payload, dry in (({}, False), ({'dry_run': True}, True)):
                self.assertEqual(self.client.post(self.url, headers=self.headers, json=payload).status_code, 200)
                pull.assert_called_with(dry_run=dry, filename=None)

    def test_selected_csv_is_parsed_before_ingest(self):
        def transfer(script, output):
            self.assertIn("Get-Item -LiteralPath", script)
            self.assertIn(POST, script)
            self.assertNotIn('Get-ChildItem', script)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w') as archive:
                archive.writestr(POST, 'aweme_id,title\n12345,test\n')
            output.write_bytes(base64.b64encode(buf.getvalue()))
        with patch.object(source, '_read_windows', side_effect=transfer), patch.object(source, '_import_on_destination') as collect:
            collect.return_value = {'ok': True, 'dry_run': False, 'files': 1, 'prepared_comments': 0, 'prepared_contents': 1, 'results': {'douyin_contents': {'inserted_rows': 1}}}
            response = self.client.post(self.url, headers=self.headers, json={'filename': POST})
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json['prepared_contents'], 1)
            self.assertEqual(response.json['results']['douyin_contents']['inserted_rows'], 1)

    def test_manifest_parses_empty_single_and_multiple_files(self):
        for rows in ([], [version(POST)], [version(POST), version(COMMENT)]):
            def transfer(script, output):
                self.assertIn("ConvertTo-Json -InputObject $rows", script)
                output.write_text(json.dumps(rows))
            with patch.object(source, '_read_windows', side_effect=transfer):
                self.assertEqual(source.source_manifest(), {row['name']: row for row in rows})
