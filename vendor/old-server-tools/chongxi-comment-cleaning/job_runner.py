#!/usr/bin/env python3
"""Run the existing association + denoise pipeline and persist progress."""
import json,os,subprocess,sys,time
from pathlib import Path

STATE=Path('/var/lib/chongxi-comment-denoise-api')
ROOT=Path('/opt/chongxi-comment-cleaning')
def write(path,data):
 tmp=path.with_suffix('.tmp'); tmp.write_text(json.dumps(data,ensure_ascii=False),encoding='utf-8');os.chmod(tmp,0o600);os.replace(tmp,path)
def main():
 ident=sys.argv[1];path=STATE/(ident+'.json');data=json.loads(path.read_text());data.update(status='running',pid=os.getpid(),started_at=int(time.time()));write(path,data)
 try:
  with (STATE/(ident+'.log')).open('a',encoding='utf-8') as log:
   child=subprocess.Popen(['/home/admin/projects/chongxi/.venv/bin/python',str(ROOT/'run_pipeline.py'),'--snapshot',str(ROOT/'search_terms.json')],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1)
   for line in child.stdout:
    log.write(line);log.flush()
    try:
     progress=json.loads(line)
     if isinstance(progress,dict):data['progress']=progress;write(path,data)
    except json.JSONDecodeError:pass
   code=child.wait()
  data.update(status='succeeded' if code==0 else 'failed',exit_code=code,finished_at=int(time.time()))
 except Exception as e:
  data.update(status='failed',error_type=type(e).__name__,finished_at=int(time.time()))
 write(path,data)
if __name__=='__main__':main()
