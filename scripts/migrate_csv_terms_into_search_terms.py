"""Move legacy external-term provenance into experience_search_term safely."""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services import community_experience_service as service


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--drop-legacy', action='store_true')
    parser.add_argument('--backup', required=True)
    args = parser.parse_args()
    if args.drop_legacy and not args.apply:
        parser.error('--drop-legacy requires --apply')
    with service.store.connect() as db, db.cursor() as cur:
        cur.execute("SELECT GET_LOCK(CONCAT('exp_topics:',LEFT(SHA2(DATABASE(),256),40)),10) AS acquired")
        if cur.fetchone()['acquired'] != 1:
            raise RuntimeError('experience topic refresh busy')
        try:
            cur.execute("SELECT COUNT(*) n FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='experience_external_terms'")
            exists = bool(cur.fetchone()['n'])
            if not exists:
                print(json.dumps({'legacy_exists':False})); return
            cur.execute('SELECT topic_key,search_term,source_questions,source_kind,created_at FROM experience_external_terms ORDER BY topic_key')
            rows = list(cur.fetchall())
            cur.execute("""SELECT COUNT(*) n FROM experience_external_terms e
                LEFT JOIN experience_search_term s ON s.topic_key=e.topic_key AND s.search_term=e.search_term
                WHERE s.topic_key IS NULL""")
            missing = cur.fetchone()['n']
            if missing:
                raise RuntimeError(f'旧来源表有 {missing} 条检索词未找到对应记录，不可删除')
            if not args.apply:
                print(json.dumps({'legacy_exists':True,'rows':len(rows),'unmatched':missing})); return
            path = Path(args.backup)
            if path.exists():
                raise RuntimeError('备份文件已存在，拒绝覆盖')
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(rows, f, ensure_ascii=False, default=str)
                f.flush(); os.fsync(f.fileno())
            service.ensure_term_classification_columns(cur)
            cur.execute("""UPDATE experience_search_term s JOIN experience_external_terms e
                ON s.topic_key=e.topic_key AND s.search_term=e.search_term
                SET s.source_kind=e.source_kind,s.source_created_at=e.created_at""")
            cur.execute("""UPDATE experience_search_term s SET s.source_kind='generated'
                WHERE s.source_kind='existing' AND EXISTS
                (SELECT 1 FROM experience_topic_source x WHERE x.topic_key=s.topic_key)""")
            db.commit()
            cur.execute("""SELECT COUNT(*) n FROM experience_external_terms e JOIN experience_search_term s
                ON s.topic_key=e.topic_key AND s.search_term=e.search_term
                WHERE s.source_kind=e.source_kind AND s.source_created_at=e.created_at""")
            verified=cur.fetchone()['n']
            if verified != len(rows):
                raise RuntimeError('来源字段校验失败，保留旧表')
            if args.drop_legacy:
                cur.execute('DROP TABLE experience_external_terms')
            print(json.dumps({'rows':len(rows),'verified':verified,'backup':str(path),'legacy_dropped':args.drop_legacy}))
        except Exception:
            db.rollback(); raise
        finally:
            cur.execute("SELECT RELEASE_LOCK(CONCAT('exp_topics:',LEFT(SHA2(DATABASE(),256),40)))")


if __name__ == '__main__': main()
