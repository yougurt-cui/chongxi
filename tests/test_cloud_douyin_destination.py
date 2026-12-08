import base64
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from services import cloud_douyin_pull_service as service
from scripts import cloud_douyin_remote_import as remote


def test_remote_import_requires_exact_destination_and_preserves_dry_run(tmp_path):
    (tmp_path / 'search_comments_a.csv').write_text('hello', encoding='utf-8')
    result = {'ok': True, 'dry_run': True, 'server_uuid': service.DESTINATION_UUID,
              'database': 'csv_labeling', 'files': 1}
    with patch.object(service.subprocess, 'run', return_value=SimpleNamespace(
            returncode=0, stdout=json.dumps(result).encode(), stderr=b'')) as run:
        assert service._import_on_destination(tmp_path, dry_run=True) == result
        cmd = run.call_args.args[0]
        assert 'root@8.130.170.148' in cmd and '--dry-run' in cmd
    result['server_uuid'] = 'wrong'
    with patch.object(service.subprocess, 'run', return_value=SimpleNamespace(
            returncode=0, stdout=json.dumps(result).encode(), stderr=b'')):
        with pytest.raises(RuntimeError, match='数据库信息不匹配'):
            service._import_on_destination(tmp_path, dry_run=True)


def test_remote_failure_never_falls_back_to_local_database(tmp_path):
    (tmp_path / 'search_comments_a.csv').write_text('hello')
    with patch.object(service.subprocess, 'run', return_value=SimpleNamespace(
            returncode=1, stdout=b'', stderr=b'failed')):
        with pytest.raises(RuntimeError, match='目标服务器导入失败'):
            service._import_on_destination(tmp_path, dry_run=False)


def test_remote_unpack_rejects_paths_and_duplicate_names(tmp_path):
    for names in [['../search_comments_a.csv'], ['search_comments_a.csv', 'search_comments_a.csv']]:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as z:
            for name in names:
                z.writestr(name, b'content')
        stream.seek(0)
        with pytest.raises(ValueError, match='文件名'):
            remote.unpack_archive(stream, tmp_path)


def test_pull_sends_prepared_data_to_destination(tmp_path, monkeypatch):
    source = io.BytesIO()
    with zipfile.ZipFile(source, 'w') as z:
        z.writestr('search_comments_a.csv', 'aweme_id,标题,内容,评论\n123,标题,内容,评论\n'.encode('utf-8-sig'))
    monkeypatch.setattr(service, 'LOCK', str(tmp_path / 'lock'))
    monkeypatch.setenv('CHONGXI_DOUYIN_WINDOWS_DIR', 'C:/test')
    monkeypatch.setattr(service, '_read_windows', lambda script, output: output.write_bytes(base64.b64encode(source.getvalue())))
    result = {'ok': True, 'dry_run': False, 'server_uuid': service.DESTINATION_UUID,
              'database': 'csv_labeling', 'files': 1, 'prepared_comments': 1,
              'prepared_contents': 0, 'results': {}}
    with patch.object(service, '_import_on_destination', return_value=result) as send:
        output = service.pull_and_import(filename='search_comments_a.csv')
        assert output['destination_server'] == '8.130.170.148'
        assert send.call_args.kwargs['dry_run'] is False
