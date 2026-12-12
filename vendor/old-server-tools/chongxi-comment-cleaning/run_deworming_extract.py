#!/usr/bin/env python3
"""Run community_extract.py on 100 mapped deworming comments."""
import argparse,json,sys,uuid,hashlib
from datetime import datetime
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor,as_completed
sys.path.insert(0,'/home/admin/projects/chongxi')
import pymysql
from openai import OpenAI
from app_config import get_mysql_config,get_qwen_config
import community_extract as extractor

DDL='''CREATE TABLE IF NOT EXISTS douyin_comment_extraction_v1 (
 run_id VARCHAR(64) NOT NULL, comment_external_id CHAR(32) NOT NULL, record_no INT NOT NULL,
 search_keyword VARCHAR(255) NOT NULL, comment_snapshot LONGTEXT NOT NULL,
 post_context_snapshot LONGTEXT NULL, parent_comment_snapshot LONGTEXT NULL,
 source_questions JSON NOT NULL, `object` JSON NOT NULL, phenomenon JSON NOT NULL,
 scenario JSON NOT NULL, observation JSON NOT NULL, cause JSON NOT NULL,
 action JSON NOT NULL, outcome JSON NOT NULL, source_hash CHAR(64) NOT NULL,
 model VARCHAR(64) NOT NULL, schema_version VARCHAR(32) NOT NULL, script_sha256 CHAR(64) NOT NULL,
 created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(run_id,comment_external_id,record_no), KEY idx_run_keyword(run_id,search_keyword)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci'''
FAIL='''CREATE TABLE IF NOT EXISTS douyin_comment_extraction_v1_errors (
 run_id VARCHAR(64) NOT NULL, comment_external_id CHAR(32) NOT NULL,
 error_type VARCHAR(128) NOT NULL, error_message VARCHAR(1000) NOT NULL,
 updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
 PRIMARY KEY(run_id,comment_external_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci'''

def main():
 p=argparse.ArgumentParser();p.add_argument('--run-id');p.add_argument('--workers',type=int,default=5);a=p.parse_args()
 if not 1<=a.workers<=5:raise ValueError('workers must be 1..5')
 run=a.run_id or datetime.now().strftime('deworming-extract-%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:6]
 cfg=get_mysql_config(database='csv_labeling');cfg.update(cursorclass=pymysql.cursors.DictCursor,read_timeout=120,write_timeout=120,autocommit=False)
 qc=get_qwen_config({'model':'qwen-plus'});client=OpenAI(api_key=qc['api_key'],base_url=qc['base_url'],timeout=90,max_retries=0)
 sha=hashlib.sha256(Path(extractor.__file__).read_bytes()).hexdigest()
 with pymysql.connect(**cfg) as db,db.cursor() as cur:
  cur.execute(DDL);cur.execute(FAIL);db.commit()
  cur.execute("""SELECT c.external_id AS comment_external_id,c.search_keyword,
    d.clean_text AS comment_text_snapshot,d.source_hash,c.post_title,c.post_content
    FROM douyin_raw_comments c JOIN douyin_comment_denoise d ON d.comment_external_id=c.external_id
    WHERE c.search_keyword=%s AND d.noise_status='keep'
      AND EXISTS (SELECT 1 FROM douyin_comment_search_term_map m WHERE m.comment_external_id=c.external_id)
      AND NOT EXISTS (SELECT 1 FROM douyin_comment_qwen_labels l WHERE l.run_id=%s AND l.comment_external_id=c.external_id)
    ORDER BY c.external_id LIMIT 100""",('幼猫体外驱虫','qwen-pilot-20261208-184015-cddbd3'))
  rows=cur.fetchall()
  if len(rows)!=100:raise ValueError('eligible mapped comments fewer than 100')
  ids=[r['comment_external_id'] for r in rows]
  marks=','.join(['%s']*len(ids)); questions={i:set() for i in ids}
  cur.execute("SELECT m.comment_external_id,s.source_questions FROM douyin_comment_search_term_map m JOIN douyin_search_term_snapshot s USING(topic_key,position_no) WHERE m.comment_external_id IN ("+marks+")",ids)
  for qrow in cur.fetchall():
   qs=qrow['source_questions']; qs=json.loads(qs) if isinstance(qs,str) else qs
   questions[qrow['comment_external_id']].update(qs)
  for row in rows:
   row['source_questions']=json.dumps(sorted(questions[row['comment_external_id']]),ensure_ascii=False)
   if not questions[row['comment_external_id']]:raise ValueError('missing source questions')
  cur.execute('SELECT DISTINCT comment_external_id FROM douyin_comment_extraction_v1 WHERE run_id=%s',(run,));done={r['comment_external_id'] for r in cur.fetchall()}
  if done-{r['comment_external_id'] for r in rows}:raise ValueError('run id does not match sample')
  rows=[r for r in rows if r['comment_external_id'] not in done]
  print(json.dumps({'run_id':run,'script_sha256':sha,'already_saved':len(done),'remaining':len(rows)}),flush=True)
  def work(row):
   context='\n'.join(x for x in (row['post_title'],row['post_content']) if x) or None
   item={'comment_id':row['comment_external_id'],'search_keyword':row['search_keyword'],'post_context':context,'parent_comment':None,'comment':row['comment_text_snapshot']}
   return item,extractor.extract(client,qc['model'],item,json_mode=True,retries=3)
  errors=0;saved=len(done)
  with ThreadPoolExecutor(max_workers=a.workers) as pool:
   futures={pool.submit(work,row):row for row in rows}
   for future in as_completed(futures):
    row=futures[future]; ident=row['comment_external_id']
    try:
     item,result=future.result();questions=row['source_questions']
     if not isinstance(questions,str):questions=json.dumps(questions,ensure_ascii=False)
     vals=[]
     for i,record in enumerate(result['records'],1):
      vals.append((run,ident,i,row['search_keyword'],item['comment'],item['post_context'],None,questions,*[json.dumps(record[k],ensure_ascii=False) for k in extractor.FIELDS],row['source_hash'],qc['model'],'1.0',sha))
     cur.executemany('''INSERT INTO douyin_comment_extraction_v1(run_id,comment_external_id,record_no,search_keyword,comment_snapshot,post_context_snapshot,parent_comment_snapshot,source_questions,`object`,phenomenon,scenario,observation,cause,action,outcome,source_hash,model,schema_version,script_sha256) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',vals)
     cur.execute('DELETE FROM douyin_comment_extraction_v1_errors WHERE run_id=%s AND comment_external_id=%s',(run,ident));db.commit();saved+=1
    except Exception as e:
     db.rollback();cur.execute('INSERT INTO douyin_comment_extraction_v1_errors(run_id,comment_external_id,error_type,error_message) VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE error_type=VALUES(error_type),error_message=VALUES(error_message)',(run,ident,type(e).__name__,str(e)[:1000]));db.commit();errors+=1
    if (saved+errors)%10==0:print(json.dumps({'run_id':run,'completed':saved,'errors':errors}),flush=True)
  print(json.dumps({'run_id':run,'completed':saved,'errors':errors},ensure_ascii=False),flush=True)
if __name__=='__main__':main()
