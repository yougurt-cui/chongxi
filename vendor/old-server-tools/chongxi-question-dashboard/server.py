#!/usr/bin/env python3
import base64,hmac,json,os,subprocess,time,threading,sys,hashlib,sqlite3
import pymysql
sys.path.insert(0,"/home/admin/projects/chongxi")
from app_config import get_mysql_config
from urllib.parse import urlsplit
import question_generator as generator
from dotenv import dotenv_values
_model_env=dotenv_values("/home/admin/projects/chongxi/.env")
for name,value in _model_env.items():
 if name.startswith("MYSQL_") and value is not None: os.environ.setdefault(name,value)
for target, source, default in (("LLM_API_KEY","DEEPSEEK_API_KEY",""),("LLM_MODEL","DEEPSEEK_MODEL","deepseek-flash"),("LLM_BASE_URL","DEEPSEEK_BASE_URL","https://api.deepseek.com")):
 os.environ.setdefault(target,_model_env.get(source) or default)
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
ROOT=Path('/opt/chongxi-question-dashboard')
GENERATION_LOCK=threading.BoundedSemaphore(1)
QUEUE_LOCK=threading.Lock()
QUEUE_DB=ROOT/'collection-queue.sqlite3'
def queue_db():
 db=sqlite3.connect(QUEUE_DB,timeout=10)
 db.execute('CREATE TABLE IF NOT EXISTS queued (key TEXT PRIMARY KEY,payload TEXT NOT NULL,submitted INTEGER NOT NULL DEFAULT 0)')
 return db
def bridge(command,payload=None):
 proc=subprocess.run(['ssh','-T','-i',str(ROOT/'bridge_key'),'-o','BatchMode=yes','-o','ConnectTimeout=8','-o','StrictHostKeyChecking=yes','root@8.130.163.165',command],input=json.dumps(payload,ensure_ascii=False).encode() if payload is not None else b'',capture_output=True,timeout=90)
 result=json.loads(proc.stdout)
 if proc.returncode or result.get('error'):raise ValueError(result.get('error') or '采集服务不可用')
 return result
def collection_status():
 try:return bridge('status')['items'],True
 except Exception:return {},False
