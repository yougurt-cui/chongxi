#!/usr/bin/env python3
"""Check old/new mini-program routes and summarize old-server traffic."""
import collections, datetime, email.message, gzip, json, os, re, smtplib, ssl, sys, tempfile, urllib.request
from pathlib import Path
from urllib.parse import urlsplit

STATE=Path('/var/lib/chongxi-legacy-monitor/state.json')
RECIPIENT=os.environ.get('MONITOR_EMAIL_TO','cuixufen@chongxiit.cn')
PAT=re.compile(r'\[([^]]+)\] "(\S+) ([^ ]+) [^\"]+" (\d+)')

def traffic():
 now=datetime.datetime.now(datetime.timezone.utc); cutoff=now-datetime.timedelta(hours=24); counts=collections.Counter(); statuses=collections.Counter()
 for path in sorted(Path('/var/log/nginx').glob('access.log*')):
  if not path.is_file() or not (path.name=='access.log' or path.suffix=='.gz' or re.fullmatch(r'access\.log-\d+',path.name)): continue
  if now.timestamp()-path.stat().st_mtime>172800:continue
  opener=gzip.open if path.suffix=='.gz' else open
  with opener(path,'rt',encoding='utf-8',errors='replace') as f:
   for line in f:
    m=PAT.search(line)
    if not m:continue
    try:at=datetime.datetime.strptime(m.group(1),'%d/%b/%Y:%H:%M:%S %z')
    except ValueError:continue
    if at<cutoff or at>now:continue
    p=urlsplit(m.group(3)).path
    if not p.startswith('/api/miniprogram/'):continue
    parts=p.strip('/').split('/'); counts['/'+ '/'.join(parts[:3])]+=1; statuses[m.group(4)]+=1
 return dict(counts.most_common()),dict(statuses)

def probe(ip):
 # --resolve tests a specific ingress while retaining hostname and TLS verification.
 import subprocess
 url='https://chongxi.cloud/api/miniprogram/moments?limit=1&sort=latest'
 p=subprocess.run(['curl','-sS','--max-time','20','--resolve','chongxi.cloud:443:'+ip,'-w','\n%{http_code}',url],capture_output=True,text=True,timeout=25)
 if p.returncode:raise RuntimeError('network_or_tls_error')
 body,code=p.stdout.rsplit('\n',1)
 if code!='200' or not json.loads(body).get('ok'):raise RuntimeError('http_or_response_error:'+code)
 return 'ok'

def send(subject,body):
 webhook=os.environ.get('MONITOR_WECOM_WEBHOOK','').strip()
 if webhook:
  if not webhook.startswith('https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key='):
   raise RuntimeError('企业微信机器人地址格式无效')
  payload=json.dumps({'msgtype':'text','text':{'content':subject+'\n'+body}},ensure_ascii=False).encode('utf-8')
  req=urllib.request.Request(webhook,data=payload,headers={'Content-Type':'application/json'},method='POST')
  try:
   with urllib.request.urlopen(req,timeout=20) as response: result=json.load(response)
  except Exception:
   raise RuntimeError('企业微信机器人请求失败') from None
  if result.get('errcode')!=0:raise RuntimeError('企业微信发送失败，错误码 '+str(result.get('errcode')))
  return '企业微信'
 host=os.environ.get('MONITOR_SMTP_HOST','');sender=os.environ.get('MONITOR_SMTP_FROM','');user=os.environ.get('MONITOR_SMTP_USER','');password=os.environ.get('MONITOR_SMTP_PASSWORD','')
 if not host or not sender or not user or not password:raise RuntimeError('SMTP未配置，邮件未发送')
 port=int(os.environ.get('MONITOR_SMTP_PORT','465'));mode=os.environ.get('MONITOR_SMTP_TLS','ssl');msg=email.message.EmailMessage();msg['From']=sender;msg['To']=RECIPIENT;msg['Subject']=subject;msg.set_content(body)
 if mode=='ssl':
  with smtplib.SMTP_SSL(host,port,timeout=20,context=ssl.create_default_context()) as conn:conn.login(user,password);conn.send_message(msg)
 elif mode=='starttls':
  with smtplib.SMTP(host,port,timeout=20) as conn:conn.starttls(context=ssl.create_default_context());conn.login(user,password);conn.send_message(msg)
 else:raise RuntimeError('SMTP TLS模式无效')
 return '邮件'

def main():
 STATE.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
 try:state=json.loads(STATE.read_text())
 except (FileNotFoundError,ValueError):state={}
 checks={}
 for name,ip in [('old','8.130.170.148'),('new','8.130.163.165')]:
  try:checks[name]=probe(ip)
  except Exception as exc:checks[name]=str(exc)[:100]
 counts,statuses=traffic();now=datetime.datetime.now().astimezone();bad=any(v!='ok' for v in checks.values());state['failures']=state.get('failures',0)+1 if bad else 0
 alert=state['failures']>=2;previous=state.get('alert_sent',False);daily=now.hour>=9 and state.get('daily_sent')!=now.strftime('%Y-%m-%d')
 summary='时间：'+now.strftime('%F %T %z')+'\n旧入口：'+checks['old']+'\n新入口：'+checks['new']+'\n最近24小时旧服务器小程序 API 请求：'+str(sum(counts.values()))+'\n按路径分类：\n'+('\n'.join(k+'：'+str(v) for k,v in counts.items()) or '无')+'\nHTTP 状态：'+json.dumps(statuses,ensure_ascii=False)+'\n统计为请求数，不等于服务数或用户数。\n'
 print(summary,flush=True)
 notice='异常' if alert and not previous else '恢复' if not bad and previous else '日报' if daily else None
 if notice:
  try:
   channel=send('[宠析监控] 旧服务器入口'+notice,summary)
   if notice=='异常':state['alert_sent']=True
   elif notice=='恢复':state['alert_sent']=False
   elif notice=='日报':state['daily_sent']=now.strftime('%Y-%m-%d')
   print(channel+'发送成功',flush=True)
  except Exception as exc:print('通知发送失败：'+str(exc)[:200],file=sys.stderr,flush=True)
 state['checks']=checks;state['updated_at']=now.isoformat()
 fd,tmp=tempfile.mkstemp(dir=str(STATE.parent),prefix='.state-');os.fchmod(fd,0o600)
 with os.fdopen(fd,'w') as f:json.dump(state,f,ensure_ascii=False)
 os.replace(tmp,STATE)
if __name__=='__main__':main()
