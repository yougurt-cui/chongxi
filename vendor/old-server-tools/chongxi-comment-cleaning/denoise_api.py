#!/usr/bin/env python3
"""Authenticated loopback-only API for comment denoising and associations."""
import fcntl,hashlib,hmac,json,logging,os,re,subprocess,sys,time,uuid
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs,urlsplit
sys.path.insert(0,'/home/admin/projects/chongxi')
import pymysql
from app_config import get_mysql_config

ROOT=Path('/opt/chongxi-comment-cleaning')
STATE=Path('/var/lib/chongxi-comment-denoise-api')
TOKEN=Path('/etc/chongxi-comment-denoise-api.token')
ID=re.compile(r'^[a-f0-9]{32}$')

def alive(pid):
 try:os.kill(int(pid),0);return True
 except (OSError,ValueError,TypeError):return False

def conn():
 cfg=get_mysql_config(database='csv_labeling');cfg.update(cursorclass=pymysql.cursors.DictCursor,connect_timeout=5,read_timeout=60,write_timeout=60)
 return pymysql.connect(**cfg)

def snapshot_info():
 path=ROOT/'search_terms.json'
 if not path.is_file():return {'available':False}
 s=path.stat();return {'available':True,'modified_at_unix':int(s.st_mtime),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'refresh':'manual'}