class Handler(BaseHTTPRequestHandler):
 def do_GET(self):
  auth=self.headers.get('Authorization','')
  try:
   user,password=base64.b64decode(auth.removeprefix('Basic '),validate=True).decode().split(':',1)
   ok=user=='admin' and hmac.compare_digest(password,Path('/etc/chongxi-comment-denoise-api.token').read_text().strip())
  except Exception:ok=False
  if not ok:
   self.send_response(401);self.send_header('WWW-Authenticate','Basic realm="Chongxi dashboard", charset="UTF-8"');self.send_header('Content-Length','0');self.end_headers();return
  if self.path in ('/','/index.html'):
   body=(ROOT/'index.html').read_bytes();self.respond(200,body,'text/html; charset=utf-8');return
  if self.path=='/generator':
   self.respond(200,(ROOT/'generator.html').read_bytes(),'text/html; charset=utf-8');return
  if self.path=='/api/standard-questions':
   try:
    cfg=get_mysql_config(database='csv_labeling');cfg.update(cursorclass=pymysql.cursors.DictCursor,read_timeout=30,connect_timeout=8)
    with pymysql.connect(**cfg) as conn,conn.cursor() as cur:
     cur.execute("SELECT knowledge_base_code,knowledge_base,knowledge_type,standard_question,topics,source_count,original_questions FROM douyin_comment_question_routing_consolidated ORDER BY knowledge_base,knowledge_type,standard_question")
     rows=cur.fetchall()
     cur.execute('SELECT question_key,category,health_topic FROM dashboard_question_taxonomy')
     health_topics={x['question_key']:x for x in cur.fetchall()}
    statuses,status_ok=collection_status()
    with queue_db() as qdb: queued={x[0]:x[1] for x in qdb.execute('SELECT key,submitted FROM queued')}
    snapshot=json.loads(Path('/opt/chongxi-question-collection/deworming-snapshot.json').read_text())['questions']
    batch={(x['knowledge_base'],x['knowledge_type'],x['question']) for x in snapshot}
    for row in rows:
     sources=json.loads(row.pop('original_questions') or '[]')
     key=hashlib.sha256(json.dumps([row['knowledge_base_code'],row['knowledge_type'],row['standard_question']],ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
     row['key']=key
     assignment=health_topics.get(key) or {}
     row['health_category']=assignment.get('category','待确认')
     row['health_topic']=assignment.get('health_topic','待确认')
     eligible=[x for x in sources if not (x.get('row_review_required') or x.get('item_review_required'))]
     templates={x.get('template_code') for x in eligible}
     row['collectable']=bool(eligible) and len(templates)==1 and None not in templates
     status=statuses.get(key)
     row['collection_status']=('unknown' if not status_ok else (status.get('status') or status.get('state')) if status else ('submitted' if queued.get(key)==1 else 'queued' if key in queued else 'not_collected'))
     row['task_id']=status.get('task_id') if status else None
     row['review_required_count']=sum(bool(x.get('row_review_required') or x.get('item_review_required')) for x in sources)
     row['topics']=json.loads(row['topics']) if isinstance(row['topics'],str) else row['topics'] or []
     row['in_deworming_batch']=(row['knowledge_base_code'],row['knowledge_type'],row['standard_question']) in batch
    self.respond(200,json.dumps({'items':rows,'status_available':status_ok,'taxonomy':json.loads((ROOT/'health_taxonomy.json').read_text())},ensure_ascii=False,default=str).encode(),'application/json; charset=utf-8')
   except Exception as e:
    print('Standard questions load failed:',type(e).__name__,flush=True)
    self.respond(502,b'{"error":"Unable to load standard questions"}','application/json')
   return
  if self.path=='/api/collection-queue':
   with queue_db() as db: rows=[json.loads(x[0]) for x in db.execute('SELECT payload FROM queued WHERE submitted=0 ORDER BY rowid')]
   self.respond(200,json.dumps({'items':rows},ensure_ascii=False).encode(),'application/json; charset=utf-8');return
  if self.path=='/api/results':
   try:
    p=subprocess.run(['ssh','-T','-i',str(ROOT/'bridge_key'),'-o','BatchMode=yes','-o','ConnectTimeout=8','-o','StrictHostKeyChecking=yes','root@8.130.163.165'],capture_output=True,timeout=90,check=True)
    json.loads(p.stdout);self.respond(200,p.stdout,'application/json; charset=utf-8')
   except Exception:
    self.respond(502,b'{"error":"Unable to load collection results"}','application/json')
   return
  self.respond(404,b'Not found','text/plain')
 def do_POST(self):
  auth=self.headers.get('Authorization','')
  try:
   user,password=base64.b64decode(auth.removeprefix('Basic '),validate=True).decode().split(':',1)
   ok=user=='admin' and hmac.compare_digest(password,Path('/etc/chongxi-comment-denoise-api.token').read_text().strip())
  except Exception:ok=False
  if not ok:
   self.send_response(401);self.send_header('WWW-Authenticate','Basic realm="Chongxi dashboard", charset="UTF-8"');self.send_header('Content-Length','0');self.end_headers();return
  if self.path not in ('/api/generate','/api/collection-queue','/api/collection-start','/api/collection-remove'): self.respond(404,b'Not found','text/plain');return
  origin=self.headers.get('Origin','')
  if not origin or urlsplit(origin).netloc != self.headers.get('Host') or self.headers.get('Content-Type','').split(';')[0]!='application/json':
   self.respond(403,b'{"error":"Invalid request origin"}','application/json');return
  if self.path!='/api/generate':
   try:
    length=int(self.headers.get('Content-Length','0'))
    if length<1 or length>65536:raise ValueError('请求内容无效')
    data=json.loads(self.rfile.read(length));keys=data.get('keys',[])
    if not isinstance(keys,list) or len(keys)>100 or not all(isinstance(x,str) and len(x)==64 for x in keys):raise ValueError('请选择不超过100条问题')
    with QUEUE_LOCK:
     if self.path=='/api/collection-queue':
      if not keys:raise ValueError('请选择问题')
      statuses=bridge('status')['items']
      cfg=get_mysql_config(database='csv_labeling');cfg.update(cursorclass=pymysql.cursors.DictCursor,read_timeout=30)
      with pymysql.connect(**cfg) as conn,conn.cursor() as cur:
       cur.execute('SELECT knowledge_base_code,knowledge_type,standard_question,original_questions FROM douyin_comment_question_routing_consolidated');rows=cur.fetchall()
      candidates={}
      for row in rows:
       key=hashlib.sha256(json.dumps([row['knowledge_base_code'],row['knowledge_type'],row['standard_question']],ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
       if key not in keys:continue
       sources=json.loads(row['original_questions'] or '[]');eligible=[x for x in sources if not (x.get('row_review_required') or x.get('item_review_required'))];templates={x.get('template_code') for x in eligible}
       if not eligible or len(templates)!=1 or not next(iter(templates)):raise ValueError('部分问题缺少可用模板或需要复核')
       candidates[key]={'key':key,'knowledge_base':row['knowledge_base_code'],'knowledge_type':row['knowledge_type'],'question':row['standard_question'],'template_code':next(iter(templates)),'source_question_ids':sorted({x['question_id'] for x in eligible})}
      if set(keys)!=set(candidates) or any(k in statuses for k in keys):raise ValueError('部分问题已有采集记录或已不存在，请刷新')
      with queue_db() as db:
       db.executemany('INSERT OR IGNORE INTO queued(key,payload) VALUES (?,?)',[(k,json.dumps(candidates[k],ensure_ascii=False)) for k in keys])
      result={'ok':True,'count':len(keys)}
     elif self.path=='/api/collection-remove':
      with queue_db() as db: db.executemany('DELETE FROM queued WHERE key=? AND submitted=0',[(k,) for k in keys])
      result={'ok':True}
     else:
      with queue_db() as db: rows=db.execute('SELECT key,payload FROM queued WHERE submitted=0 ORDER BY rowid LIMIT 100').fetchall()
      if not rows:raise ValueError('待采集列表为空')
      result=bridge('start',{'questions':[json.loads(x[1]) for x in rows]})
      with queue_db() as db: db.executemany('UPDATE queued SET submitted=1 WHERE key=?',[(x[0],) for x in rows])
    self.respond(200,json.dumps(result,ensure_ascii=False).encode(),'application/json; charset=utf-8')
   except Exception as e:
    self.respond(400,json.dumps({'error':str(e) if isinstance(e,ValueError) else '操作失败，请稍后重试'},ensure_ascii=False).encode(),'application/json; charset=utf-8')
   return
  try:
   length=int(self.headers.get('Content-Length','0'))
   if length<1 or length>65536: raise ValueError('请求内容过大或为空')
   data=json.loads(self.rfile.read(length))
   if not isinstance(data,dict): raise ValueError('请求格式无效')
   topic=data.get('topic','');pet=data.get('pet','猫');stage=data.get('stage','全部阶段');scene=data.get('scene','');existing=data.get('existing','');libs=data.get('libraries');mode=data.get('mode','全部');limit=data.get('limit',10)
   if not all(isinstance(x,str) and len(x)<=10000 for x in (topic,pet,stage,scene,existing)) or pet not in ('猫','狗') or not isinstance(libs,list) or not all(isinstance(x,str) for x in libs) or type(limit) is not int: raise ValueError('输入格式无效')
   cfg=generator.config(topic,pet,stage,scene,libs,mode,limit,existing.splitlines())
  except (ValueError,TypeError,json.JSONDecodeError) as e:
   self.respond(400,json.dumps({'error':str(e)},ensure_ascii=False).encode(),'application/json; charset=utf-8');return
  if not GENERATION_LOCK.acquire(blocking=False): self.respond(429,b'{"error":"A generation is already running"}','application/json');return
  try:
   result=generator.validate(cfg,generator.call_model(generator.build_prompt(cfg)))
   self.respond(200,json.dumps(result,ensure_ascii=False).encode(),'application/json; charset=utf-8')
  except Exception as e:
   print('Generation failed:',type(e).__name__,flush=True)
   self.respond(502,json.dumps({'error':'模型调用或结果校验失败，请稍后重试并检查服务器日志。'},ensure_ascii=False).encode(),'application/json; charset=utf-8')
  finally: GENERATION_LOCK.release()
 def respond(self,status,body,ctype):
  self.send_response(status);self.send_header('Content-Type',ctype);self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.end_headers();self.wfile.write(body)
if __name__=='__main__':ThreadingHTTPServer(('127.0.0.1',18766),Handler).serve_forever()
