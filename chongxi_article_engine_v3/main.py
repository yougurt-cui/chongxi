import argparse,csv,json,re,os
from pathlib import Path
from collections import defaultdict,Counter
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from issues import catalog,match,scoped,dedup_topics,cached
ROOT=Path(__file__).resolve().parent
JSON_FIELDS={'source_questions','object','phenomenon','scenario','observation','cause','action','outcome','question_text'}
def read(p):
    if p.suffix=='.jsonl': rows=[json.loads(x) for x in p.read_text(encoding='utf-8-sig').splitlines() if x.strip()]
    elif p.suffix=='.json': rows=json.loads(p.read_text(encoding='utf-8-sig'))
    else:
        with p.open(encoding='utf-8-sig',newline='') as f: rows=list(csv.DictReader(f,delimiter='\t' if p.suffix=='.tsv' else ','))
    for r in rows:
        for k in JSON_FIELDS & r.keys():
            v=r[k]
            if isinstance(v,str) and v.strip().startswith(('[','{')):
                try:r[k]=json.loads(v)
                except ValueError:raise ValueError(f'非法JSON字段 {k}: {v[:80]}')
    return rows

def save(p,v):p.write_text(json.dumps(v,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
def arr(x):return x if isinstance(x,list) else []
def norm(x):return re.sub(r'\s+','',str(x or '')).casefold()
def aggregate(terms,rows,theme,category=None):
    selected=[t for t in terms if t.get('health_topic')==theme and (not category or t.get('category')==category)]
    keys=defaultdict(list)
    for t in selected:keys[norm(t['search_term'])].append(t)
    allkeys=defaultdict(set)
    for t in terms:allkeys[norm(t['search_term'])].add((t.get('health_topic'),t.get('category')))
    groups=defaultdict(list); unmatched=[]; ambiguous=[]
    for r in rows:
        k=norm(r.get('search_keyword'))
        if k not in keys:
            if k not in allkeys:unmatched.append(r.get('comment_external_id'))
            continue
        if len(allkeys[k])>1:ambiguous.append(r.get('comment_external_id'));continue
        cid=r.get('comment_external_id')
        if not cid:raise ValueError('缺少 comment_external_id')
        groups[str(cid)].append(r)
    out=[]
    for cid,rr in groups.items():
        # 每个 record_no 保留最新提取，跨检索词重复不增加评论数
        latest={}
        run=max(rr,key=lambda x:(str(x.get('created_at','')),str(x.get('run_id','')))).get('run_id')
        for r in sorted((r for r in rr if r.get('run_id')==run),key=lambda x:str(x.get('created_at',''))):
            latest[str(r.get('record_no'))]=r
        out.append({'id':cid,'keywords':sorted({r['search_keyword'] for r in rr}),'candidate_questions':sorted({q for r in rr for q in arr(r.get('source_questions')) if isinstance(q,str)}|{q for r in rr for t in keys[norm(r['search_keyword'])] for q in arr(t.get('source_questions')) if isinstance(q,str)}),'records':list(latest.values())})
    return selected,out,{'unmatched_comment_ids':sorted(set(filter(None,unmatched))),'ambiguous_comment_ids':sorted(set(filter(None,ambiguous))),'matched_rows':sum(map(len,groups.values())),'unique_comments':len(out)}

def make_llm():
    from dotenv import load_dotenv
    from openai import OpenAI
    load_dotenv(ROOT/'.env'); client=OpenAI(api_key=os.environ['LLM_API_KEY'],base_url=os.getenv('LLM_BASE_URL','https://api.openai.com/v1'),timeout=90,max_retries=2)
    def call(stage,payload):
        res=client.chat.completions.create(model=os.environ['LLM_MODEL'],messages=[{'role':'system','content':(ROOT/'prompts'/f'{stage}.txt').read_text()},{'role':'user','content':json.dumps(payload,ensure_ascii=False,default=str)}],response_format={'type':'json_object'})
        return json.loads(res.choices[0].message.content)
    return call

def demo_normalize(batch):
    result=[]
    for c in batch:
        for r in c['records']:
            for a in arr(r.get('action')):
                if r.get('comment_type')=='用户经验' and a.get('status')=='performed' and a.get('name')=='驱虫' and a.get('frequency'):
                    result.append({'comment_id':c['id'],'record_no':str(r['record_no']),'action_id':a.get('action_id'),'evidence_type':'用户经验','dimensions':{'频率':{'三个月一次':'每3个月一次','每月一次':'每1个月一次'}.get(a['frequency'],a['frequency']),'生活环境':'不外出' if any(s.get('text')=='不外出' for s in arr(r.get('scenario'))) else None,'驱虫类型':None},'quotes':{'频率':a['quote'],'生活环境':'我家的不外出' if '我家的不外出' in r['comment_snapshot'] else None}})
    return result

def validate(items,batch,dimensions):
    lookup={(c['id'],str(r['record_no'])):r for c in batch for r in c['records']}; out=[]
    for x in items:
        r=lookup.get((str(x.get('comment_id')),str(x.get('record_no'))))
        if r is None:raise ValueError('未知证据ID')
        if x.get('evidence_type')!=r.get('comment_type'):raise ValueError('意图不得改写')
        if x.get('action_id') is not None and not any(a.get('action_id')==x['action_id'] for a in arr(r.get('action'))):raise ValueError('未知措施ID')
        d={}; quotes={}
        for k,v in x.get('dimensions',{}).items():
            if k not in dimensions:raise ValueError('未知统计维度')
            q=x.get('quotes',{}).get(k)
            if v is not None and isinstance(v,str) and isinstance(q,str) and q and q in r.get('comment_snapshot',''):
                d[k]=v;quotes[k]=q
            else:d[k]=None
        out.append({**x,'comment_id':str(x['comment_id']),'record_no':str(x['record_no']),'dimensions':d,'quotes':quotes,'original_text':r['comment_snapshot']})
    covered={(x['comment_id'],x['record_no']) for x in out}
    for key,r in lookup.items():
        if key not in covered:
            out.append({'comment_id':key[0],'record_no':key[1],'action_id':None,'evidence_type':r.get('comment_type'),'dimensions':{},'quotes':{},'original_text':r['comment_snapshot']})
    return out

def statistics(items,plans):
    result=[]
    for p in plans:
        dims=p['dimensions']; eligible=[x for x in items if x['evidence_type'] in p['intents']]; all_ids={x['comment_id'] for x in eligible}; groups=defaultdict(set)
        for x in eligible:
            values=tuple(x['dimensions'].get(k) for k in dims)
            if all(v is not None for v in values):groups[values].add(x['comment_id'])
        known=set().union(*groups.values()) if groups else set(); counts=[]
        for v,ids in sorted(groups.items()):
            counts.append({'values':dict(zip(dims,v)),'count':len(ids),'denominator':len(known),'percent':round(100*len(ids)/len(known),2),'comment_ids':sorted(ids)})
        result.append({'id':p['id'],'name':p['name'],'dimensions':dims,'eligible_count':len(all_ids),'known_count':len(known),'missing_count':len(all_ids-known),'multi_label':sum(len(s) for s in groups.values())>len(known),'groups':counts,'unit':'去重评论ID；多标签可能超过100%'})
    return result

def main():
    p=argparse.ArgumentParser();p.add_argument('--theme',default='日常驱虫');p.add_argument('--category');p.add_argument('--data-dir',type=Path,default=ROOT/'data');p.add_argument('--output-dir',type=Path,default=ROOT/'output');p.add_argument('--demo',action='store_true');p.add_argument('--source',choices=['files','servers'],default='files');p.add_argument('--new-host',default='chongxi');p.add_argument('--old-host',default='chongxi-old');p.add_argument('--audit-only',action='store_true');p.add_argument('--summarize-fields',action='store_true');p.add_argument('--batch-size',type=int,default=20);p.add_argument('--min-samples',type=int,default=10);p.add_argument('--cache-dir',type=Path,default=ROOT/'.cache');a=p.parse_args()
    if a.batch_size<1 or a.min_samples<1:p.error('参数须大于0')
    if a.demo and (a.source!='files' or a.data_dir.resolve()!=(ROOT/'data').resolve()):p.error('demo仅支持内置样例')
    if not a.demo and a.source=='files' and a.data_dir.resolve()==(ROOT/'data').resolve():p.error('正式运行请指定真实数据导出目录')
    def load(name):
        for ext in ['jsonl','json','csv','tsv']:
            f=a.data_dir/(name+'.'+ext)
            if f.exists():return read(f)
        raise FileNotFoundError(name)
    if a.source=='servers':
        from server_data import load_server_data
        term_rows,comment_rows=load_server_data(a.theme,a.category,a.new_host,a.old_host)
    else:term_rows,comment_rows=load('experience_search_term'),load('douyin_comment_typed_extraction')
    terms,comments,audit=aggregate(term_rows,comment_rows,a.theme,a.category);o=a.output_dir;o.mkdir(parents=True,exist_ok=True)
    save(o/'01_join_audit.json',audit);save(o/'02_theme_dataset.json',comments)
    if a.summarize_fields:
        from field_summary import summarize
        from field_clusters import cluster_summary, make_cluster_caller
        def field_progress(stage,done=None,total=None):
            tmp=o/'progress.tmp';save(tmp,{'stage':stage,'done':done,'total':total});tmp.replace(o/'progress.json')
        field_progress('正在整理字段内容')
        summary=summarize(comments,include_ids=True)
        result=cluster_summary(summary,make_cluster_caller(),a.cache_dir/'field_clusters',field_progress)
        save(o/'field_summary.json',result)
        print('已完成 %s 条评论的字段聚类' % len(comments));return
    if a.audit_only:
        print('关联检查：%s 条匹配记录，%s 条去重评论，%s 条歧义评论' % (audit['matched_rows'],audit['unique_comments'],len(audit['ambiguous_comment_ids'])));return
    if not comments:print('无匹配数据，请检查检索词关联');return
    call=None if a.demo else make_llm()
    a.cache_dir.mkdir(parents=True,exist_ok=True)
    invoke=(lambda stage,payload:cached(call,stage,payload,a.cache_dir)) if call else None
    def progress(stage,done=None,total=None):
        tmp=o/'progress.tmp';save(tmp,{'stage':stage,'done':done,'total':total});tmp.replace(o/'progress.json')
    progress('正在整理核心议题')
    issues=catalog(terms,comments,invoke);save(o/'03_core_issues.json',issues)
    progress('正在匹配评论证据',0,len(comments))
    mappings=[]
    if call:
        with ThreadPoolExecutor(max_workers=4) as pool:
            remaining=iter(comments)
            pending={pool.submit(match,c,issues,call,a.cache_dir) for c in [next(remaining,None) for _ in range(4)] if c is not None}
            n=0
            while pending:
                done,pending=wait(pending,return_when=FIRST_COMPLETED)
                for future in done:
                    mappings.extend(future.result());n+=1
                    progress('正在匹配评论证据',n,len(comments))
                    c=next(remaining,None)
                    if c is not None:pending.add(pool.submit(match,c,issues,call,a.cache_dir))
    else:
        for n,c in enumerate(comments,1):
            mappings.extend(match(c,issues,call,a.cache_dir));progress('正在匹配评论证据',n,len(comments))
    save(o/'04_evidence_mapping.json',mappings);save(o/'04_new_issues.json',[m for m in mappings if m['match_type']=='new'])
    plans=[];items=[];s=[];topics=[]
    for issue in issues:
        progress('正在统计议题并生成选题',len(plans),len(issues))
        subset=scoped(comments,mappings,issue['id'])
        if not subset:continue
        plan={'dimensions':['频率','生活环境','驱虫类型'],'plans':[{'id':'S1','name':'驱虫频率分布','dimensions':['频率'],'intents':['用户经验']},{'id':'S2','name':'环境与频率','dimensions':['生活环境','频率'],'intents':['用户经验']},{'id':'S3','name':'驱虫类型与频率','dimensions':['驱虫类型','频率'],'intents':['用户经验']}]} if a.demo else invoke('plan',{'theme':a.theme,'issue':issue,'terms':terms,'samples':subset[:30]})
        seen=set()
        for st in plan['plans']:
            if not st['dimensions'] or not set(st['dimensions'])<=set(plan['dimensions']) or st['id'] in seen:raise ValueError('非法统计配置')
            seen.add(st['id']);st['id']=issue['id']+'_'+st['id']
        plans.append({'issue_id':issue['id'],**plan});local=[]
        for i in range(0,len(subset),a.batch_size):
            b=subset[i:i+a.batch_size];raw=demo_normalize(b) if a.demo else invoke('normalize',{'issue':issue,'plan':plan,'comments':b})['items'];local.extend(validate(raw,b,plan['dimensions']))
        for x in local:x['issue_id']=issue['id']
        items.extend(local);ss=statistics(local,plan['plans'])
        for st in ss:st['issue_id']=issue['id']
        s.extend(ss);eligible=[x for x in ss if x['known_count']>=a.min_samples]
        if eligible:
            candidates=[{'title':'室内猫驱虫频率：一条经验能说明什么？','stat_ids':[eligible[0]['id']],'knowledge_questions':['猫咪驱虫频率如何确定？']}] if a.demo else invoke('topics',{'theme':a.theme,'issue':issue,'statistics':eligible})['topics']
            allowed={x['id'] for x in eligible}
            topics.extend({**t,'issue_id':issue['id']} for t in candidates if t.get('stat_ids') and set(t['stat_ids'])<=allowed)
    save(o/'03_plan.json',plans);save(o/'04_evidence.json',items)
    summary={'comment_count':len(comments),'intent_counts':dict(Counter(t for c in comments for t in set(r.get('comment_type','未知') for r in c['records']))),'statistics':s};save(o/'05_statistics.json',summary)
    sm={x['id']:x for x in s};save(o/'06_topics_candidates.json',topics)
    topics,audit=dedup_topics(topics,sm,invoke);save(o/'06_topic_dedup_audit.json',audit);save(o/'06_topics.json',topics)
    if not topics:print('样本不足或无可用选题，不生成文章');return
    try:knowledge=load('knowledge')
    except FileNotFoundError:knowledge=[]
    pool=[k for k in knowledge if k.get('reviewed') is True and k.get('source')]
    for i,t in enumerate(topics[:5],1):
        progress('正在撰写文章',i-1,min(5,len(topics)))
        stats=[sm[x] for x in t['stat_ids']]; ids={cid for st in stats for g in st['groups'] for cid in g['comment_ids']};cases=[x for x in items if x['comment_id'] in ids and x['issue_id']==t['issue_id']][:30]
        selected=[] if a.demo or not pool else [k for k in pool if k['id'] in call('retrieve',{'topic':t,'knowledge':pool})['knowledge_ids']]
        bundle={'topic':t,'statistics':stats,'cases':cases,'knowledge':selected,'sample':a.demo};save(o/f'07_bundle_{i}.json',bundle)
        article='# '+t['title']+'\n\n仅展示输入样例：'+cases[0]['original_text']+'。未提供驱虫类型、年龄或效果，不足以形成频率建议。' if a.demo else call('article',bundle)['article']
        for kind,ref in re.findall(r'\[(评论|知识):([^\]]+)\]',article):
            if ref not in ({x['comment_id'] for x in cases} if kind=='评论' else {str(k['id']) for k in selected}):raise ValueError('无效引用 '+ref)
        (o/f'08_article_{i}.md').write_text('> 待人工审核；不得直接发布。\n\n'+article,encoding='utf-8')
    print(f'完成 {len(comments)} 条去重评论，{len(topics[:5])} 篇草稿')
if __name__=='__main__':main()
