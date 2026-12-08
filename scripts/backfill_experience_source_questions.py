"""Backfill search-term question provenance from stored knowledge links."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services import community_experience_service as service


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    with service.store.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT GET_LOCK(CONCAT('exp_topics:',LEFT(SHA2(DATABASE(),256),40)),10) AS acquired")
        if cur.fetchone()['acquired'] != 1:
            raise RuntimeError('experience topic refresh busy')
        try:
            cur.execute('SELECT source_table,knowledge_id,topic_key FROM experience_topic_source')
            links = [(r['source_table'], r['knowledge_id'], r['topic_key']) for r in cur.fetchall()]
            questions = service.source_questions_for_links(cur, links)
            cur.execute('SELECT DISTINCT topic_key FROM experience_search_term')
            term_topics = {r['topic_key'] for r in cur.fetchall()}
            missing = term_topics - set(questions)
            if missing:
                raise ValueError(f'{len(missing)} 个检索主题没有可追溯的问题来源')
            cur.execute('SELECT COUNT(*) AS n FROM experience_search_term')
            count = cur.fetchone()['n']
            if args.apply:
                service.ensure_term_classification_columns(cur)
                cur.executemany('UPDATE experience_search_term SET source_questions=%s WHERE topic_key=%s',
                                [(service.store.dumps(questions[k]), k) for k in sorted(term_topics)])
                cur.execute('SELECT COUNT(*) AS n FROM experience_search_term WHERE source_questions IS NULL OR JSON_LENGTH(source_questions)=0')
                if cur.fetchone()['n']:
                    raise ValueError('回填后仍有检索词缺少问题来源')
                conn.commit()
            print(json.dumps({'applied': args.apply, 'terms': count, 'topics': len(term_topics),
                              'multiple_questions_topics': sum(len(questions[k]) > 1 for k in term_topics)}, ensure_ascii=False))
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.execute("SELECT RELEASE_LOCK(CONCAT('exp_topics:',LEFT(SHA2(DATABASE(),256),40)))")


if __name__ == '__main__':
    main()
