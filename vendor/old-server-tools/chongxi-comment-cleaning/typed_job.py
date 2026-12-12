#!/usr/bin/env python3
"""Run an authenticated API request to classify and extract comment experience."""
import hashlib,json,os,sys,time
from concurrent.futures import ThreadPoolExecutor,as_completed
from pathlib import Path
sys.path.insert(0,'/home/admin/projects/chongxi')
import pymysql
from openai import OpenAI
from app_config import get_mysql_config
import run_typed_extract as pipeline
extractor=pipeline.extractor
STATE=Path('/var/lib/chongxi-comment-denoise-api')
MAX_ERROR_ATTEMPTS=max(0,int(os.environ.get('EXTRACT_MAX_ERROR_ATTEMPTS','2')))
ERROR_COOLDOWN_MINUTES=max(0,int(os.environ.get('EXTRACT_ERROR_COOLDOWN_MINUTES','60')))
EXTRACT_WORKERS=max(1,min(20,int(os.environ.get('EXTRACT_WORKERS','10'))))


def write(path,data):
 temp=path.with_suffix('.tmp');temp.write_text(json.dumps(data,ensure_ascii=False),encoding='utf-8');os.chmod(temp,0o600);os.replace(temp,path)


def execute(job,data,path):
 params=data['params'];cfg=get_mysql_config(database='csv_labeling');cfg.update(cursorclass=pymysql.cursors.DictCursor,read_timeout=120,write_timeout=120,autocommit=False)
 from dotenv import dotenv_values
 model_env=dotenv_values('/etc/chongxi-comment-qianfan.env')
 qc={'api_key':model_env.get('QIANFAN_API_KEY'), 'base_url':model_env.get('QIANFAN_BASE_URL') or 'https://qianfan.baidubce.com/v2', 'model':model_env.get('QIANFAN_MODEL')}
 if not qc.get('api_key') or not qc.get('model'):raise RuntimeError('Qianfan API key or model is unavailable')
 client=OpenAI(api_key=qc['api_key'],base_url=qc['base_url'],timeout=90,max_retries=2)
 sha=hashlib.sha256(Path(extractor.__file__).read_bytes()).hexdigest()
 with pymysql.connect(**cfg) as db,db.cursor() as cur:
  cur.execute(pipeline.DDL);cur.execute(pipeline.FAIL);db.commit()
  clauses=["d.noise_status='keep'",'d.source_hash=SHA2(c.comment_text,256)',
   'EXISTS (SELECT 1 FROM douyin_comment_search_term_map m WHERE m.comment_external_id=c.external_id)',
   'NOT EXISTS (SELECT 1 FROM douyin_comment_typed_extraction t WHERE t.comment_external_id=c.external_id AND BINARY t.comment_snapshot=BINARY d.clean_text)']
  args=[]
  if params['search_keyword']:
   clauses.append('c.search_keyword=%s');args.append(params['search_keyword'])
  if params['skip_existing']:
   clauses.append('NOT EXISTS (SELECT 1 FROM douyin_comment_typed_extraction t WHERE t.comment_external_id=c.external_id AND t.source_hash=d.source_hash)')
   having=[]
   if MAX_ERROR_ATTEMPTS>0:having.append('COUNT(*)>=%s');args.append(MAX_ERROR_ATTEMPTS)
   if ERROR_COOLDOWN_MINUTES>0:having.append('MAX(e.updated_at)>=NOW() - INTERVAL %s MINUTE');args.append(ERROR_COOLDOWN_MINUTES)
   if having:
    clauses.append('NOT EXISTS (SELECT 1 FROM douyin_comment_typed_extraction_errors e WHERE e.comment_external_id=c.external_id GROUP BY e.comment_external_id HAVING '+' OR '.join(having)+')')
   data['error_filter']={'max_error_attempts':MAX_ERROR_ATTEMPTS,'error_cooldown_minutes':ERROR_COOLDOWN_MINUTES}
  cur.execute('''SELECT c.external_id AS comment_external_id,c.search_keyword,d.clean_text AS comment_text_snapshot,
      d.source_hash,c.post_title,c.post_content FROM douyin_raw_comments c
      JOIN douyin_comment_denoise d ON d.comment_external_id=c.external_id WHERE '''+' AND '.join(clauses)+
      ' ORDER BY c.external_id LIMIT %s',(*args,params['limit']))
  rows=cur.fetchall();ids=[r['comment_external_id'] for r in rows];questions={x:set() for x in ids}
  if ids:
   marks=','.join(['%s']*len(ids))
   cur.execute('SELECT m.comment_external_id,s.source_questions FROM douyin_comment_search_term_map m JOIN douyin_search_term_snapshot s USING(topic_key,position_no) WHERE m.comment_external_id IN ('+marks+')',ids)
   for r in cur.fetchall():
    q=r['source_questions'];q=json.loads(q) if isinstance(q,str) else q;questions[r['comment_external_id']].update(q)
  if any(not questions[x] for x in ids):raise ValueError('missing source questions')
  data['selected_comments']=len(rows);data['progress']={'completed':0,'failed':0,'total':len(rows)};write(path,data)
  if params['dry_run']:
   data['preview']=[{'comment_external_id':r['comment_external_id'],'search_keyword':r['search_keyword']} for r in rows]
   return {'completed':0,'failed':0,'total':len(rows),'dry_run':True}
  def work(row):
   context='\n'.join(x for x in (row['post_title'],row['post_content']) if x) or None
   item={'comment_id':row['comment_external_id'],'search_keyword':row['search_keyword'],'post_context':context,'parent_comment':None,'comment':row['comment_text_snapshot']}
   typ=extractor.classify_comment(client,qc['model'],item)
   result=extractor.extract(client,qc['model'],item,json_mode=True,retries=3) if typ['comment_type'] in ('用户经验','混合') else None
   return item,typ,result
  saved=failed=0;counts={}
  data['workers']=EXTRACT_WORKERS
  with ThreadPoolExecutor(max_workers=EXTRACT_WORKERS) as pool:
   futures={pool.submit(work,row):row for row in rows}
   for future in as_completed(futures):
    row=futures[future];ident=row['comment_external_id']
    try:
     item,typ,result=future.result();records=result['records'] if result is not None else [None];vals=[]
     for i,record in enumerate(records,1):
      fields=[json.dumps(record[k],ensure_ascii=False) for k in extractor.FIELDS] if record is not None else [None]*7
      vals.append((job,ident,i,row['search_keyword'],item['comment'],item['post_context'],None,json.dumps(sorted(questions[ident]),ensure_ascii=False),typ['comment_type'],json.dumps(typ['question_text'],ensure_ascii=False),typ['experience_quote'],typ['reason'],*fields,row['source_hash'],qc['model'],'typed-1.0',sha))
     cur.executemany('''INSERT INTO douyin_comment_typed_extraction(run_id,comment_external_id,record_no,search_keyword,comment_snapshot,post_context_snapshot,parent_comment_snapshot,source_questions,comment_type,question_text,experience_quote,classification_reason,`object`,phenomenon,scenario,observation,cause,action,outcome,source_hash,model,schema_version,script_sha256) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',vals)
     db.commit();saved+=1;counts[typ['comment_type']]=counts.get(typ['comment_type'],0)+1
    except Exception as exc:
     db.rollback();cur.execute('INSERT INTO douyin_comment_typed_extraction_errors(run_id,comment_external_id,error_type,error_message) VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE error_type=VALUES(error_type),error_message=VALUES(error_message)',(job,ident,type(exc).__name__,str(exc)[:1000]));db.commit();failed+=1
    data['progress']={'completed':saved,'failed':failed,'total':len(rows),'types':counts};write(path,data)
  return {'completed':saved,'failed':failed,'total':len(rows),'types':counts,'dry_run':False}


def main():
 job=sys.argv[1];path=STATE/(job+'.json');data=json.loads(path.read_text());data.update(status='running',pid=os.getpid(),started_at=int(time.time()));write(path,data)
 try:
  result=execute(job,data,path);data.update(status='completed_with_errors' if result['failed'] else 'succeeded',result=result,finished_at=int(time.time()))
 except Exception as exc:
  data.update(status='failed',error_type=type(exc).__name__,error_message=str(exc)[:500],finished_at=int(time.time()))
 write(path,data)
if __name__=='__main__':main()
