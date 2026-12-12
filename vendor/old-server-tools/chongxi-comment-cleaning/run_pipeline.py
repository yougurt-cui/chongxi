#!/usr/bin/env python3
"""Import a knowledge snapshot, map Douyin search keywords and classify comments."""
import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, '/home/admin/projects/chongxi')
import pymysql
from app_config import get_mysql_config
from comment_dedup import history_winners, historical_pairs, preserve_history, choose_winners, decide

DDL = [
'''CREATE TABLE IF NOT EXISTS csv_labeling.douyin_search_term_snapshot (
 topic_key CHAR(64) NOT NULL, position_no TINYINT UNSIGNED NOT NULL,
 search_term VARCHAR(255) NOT NULL, source_questions JSON NOT NULL,
 PRIMARY KEY(topic_key,position_no), KEY idx_term(search_term)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci''',
'''CREATE TABLE IF NOT EXISTS csv_labeling.douyin_comment_search_term_map (
 comment_external_id CHAR(32) NOT NULL, topic_key CHAR(64) NOT NULL,
 position_no TINYINT UNSIGNED NOT NULL,
 PRIMARY KEY(comment_external_id,topic_key,position_no), KEY idx_topic(topic_key,position_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci''',
'''CREATE TABLE IF NOT EXISTS csv_labeling.douyin_comment_denoise (
 comment_external_id CHAR(32) NOT NULL PRIMARY KEY,
 clean_text LONGTEXT NOT NULL, noise_status VARCHAR(16) NOT NULL,
 noise_reason VARCHAR(64) NOT NULL, duplicate_of_external_id CHAR(32) NULL,
 source_hash CHAR(64) NOT NULL, rule_version VARCHAR(64) NOT NULL,
 processed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
 KEY idx_status(noise_status), KEY idx_reason(noise_reason)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci''']


def load_snapshot(path):
 data=json.loads(Path(path).read_text(encoding='utf-8'))
 if not isinstance(data,list) or not data: raise ValueError('empty snapshot')
 keys=set(); rows=[]
 for row in data:
  key=(row['topic_key'],row['position_no']); questions=row['source_questions']
  if key in keys or len(key[0])!=64 or not isinstance(key[1],int) or not row['search_term'] or not isinstance(questions,list) or not questions or any(not isinstance(q,str) or not q.strip() for q in questions):
   raise ValueError('invalid or duplicate snapshot entry')
  keys.add(key); rows.append((*key,row['search_term'],json.dumps(questions,ensure_ascii=False)))
 return rows


def main():
 p=argparse.ArgumentParser(description=__doc__)
 p.add_argument('--snapshot',required=True,help='UTF-8 JSON snapshot exported from the new server')
 args=p.parse_args(); data=load_snapshot(args.snapshot)
 config=get_mysql_config(database='csv_labeling'); config.update(cursorclass=pymysql.cursors.DictCursor,read_timeout=300,write_timeout=300,autocommit=False)
 version=hashlib.sha256(Path(__file__).with_name('community_denoise.py').read_bytes()).hexdigest()[:16]
 with pymysql.connect(**config) as db,db.cursor() as cur:
  cur.execute("SELECT GET_LOCK('chongxi_douyin_denoise_v1', 5) acquired")
  if cur.fetchone()['acquired']!=1: raise RuntimeError('another run is active')
  try:
   for sql in DDL: cur.execute(sql)
   db.commit()
   cur.execute('DELETE FROM douyin_comment_search_term_map')
   cur.execute('DELETE FROM douyin_search_term_snapshot')
   cur.executemany('INSERT INTO douyin_search_term_snapshot VALUES (%s,%s,%s,%s)',data)
   cur.execute('''INSERT INTO douyin_comment_search_term_map(comment_external_id,topic_key,position_no)
      SELECT c.external_id,s.topic_key,s.position_no FROM douyin_raw_comments c
      JOIN douyin_search_term_snapshot s ON c.search_keyword=s.search_term
      WHERE c.search_keyword IS NOT NULL AND c.search_keyword<>'' ''')
   mappings=cur.rowcount; db.commit()
   print(json.dumps({'phase':'mapped','snapshot_terms':len(data),'mappings':mappings}),flush=True)
   # Reuse an existing result before considering any new copy. A historical
   # extraction can contain several event rows; its comment is still one result.
   cur.execute("""SELECT comment_snapshot,comment_external_id FROM douyin_comment_typed_extraction
      ORDER BY created_at DESC,run_id DESC,comment_external_id DESC,record_no DESC""")
   history_rows=cur.fetchall()
   history=history_winners(history_rows)
   previous_pairs=historical_pairs(history_rows)
   del history_rows
   cur.execute("""SELECT c.external_id,c.comment_text FROM douyin_raw_comments c
      WHERE EXISTS (SELECT 1 FROM douyin_comment_search_term_map m WHERE m.comment_external_id=c.external_id)
      ORDER BY c.comment_date DESC,c.ingest_ts DESC,c.id DESC""")
   winners=choose_winners(cur.fetchall(),history)
   last=''; counts={'keep':0,'review':0,'drop':0,'historical_unchanged':0}; total=0
   while True:
    cur.execute('''SELECT c.external_id,c.comment_text,(d.source_hash=SHA2(c.comment_text,256)) AS has_current_denoise FROM douyin_raw_comments c
      LEFT JOIN douyin_comment_denoise d ON d.comment_external_id=c.external_id
      WHERE c.external_id>%s AND EXISTS (SELECT 1 FROM douyin_comment_search_term_map m WHERE m.comment_external_id=c.external_id)
      ORDER BY c.external_id LIMIT 500''',(last,))
    entries=cur.fetchall()
    if not entries: break
    output=[]
    for row in entries:
     raw=row['comment_text']
     status,reason,clean,duplicate=decide(raw,row['external_id'],history,winners)
     if preserve_history(row['external_id'],clean,previous_pairs,row['has_current_denoise']):
      counts['historical_unchanged']+=1
      continue  # Do not rewrite rows already represented in historical results.
     counts[status]+=1
     output.append((row['external_id'],clean,status,reason,duplicate,hashlib.sha256(raw.encode('utf-8')).hexdigest(),version))
    if output: cur.executemany('''INSERT INTO douyin_comment_denoise
       (comment_external_id,clean_text,noise_status,noise_reason,duplicate_of_external_id,source_hash,rule_version)
       VALUES (%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE
       clean_text=VALUES(clean_text),noise_status=VALUES(noise_status),noise_reason=VALUES(noise_reason),
       duplicate_of_external_id=VALUES(duplicate_of_external_id),source_hash=VALUES(source_hash),
       rule_version=VALUES(rule_version),processed_at=CURRENT_TIMESTAMP''',output)
    db.commit();total+=len(entries);last=entries[-1]['external_id']
    if total%10000==0:print(json.dumps({'phase':'denoising','processed':total}),flush=True)
   print(json.dumps({'phase':'completed','comments':total,'statuses':counts,'rule_version':version},ensure_ascii=False),flush=True)
  except Exception:
   db.rollback();raise
  finally:
   cur.execute("SELECT RELEASE_LOCK('chongxi_douyin_denoise_v1')")

if __name__=='__main__':main()
