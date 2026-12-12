"""Import validated cloud-computer CSVs into the old server's local MySQL."""
import argparse
import json
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, '/home/admin/projects/chongxi')
import pymysql
from adapters.comment_data_adapter import load_content_records, load_default_db_config
from vendor.csv_mysql_labeling.scripts.generate_douyin_raw_comments_sql import load_records

MAX_TOTAL = 200 * 1024 * 1024
NAME = re.compile(r'^search_(?:comments|contents)_[A-Za-z0-9_.-]+\.csv$')
EXPECTED_UUID = '31d6b18c-3327-11f1-95c6-00163e093882'


def verify_destination():
    cfg = load_default_db_config()
    if cfg.get('host') not in ('127.0.0.1', 'localhost', '::1') or cfg.get('database') != 'csv_labeling':
        raise RuntimeError('目标数据库配置不是本机 csv_labeling')
    with pymysql.connect(**cfg, connect_timeout=10) as db, db.cursor() as cur:
        cur.execute('SELECT @@server_uuid, DATABASE()')
        uuid, database = cur.fetchone()
    if uuid != EXPECTED_UUID or database != 'csv_labeling':
        raise RuntimeError('目标数据库服务器身份不匹配')
    return uuid, database


def unpack_archive(stream, target):
    with tempfile.TemporaryFile() as archive:
        total = 0
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_TOTAL * 2:
                raise ValueError('压缩包超过大小限制')
            archive.write(chunk)
        archive.seek(0)
        with zipfile.ZipFile(archive) as z:
            files = z.infolist()
            if not files or len(files) > 1000 or sum(f.file_size for f in files) > MAX_TOTAL:
                raise ValueError('文件数量或解压大小不符合要求')
            seen = set()
            for entry in files:
                if not NAME.fullmatch(entry.filename) or entry.filename in seen:
                    raise ValueError('压缩包包含不支持或重复的文件名')
                seen.add(entry.filename)
                with z.open(entry) as source, (target / entry.filename).open('wb') as output:
                    shutil.copyfileobj(source, output)
            return len(files)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    uuid, database = verify_destination()
    if args.check:
        print(json.dumps({'ok': True, 'server_uuid': uuid, 'database': database}))
        return
    with tempfile.TemporaryDirectory(prefix='chongxi-cloud-douyin-import-') as tmp:
        prepared = Path(tmp)
        files = unpack_archive(sys.stdin.buffer, prepared)
        comments = load_records(prepared)
        contents = load_content_records(prepared)
        if any(not str(row.get('aweme_id') or '').isdigit() for row in comments):
            raise ValueError('评论缺少真实数字作品 ID，未导入')
        info = {'ok': True, 'dry_run': args.dry_run, 'server_uuid': uuid, 'database': database,
                'files': files, 'prepared_comments': len(comments), 'prepared_contents': len(contents)}
        if not args.dry_run:
            from services.consumer_analysis_service import collect_consumer_comments
            result = collect_consumer_comments({'steps': ['douyin_contents', 'douyin'],
                'douyin_dir': str(prepared), 'move_douyin_success_files': False})
            info['results'] = {k: {x: v for x, v in item.items()
                if x in ('table_name', 'prepared_rows', 'inserted_rows')}
                for k, item in result['results'].items()}
        print(json.dumps(info, ensure_ascii=False))


if __name__ == '__main__':
    main()
