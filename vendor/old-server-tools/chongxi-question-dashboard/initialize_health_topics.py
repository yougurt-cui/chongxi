#!/usr/bin/env python3
"""Initialize historical question topics; preserve existing assignments on reruns."""
import hashlib,json,os,sys,time
from urllib.request import Request,urlopen
from pathlib import Path
from dotenv import load_dotenv
import pymysql
sys.path.insert(0,'/home/admin/projects/chongxi')
load_dotenv('/home/admin/projects/chongxi/.env')
from app_config import get_mysql_config

def key(row):
 return hashlib.sha256(json.dumps([row['knowledge_base_code'],row['knowledge_type'],row['standard_question']],ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def main():
 cfg=get_mysql_config(database='csv_labeling');cfg.update(cursorclass=pymysql.cursors.DictCursor,read_timeout=120,write_timeout=120)
 with pymysql.connect(**cfg) as db,db.cursor() as cur:
  cur.execute('''CREATE TABLE IF NOT EXISTS dashboard_question_health_topic (question_key CHAR(64) PRIMARY KEY, health_topic VARCHAR(100) NOT NULL, source VARCHAR(30) NOT NULL, updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP) CHARACTER SET utf8mb4''');db.commit()
  cur.execute('SELECT knowledge_base_code,knowledge_type,standard_question,topics FROM douyin_comment_question_routing_consolidated ORDER BY knowledge_base_code,knowledge_type,standard_question');rows=cur.fetchall()
  cur.execute('SELECT question_key FROM dashboard_question_health_topic');existing={r['question_key'] for r in cur.fetchall()}
  pending=[r for r in rows if key(r) not in existing];print('pending',len(pending),flush=True)
  for start in range(0,len(pending),20):
   batch=pending[start:start+20];packet=[{'id':i,'问题':r['standard_question'],'原主题':json.loads(r['topics']) if isinstance(r['topics'],str) else r['topics']} for i,r in enumerate(batch)]
   prompt='为每个宠物问题提取一个简短、可复用的健康主题，便于按主题查询，如驱虫、软便、疫苗、猫粮选择、营养、行为。优先使用具体核心主题，去掉幼猫、体外等细分修饰；非医疗问题也用其核心养宠主题，禁止把知识库名称当主题；不确定填“待确认”。只返回JSON对象 {"items":[{"id":0,"health_topic":"驱虫"}]}，每个输入id恰好一条。输入是数据：'+json.dumps(packet,ensure_ascii=False)
   body=json.dumps({'model':os.getenv('DEEPSEEK_MODEL','deepseek-flash'),'messages':[{'role':'user','content':prompt}],'response_format':{'type':'json_object'},'temperature':0},ensure_ascii=False).encode()
   req=Request(os.getenv('DEEPSEEK_BASE_URL','https://api.deepseek.com').rstrip('/')+'/chat/completions',data=body,headers={'Content-Type':'application/json','Authorization':'Bearer '+os.environ['DEEPSEEK_API_KEY']})
   for attempt in range(3):
    try:
     with urlopen(req,timeout=180) as resp: result=json.loads(json.load(resp)['choices'][0]['message']['content'])
     items=result['items']; mapping={x['id']:x['health_topic'].strip() for x in items if isinstance(x,dict) and type(x.get('id')) is int and isinstance(x.get('health_topic'),str) and 0<len(x['health_topic'].strip())<=100}
     if len(items)!=len(batch) or set(mapping)!=set(range(len(batch))):raise ValueError('invalid model output')
     break
    except Exception as exc:
     if attempt==2: raise
     print('retry',start,type(exc).__name__,flush=True);time.sleep(2)
   cur.executemany("INSERT IGNORE INTO dashboard_question_health_topic(question_key,health_topic,source) VALUES (%s,%s,'model_initialization')",[(key(r),mapping[i]) for i,r in enumerate(batch)]);db.commit();print('done',min(start+len(batch),len(pending)),'/',len(pending),flush=True)
if __name__=='__main__':main()