def create_job(kind="denoise",params=None):
 with (STATE/'lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX)
  for path in STATE.glob('*.json'):
   try:old=json.loads(path.read_text())
   except (ValueError,OSError):continue
   if old.get('status') in ('queued','running'):
    if alive(old.get('pid')) or (old.get('status')=='queued' and time.time()-old.get('created_at',0)<15):return None
    old.update(status='failed',error_type='worker_stopped',finished_at=int(time.time()));path.write_text(json.dumps(old),encoding='utf-8')
  ident=uuid.uuid4().hex;path=STATE/(ident+'.json')
  path.write_text(json.dumps({'job_id':ident,'kind':kind,'params':params,'status':'queued','created_at':int(time.time()),'snapshot':snapshot_info()}),encoding='utf-8');os.chmod(path,0o600)
  runner='typed_job.py' if kind=='extract' else 'job_runner.py'
  subprocess.Popen([sys.executable,str(ROOT/runner),ident],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
  return ident

class Handler(BaseHTTPRequestHandler):
 server_version='ChongxiDenoise/1.0'
 def log_message(self,fmt,*args):logging.info('%s %s',self.address_string(),fmt%args)
 def send(self,status,obj):
  body=json.dumps(obj,ensure_ascii=False,default=str).encode();self.send_response(status);self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(body)
 def authorized(self):
  token=TOKEN.read_text().strip(); auth=self.headers.get('Authorization','')
  return bool(token) and hmac.compare_digest(auth,'Bearer '+token)
 def do_GET(self):self.handle_request('GET')
 def do_POST(self):self.handle_request('POST')
 def handle_request(self,method):
  try:
   if not self.authorized():return self.send(401,{'error':'unauthorized'})
   path=urlsplit(self.path).path;qs=parse_qs(urlsplit(self.path).query)
   base='/api/comment-denoise'
   if method=='GET' and path==base+'/snapshot':return self.send(200,snapshot_info())
   if method=='POST' and path==base+'/runs':
    length=int(self.headers.get('Content-Length','0'))
    if length>1024:return self.send(413,{'error':'body too large'})
    if length:
     body=json.loads(self.rfile.read(length))
     if body!={}:return self.send(400,{'error':'body must be an empty JSON object'})
    if not snapshot_info()['available']:return self.send(503,{'error':'snapshot unavailable'})
    ident=create_job()
    return self.send(202,{'job_id':ident,'status':'queued','snapshot':snapshot_info()}) if ident else self.send(409,{'error':'a job is already running'})
   prefix=base+'/runs/'
   if method=='GET' and path.startswith(prefix):
    ident=path[len(prefix):]
    if not ID.fullmatch(ident):return self.send(400,{'error':'invalid job id'})
    file=STATE/(ident+'.json')
    if not file.is_file():return self.send(404,{'error':'job not found'})
    data=json.loads(file.read_text())
    if data.get('status')=='running' and not alive(data.get('pid')):data.update(status='failed',error_type='worker_stopped')
    return self.send(200,data)
   extract='/api/comment-extract'
   if method=='POST' and path==extract+'/runs':
    length=int(self.headers.get('Content-Length','0'))
    if length<0 or length>4096:return self.send(413,{'error':'invalid body size'})
    body=json.loads(self.rfile.read(length)) if length else {}
    if not isinstance(body,dict) or set(body)-{'search_keyword','limit','skip_existing','dry_run'}:raise ValueError('unsupported JSON parameter')
    keyword=body.get('search_keyword','');limit=body.get('limit',10);skip=body.get('skip_existing',True);dry=body.get('dry_run',False)
    if not isinstance(keyword,str) or len(keyword)>255 or type(limit) is not int or not 1<=limit<=100 or type(skip) is not bool or type(dry) is not bool:raise ValueError('invalid extraction parameters')
    params={'search_keyword':keyword,'limit':limit,'skip_existing':skip,'dry_run':dry}
    ident=create_job('extract',params)
    return self.send(202,{'job_id':ident,'status':'queued','params':params}) if ident else self.send(409,{'error':'a job is already running'})
   prefix=extract+'/runs/'
   if method=='GET' and path.startswith(prefix):
    ident=path[len(prefix):]
    if not ID.fullmatch(ident):raise ValueError('invalid job id')
    file=STATE/(ident+'.json')
    if not file.is_file():return self.send(404,{'error':'job not found'})
    data=json.loads(file.read_text())
    if data.get('kind')!='extract':return self.send(404,{'error':'job not found'})
    if data.get('status')=='running' and not alive(data.get('pid')):data.update(status='failed',error_type='worker_stopped')
    return self.send(200,data)
   if method=='GET' and path==extract+'/results':return self.extract_results(qs)
   if method=='GET' and path==extract+'/errors':return self.extract_errors(qs)
   if method=='GET' and path==base+'/comments':return self.comments(qs)
   return self.send(404,{'error':'not found'})
  except (ValueError,TypeError,json.JSONDecodeError) as exc:return self.send(400,{'error':'invalid request','detail':str(exc)})
  except Exception:
   logging.exception('request failed');return self.send(500,{'error':'internal error'})
 def extract_params(self,qs):
  if set(qs)-{'run_id','limit','offset'} or any(len(v)!=1 for v in qs.values()):raise ValueError('unsupported or repeated parameter')
  run=qs.get('run_id',[''])[0];limit=int(qs.get('limit',['20'])[0]);offset=int(qs.get('offset',['0'])[0])
  if not ID.fullmatch(run) or not 1<=limit<=100 or not 0<=offset<=100000:raise ValueError('invalid filter')
  return run,limit,offset
 def extract_results(self,qs):
  run,limit,offset=self.extract_params(qs)
  with conn() as db,db.cursor() as cur:
   cur.execute('SELECT comment_external_id,record_no,search_keyword,comment_snapshot,source_questions,comment_type,question_text,experience_quote,classification_reason,`object`,phenomenon,scenario,observation,cause,action,outcome,model,created_at FROM douyin_comment_typed_extraction WHERE run_id=%s ORDER BY comment_external_id,record_no LIMIT %s OFFSET %s',(run,limit,offset))
   rows=cur.fetchall()
   for row in rows:
    for key in ('source_questions','question_text','object','phenomenon','scenario','observation','cause','action','outcome'):
     if isinstance(row[key],str):row[key]=json.loads(row[key])
   return self.send(200,{'run_id':run,'items':rows,'limit':limit,'offset':offset})
 def extract_errors(self,qs):
  run,limit,offset=self.extract_params(qs)
  with conn() as db,db.cursor() as cur:
   cur.execute('SELECT comment_external_id,error_type,error_message,updated_at FROM douyin_comment_typed_extraction_errors WHERE run_id=%s ORDER BY comment_external_id LIMIT %s OFFSET %s',(run,limit,offset))
   return self.send(200,{'run_id':run,'items':cur.fetchall(),'limit':limit,'offset':offset})
 def comments(self,qs):
  allowed={'search_keyword','status','limit','offset'}
  if set(qs)-allowed or any(len(v)!=1 for v in qs.values()):raise ValueError('unsupported or repeated parameter')
  keyword=qs.get('search_keyword',[''])[0];status=qs.get('status',[''])[0];limit=int(qs.get('limit',['20'])[0]);offset=int(qs.get('offset',['0'])[0])
  if len(keyword)>255 or status not in ('','keep','review','drop') or not 1<=limit<=100 or not 0<=offset<=100000:raise ValueError('invalid filter')
  where=['EXISTS (SELECT 1 FROM douyin_comment_search_term_map m WHERE m.comment_external_id=c.external_id)'];args=[]
  if keyword:where.append('c.search_keyword=%s');args.append(keyword)
  if status:where.append('d.noise_status=%s');args.append(status)
  with conn() as db,db.cursor() as cur:
   cur.execute('''SELECT c.external_id,c.search_keyword,c.comment_text,d.clean_text,d.noise_status,d.noise_reason,d.duplicate_of_external_id,d.processed_at
    FROM douyin_raw_comments c JOIN douyin_comment_denoise d ON d.comment_external_id=c.external_id WHERE '''+' AND '.join(where)+' ORDER BY c.external_id LIMIT %s OFFSET %s',(*args,limit,offset))
   rows=cur.fetchall()
   if rows:
    byid={r['external_id']:r for r in rows}
    for r in rows:r['associations']=[]
    marks=','.join(['%s']*len(rows))
    cur.execute('''SELECT m.comment_external_id,s.topic_key,s.position_no,s.search_term,s.source_questions
     FROM douyin_comment_search_term_map m JOIN douyin_search_term_snapshot s USING(topic_key,position_no)
     WHERE m.comment_external_id IN ('''+marks+') ORDER BY s.topic_key,s.position_no',list(byid))
    for x in cur.fetchall():
     value=x['source_questions'];x['source_questions']=json.loads(value) if isinstance(value,str) else value
     byid[x.pop('comment_external_id')]['associations'].append(x)
   return self.send(200,{'items':rows,'limit':limit,'offset':offset,'snapshot':snapshot_info()})

if __name__=='__main__':
 logging.basicConfig(level=logging.INFO);os.umask(0o077);STATE.mkdir(mode=0o700,parents=True,exist_ok=True)
 ThreadingHTTPServer(('127.0.0.1',18765),Handler).serve_forever()
