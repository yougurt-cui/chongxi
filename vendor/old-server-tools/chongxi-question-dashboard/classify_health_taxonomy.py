import concurrent.futures,hashlib,json,os,sys,time
from urllib.request import Request,urlopen
import pymysql
from dotenv import load_dotenv
sys.path.insert(0,'/home/admin/projects/chongxi');load_dotenv('/home/admin/projects/chongxi/.env')
from app_config import get_mysql_config
from pathlib import Path
root=Path('/opt/chongxi-question-dashboard');taxonomy=json.loads((root/'health_taxonomy.json').read_text());allowed={(a,b) for a,bs in taxonomy.items() for b in bs}
def key(r):return hashlib.sha256(json.dumps([r['knowledge_base_code'],r['knowledge_type'],r['standard_question']],ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
cfg=get_mysql_config(database='csv_labeling');cfg.update(cursorclass=pymysql.cursors.DictCursor,read_timeout=120)
with pymysql.connect(**cfg) as db,db.cursor() as c:
 c.execute('SELECT knowledge_base_code,knowledge_type,standard_question,topics FROM douyin_comment_question_routing_consolidated ORDER BY knowledge_base_code,knowledge_type,standard_question');rows=c.fetchall()

def classify(chunk):
 packet=[{'id':i,'问题':r['standard_question'],'原主题':r['topics']} for i,r in enumerate(chunk)]
 prompt='将每条标准问题归入给定分类，仅选最主要的一个二级主题及其所属大类。只能使用给定的类别和主题原文；无法合适归类时大类和主题均为“待确认”，不要强行归类。疾病管理只用于明确列出的疾病；同时出现多症状取问题重点。返回JSON对象 {"items":[{"id":0,"category":"预防与免疫","topic":"驱虫"}]}，每个输入id必须恰好出现一次。分类：'+json.dumps(taxonomy,ensure_ascii=False)+'\n问题数据：'+json.dumps(packet,ensure_ascii=False)
 body=json.dumps({'model':os.getenv('DEEPSEEK_MODEL','deepseek-flash'),'messages':[{'role':'user','content':prompt}],'response_format':{'type':'json_object'},'temperature':0},ensure_ascii=False).encode()
 for attempt in range(4):
  try:
   req=Request(os.getenv('DEEPSEEK_BASE_URL','https://api.deepseek.com').rstrip('/')+'/chat/completions',data=body,headers={'Content-Type':'application/json','Authorization':'Bearer '+os.environ['DEEPSEEK_API_KEY']})
   with urlopen(req,timeout=180) as response: items=json.loads(json.load(response)['choices'][0]['message']['content'])['items']
   mapping={x['id']:(x['category'],x['topic']) for x in items if type(x.get('id')) is int and (x.get('category'),x.get('topic')) in allowed|{('待确认','待确认')}}
   if len(items)!=len(chunk) or set(mapping)!=set(range(len(chunk))):raise ValueError('invalid classification')
   return [(key(r),*mapping[i]) for i,r in enumerate(chunk)]
  except Exception as e:
   if attempt==3:raise
   time.sleep(2)
chunks=[rows[i:i+20] for i in range(0,len(rows),20)];allrows=[]
with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
 for result in pool.map(classify,chunks):allrows.extend(result);print('processed',len(allrows),'/',len(rows),flush=True)
with pymysql.connect(**cfg) as db,db.cursor() as c:
 c.execute('''CREATE TABLE IF NOT EXISTS dashboard_question_taxonomy (question_key CHAR(64) PRIMARY KEY, category VARCHAR(100) NOT NULL, health_topic VARCHAR(100) NOT NULL, source VARCHAR(30) NOT NULL, updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP) CHARACTER SET utf8mb4''')
 c.executemany("INSERT INTO dashboard_question_taxonomy (question_key,category,health_topic,source) VALUES (%s,%s,%s,'model_taxonomy_v1') ON DUPLICATE KEY UPDATE category=VALUES(category), health_topic=VALUES(health_topic), source=VALUES(source)",allrows);db.commit()
print('complete',len(allrows),'unclassified',sum(a=='待确认' for _,a,_ in allrows),flush=True)
