"""Reconcile unprocessed Douyin comment keywords with the experience-term snapshot."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shlex
import subprocess

from scripts import run_experience_topics_schedule as schedule
from services import community_experience_service as experience

# Read the old snapshot before replacing it, and use only already-imported CSV
# comments without any successful extraction. Existing results are never modified.
REMOTE_READ = r'''
import json,sys
from pathlib import Path
sys.path.insert(0, '/home/admin/projects/chongxi')
import pymysql
from app_config import get_mysql_config
p=Path('/opt/chongxi-comment-cleaning/search_terms.json')
snapshot=json.loads(p.read_text(encoding='utf-8'))
cfg=get_mysql_config(database='csv_labeling');cfg.update(cursorclass=pymysql.cursors.DictCursor,connect_timeout=10,read_timeout=90)
filename=sys.argv[1] if len(sys.argv)>1 else ''
files=[filename] if filename else sorted(p.name for p in Path('/home/admin/data/chongxi/douyin_csv').glob('search_comments_*.csv') if p.is_file())
if not files: raise ValueError('旧服务器评论 CSV 目录没有文件')
with pymysql.connect(**cfg) as db, db.cursor() as cur:
 marks=','.join(['%s']*len(files))
 cur.execute("""SELECT c.search_keyword,COUNT(*) AS pending_comments
 FROM douyin_raw_comments c
 WHERE c.source_file IN ("""+marks+""") AND c.search_keyword IS NOT NULL AND TRIM(c.search_keyword) <> ''
 AND NOT EXISTS (SELECT 1 FROM douyin_comment_typed_extraction t WHERE t.comment_external_id=c.external_id)
 GROUP BY c.search_keyword ORDER BY c.search_keyword""",files)
 rows=cur.fetchall()
print(json.dumps({'snapshot':snapshot,'pending':rows,'files':files},ensure_ascii=False))
'''


def read_old_server(cfg, filename=None):
    if not cfg.snapshot_target_host.strip():
        raise ValueError('旧服务器未配置')
    cmd = ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
           '-o', 'ConnectTimeout=15', '-p', str(cfg.snapshot_ssh_port)]
    if cfg.snapshot_ssh_key.strip():
        cmd += ['-i', cfg.snapshot_ssh_key.strip(), '-o', 'IdentitiesOnly=yes']
    remote_cmd = f'{shlex.quote(cfg.snapshot_remote_python)} -c {shlex.quote(REMOTE_READ)}'
    if filename:
        remote_cmd += ' ' + shlex.quote(filename)
    cmd += [cfg.snapshot_target_host, remote_cmd]
    p = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
    if p.returncode:
        raise RuntimeError('无法读取旧服务器待处理评论和快照')
    data = json.loads(p.stdout)
    if not isinstance(data.get('snapshot'), list) or not isinstance(data.get('pending'), list):
        raise ValueError('旧服务器返回数据格式不正确')
    return data


def canonical_external_key(term):
    return hashlib.sha256(('csv-search-term-v1\0' + term).encode('utf-8')).hexdigest()


def insert_external(cur, term, questions, source_kind):
    """Create a marked placeholder without inventing a knowledge article."""
    if not isinstance(term, str) or not term.strip() or len(term) > 255:
        raise ValueError('检索词为空或超过 255 字')
    term = term.strip()
    questions = list(dict.fromkeys(q.strip() for q in questions if isinstance(q, str) and q.strip()))
    if not questions:
        raise ValueError('检索词缺少来源问题')
    cur.execute('SELECT topic_key FROM experience_search_term WHERE search_term=%s LIMIT 1', (term,))
    if cur.fetchone():
        return False
    key = canonical_external_key(term)
    cur.execute('INSERT INTO experience_topic (topic_key,object_scope,object_name,scenario,behavior,result_text) VALUES (%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE topic_key=topic_key',
                (key, experience.store.dumps(['unknown','all','all_stages']), '待确认', '', '', ''))
    cur.execute('INSERT IGNORE INTO experience_search_term (topic_key,position_no,search_term,source_questions,source_kind,source_created_at) VALUES (%s,1,%s,%s,%s,NOW())',
                (key, term, experience.store.dumps(questions), source_kind))
    return True


def classify_pending_csv(cur):
    """Use the same validated classifier as generated terms; keep failures retryable."""
    cur.execute("""SELECT topic_key, search_term FROM experience_search_term
        WHERE source_kind='csv_keyword' AND (health_topic IS NULL OR topic_type IS NULL
        OR knowledge_type IS NULL OR health_topic_category IS NULL) ORDER BY topic_key""")
    rows = list(cur.fetchall())
    completed = 0
    failures = []
    for offset in range(0, len(rows), 5):
        batch = rows[offset:offset + 5]
        try:
            results = experience.classify_terms(['[]', '待确认', '', '', ''], [r['search_term'] for r in batch])
            for row in batch:
                term = row['search_term']
                topic, topic_type, knowledge_type, topic_category, term_type = results[term]
                is_cat = '猫' in term or '喵' in term
                is_dog = '狗' in term or '犬' in term
                category = '猫' if is_cat and not is_dog else '狗' if is_dog and not is_cat else '未分类'
                cur.execute("""UPDATE experience_search_term SET
                  category=CASE WHEN category='未分类' THEN %s ELSE category END,
                  term_type=CASE WHEN term_type='待确认' THEN %s ELSE term_type END,
                  health_topic=COALESCE(health_topic,%s),topic_type=COALESCE(topic_type,%s),
                  knowledge_type=COALESCE(knowledge_type,%s),health_topic_category=COALESCE(health_topic_category,%s)
                  WHERE topic_key=%s AND source_kind='csv_keyword'""",
                  (category, term_type, topic, topic_type, knowledge_type, topic_category, row['topic_key']))
                completed += 1
        except Exception as exc:
            failures.append(type(exc).__name__)
    return {'pending':len(rows), 'classified':completed, 'failed_batches':len(failures)}


def _export(conn):
    with conn.cursor() as cur:
        return experience.export_search_terms_snapshot(cur)


def _sync(cfg, items):
    data, sha = schedule.serialize_snapshot(items)
    return schedule.sync_snapshot_atomic(cfg, data, sha)


def reconcile(dry_run=False, filename=None):
    if filename is not None:
        from services.cloud_douyin_pull_service import validate_filename
        validate_filename(filename)
        if not filename.startswith('search_comments_'):
            raise ValueError('仅支持评论 CSV')
    cfg = schedule.load_config()
    cfg.lock_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with cfg.lock_file.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('检索词同步任务正在运行') from exc
        old = read_old_server(cfg, filename)
        pending = old['pending']
        # Preserve the pre-replacement snapshot across a crash or failed sync.
        recovery = cfg.state_db.parent / 'reconcile-old-snapshot.json'
        if recovery.exists():
            previous = json.loads(recovery.read_text(encoding='utf-8'))
            if not isinstance(previous, list):
                raise ValueError('旧快照恢复文件无效')
            old['snapshot'] = previous + old['snapshot']
        if not dry_run and not recovery.exists():
            recovery.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temp = recovery.with_suffix('.tmp')
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(old['snapshot'], f, ensure_ascii=False)
                f.flush(); os.fsync(f.fileno())
            os.replace(temp, recovery)
        with experience.store.connect() as db, db.cursor() as cur:
            cur.execute("SELECT GET_LOCK(CONCAT('exp_topics:',LEFT(SHA2(DATABASE(),256),40)),10) AS acquired")
            if cur.fetchone()['acquired'] != 1:
                raise RuntimeError('检索词表正在重建')
            try:
                initial = _export(db)
                if not initial:
                    raise ValueError('新服务器检索词表为空，不覆盖旧快照')
                # DDL is only allowed in a real run: MySQL DDL commits transactions.
                if not dry_run:
                    experience.ensure_term_classification_columns(cur); db.commit()
                    first_sync = _sync(cfg, initial)
                else:
                    first_sync = {'action':'dry_run'}
                matched, missing = [], []
                for row in pending:
                    term = row['search_keyword']
                    cur.execute('SELECT COUNT(*) AS n FROM experience_search_term WHERE search_term=%s', (term,))
                    (matched if cur.fetchone()['n'] else missing).append(row)
                old_missing = []
                for row in old['snapshot']:
                    term = row.get('search_term')
                    if not isinstance(term, str) or not term.strip():
                        raise ValueError('旧快照检索词无效')
                    cur.execute('SELECT COUNT(*) AS n FROM experience_search_term WHERE search_term=%s', (term,))
                    if not cur.fetchone()['n']:
                        old_missing.append(row)
                old_added = csv_added = 0
                if not dry_run:
                    for row in old_missing:
                        old_added += insert_external(cur, row['search_term'], row.get('source_questions') or [], 'old_snapshot')
                    for row in missing:
                        csv_added += insert_external(cur, row['search_keyword'], [row['search_keyword']], 'csv_keyword')
                    classification = classify_pending_csv(cur)
                    db.commit()
                    final = _export(db)
                    final_sync = _sync(cfg, final)
                    recovery.unlink(missing_ok=True)
                else:
                    db.rollback(); final_sync = {'action':'dry_run'}; classification = {'action':'dry_run'}
                return {'ok':True,'dry_run':dry_run,'pending_comments':sum(int(x['pending_comments']) for x in pending),
                        'files':old['files'],'pending_terms':len(pending),'matched_terms':len(matched),'missing_terms':missing,
                        'old_missing_rows':len(old_missing),'old_added':old_added,'csv_added':csv_added,
                        'initial_snapshot':first_sync,'final_snapshot':final_sync,'classification':classification}
            except Exception:
                db.rollback()
                raise
            finally:
                cur.execute("SELECT RELEASE_LOCK(CONCAT('exp_topics:',LEFT(SHA2(DATABASE(),256),40)))")
