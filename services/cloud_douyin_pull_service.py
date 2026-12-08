"""Pull the configured Windows crawler export and ingest its Douyin CSVs."""
from __future__ import annotations

import base64
import csv
import fcntl
import io
import json
import os
import re
import shlex
import subprocess
import tempfile
import zipfile
from pathlib import Path

from adapters.comment_data_adapter import load_content_records
from vendor.csv_mysql_labeling.scripts.generate_douyin_raw_comments_sql import load_records

MAX_TOTAL = 200 * 1024 * 1024
NAME = re.compile(r'^search_(?:comments|contents)_[A-Za-z0-9_.-]+\.csv$')
LOCK = '/tmp/chongxi-cloud-douyin-pull.lock'
DESTINATION = '8.130.170.148'
DESTINATION_UUID = '31d6b18c-3327-11f1-95c6-00163e093882'
REMOTE_IMPORTER = '/opt/chongxi-comment-cleaning/import_cloud_douyin.py'


def _source_config() -> dict:
    path = Path(os.getenv('CHONGXI_DOUYIN_SOURCE_CONFIG', '/etc/chongxi/cloud-douyin.json'))
    return json.loads(path.read_text(encoding='utf-8'))


def validate_filename(filename: str) -> None:
    if not isinstance(filename, str) or len(filename) > 255 or not NAME.fullmatch(filename):
        raise ValueError('文件名必须是云电脑导出的评论或帖子 CSV')


def _source_script(filename: str | None = None) -> str:
    source = (os.getenv('CHONGXI_DOUYIN_WINDOWS_DIR') or _source_config()['windows_dir']).replace("'", "''")
    script = "$ErrorActionPreference='Stop'\n"
    if filename is not None:
        validate_filename(filename)
        return script + f"$files=@(Get-Item -LiteralPath (Join-Path '{source}' '{filename}'))\n"
    return script + (f"$files=@(Get-ChildItem -LiteralPath '{source}' -File | "
                     + "Where-Object { $_.Name -cmatch '" + NAME.pattern + "' })\n")


def _archive_script(filename: str | None) -> str:
    return _source_script(filename) + r'''Add-Type -AssemblyName System.IO.Compression
if (($files | Measure-Object -Property Length -Sum).Sum -gt MAX_TOTAL) { throw 'Source files exceed size limit' }
$m=New-Object System.IO.MemoryStream
$z=New-Object System.IO.Compression.ZipArchive($m,[System.IO.Compression.ZipArchiveMode]::Create,$true)
foreach($file in $files) {
  $e=$z.CreateEntry($file.Name); $o=$e.Open(); $i=[System.IO.File]::OpenRead($file.FullName)
  try { $i.CopyTo($o) } finally { $i.Dispose(); $o.Dispose() }
}
$z.Dispose(); [Console]::Out.Write([Convert]::ToBase64String($m.ToArray())); $m.Dispose()
'''.replace('MAX_TOTAL', str(MAX_TOTAL))


def _read_windows(script: str, output: Path) -> None:
    identity = os.getenv('CHONGXI_DOUYIN_SSH_KEY', '/root/.ssh/id_ed25519_cloud_csv')
    config = _source_config()
    options = ['-i', identity, '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes',
               '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=10']
    cmd = ['ssh', *options]
    if config.get('jump_host'):
        proxy = ['ssh', *options, '-W', '%h:%p', config['jump_host']]
        cmd.extend(['-o', 'ProxyCommand=' + shlex.join(proxy)])
    cmd.extend(['-p', str(config.get('port', 22)), config['windows_host'],
                'powershell', '-NoProfile', '-EncodedCommand', base64.b64encode(script.encode('utf-16le')).decode('ascii')])
    with output.open('wb') as f:
        try:
            proc = subprocess.run(cmd, stdout=f, stderr=subprocess.PIPE, timeout=180, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError('连接云电脑超时') from exc
    if proc.returncode:
        raise RuntimeError('无法读取云电脑数据，请检查跳板连接和 Windows SSH 服务')
    if output.stat().st_size > MAX_TOTAL * 2:
        raise ValueError('传输文件超过大小限制')


def source_manifest() -> dict:
    # Compute readiness using the source machine's clock.
    script = _source_script() + r'''
$now = [DateTime]::UtcNow
$rows = @(foreach ($f in $files) {
    [PSCustomObject]@{name=$f.Name; size=$f.Length; ticks=[string]$f.LastWriteTimeUtc.Ticks;
        ready=(($now - $f.LastWriteTimeUtc).TotalSeconds -ge 30)}
})
[Console]::Write((ConvertTo-Json -InputObject $rows -Compress))
'''
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / 'manifest.json'
        _read_windows(script, output)
        rows = json.loads(output.read_text(encoding='utf-8-sig'))
    if not isinstance(rows, list):
        raise ValueError('云电脑返回了无效的 CSV 清单')
    manifest = {}
    for row in rows:
        validate_filename(row['name'])
        manifest[row['name']] = row
    return manifest


def _prepare(encoded: Path, target: Path) -> dict:
    try:
        archive = base64.b64decode(encoded.read_bytes(), validate=True)
        z = zipfile.ZipFile(io.BytesIO(archive))
    except (ValueError, zipfile.BadZipFile) as exc:
        raise ValueError('云电脑返回的数据不是有效压缩包') from exc
    with z:
        files = z.infolist()
        if len(files) > 1000 or sum(f.file_size for f in files) > MAX_TOTAL:
            raise ValueError('文件数量或解压大小超过限制')
        seen = set()
        for entry in files:
            if not NAME.fullmatch(entry.filename) or entry.filename in seen:
                raise ValueError('压缩包包含不支持或重复的文件名')
            seen.add(entry.filename)
            raw = z.read(entry)
            path = target / entry.filename
            if raw.startswith(b'PK\x03\x04'):
                if entry.file_size > 20 * 1024 * 1024:
                    raise ValueError('Excel 文件超过大小限制')
                import openpyxl
                workbook = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
                with path.open('w', encoding='utf-8-sig', newline='') as f:
                    csv.writer(f).writerows(workbook.active.iter_rows(values_only=True))
                workbook.close()
            else:
                path.write_bytes(raw)
    comments = load_records(target)
    contents = load_content_records(target)
    if any(not str(row.get('aweme_id') or '').isdigit() for row in comments):
        raise ValueError('评论缺少真实数字作品 ID，未导入')
    return {'files': len(files), 'prepared_comments': len(comments), 'prepared_contents': len(contents)}


def _import_on_destination(prepared: Path, *, dry_run: bool) -> dict:
    """Send validated CSVs to the old server; never fall back to the local DB."""
    identity = os.getenv('CHONGXI_DOUYIN_SSH_KEY', '/root/.ssh/id_ed25519_cloud_csv')
    cmd = ['ssh', '-i', identity, '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes',
           '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=10',
           'root@' + DESTINATION, '/home/admin/projects/chongxi/.venv/bin/python',
           REMOTE_IMPORTER]
    if dry_run:
        cmd.append('--dry-run')
    with tempfile.TemporaryFile() as archive:
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as z:
            for path in sorted(prepared.iterdir()):
                if not path.is_file() or not NAME.fullmatch(path.name):
                    raise ValueError('待导入目录包含不支持的文件')
                z.write(path, path.name)
        archive.seek(0)
        try:
            proc = subprocess.run(cmd, stdin=archive, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=600, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError('目标服务器导入超时，部分数据可能已写入') from exc
    if proc.returncode:
        raise RuntimeError('目标服务器导入失败，部分数据可能已写入；请检查目标服务器日志')
    try:
        result = json.loads(proc.stdout)
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError('目标服务器返回无效结果，部分数据可能已写入') from exc
    if (not isinstance(result, dict) or result.get('ok') is not True
            or result.get('server_uuid') != DESTINATION_UUID
            or result.get('database') != 'csv_labeling'
            or result.get('dry_run') is not dry_run):
        raise RuntimeError('目标服务器返回的数据库信息不匹配，部分数据可能已写入')
    return result


def pull_and_import(*, dry_run: bool = False, filename: str | None = None) -> dict:
    with open(LOCK, 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('已有拉取任务正在运行') from exc
        with tempfile.TemporaryDirectory(prefix='chongxi-douyin-') as tmp:
            root = Path(tmp)
            encoded = root / 'transfer.b64'
            prepared = root / 'prepared'
            prepared.mkdir()
            _read_windows(_archive_script(filename), encoded)
            info = _prepare(encoded, prepared)
            if filename is not None and (info['files'] != 1 or not (prepared / filename).is_file()):
                raise ValueError('云电脑返回的 CSV 与请求不符')
            result = _import_on_destination(prepared, dry_run=dry_run)
            if any(result.get(k) != info[k] for k in info):
                raise RuntimeError('目标服务器接收的文件或记录数量不一致，部分数据可能已写入')
            return {**result, 'destination_server': DESTINATION}
