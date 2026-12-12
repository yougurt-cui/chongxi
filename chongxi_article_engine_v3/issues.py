"""议题与证据层：候选问题不作为事实；缓存按完整输入版本失效。"""
import hashlib,json,os,re
from pathlib import Path
from collections import defaultdict

def digest(x):return hashlib.sha256(json.dumps(x,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()
def cached(call,stage,payload,cache):
    key=digest([stage,payload,os.getenv('LLM_MODEL'),os.getenv('LLM_BASE_URL'),(Path(__file__).parent/'prompts'/f'{stage}.txt').read_text(),Path(__file__).read_text()]); p=cache/(key+'.json')
    if p.exists():return json.loads(p.read_text())
    v=call(stage,payload);tmp=p.with_suffix('.tmp');tmp.write_text(json.dumps(v,ensure_ascii=False));tmp.replace(p);return v

def catalog(terms,comments,call):
    qs=sorted({q for c in comments for q in c['candidate_questions']}|{q for t in terms for q in (t.get('source_questions') or []) if isinstance(q,str)})
    if not qs: return []
    raw=call('issues',{'questions':qs})['issues'] if call else [
        {'name':'驱虫频率与必要性','questions':[q for q in qs if '频率' in q or '每个月' in q], 'description':'实际频率及必要性，保留年龄和类型限制'},
        {'name':'首次驱虫条件','questions':[q for q in qs if '年龄' in q or '体重' in q], 'description':'年龄及体重条件'},
        {'name':'驱虫操作方式','questions':[q for q in qs if '顺序' in q], 'description':'操作顺序和间隔'}]
    seen=set();out=[]
    for x in raw:
        q=x['questions'];name=x['name'].strip()
        if not q:continue
        if not name or not set(q)<=set(qs) or seen.intersection(q):raise ValueError('议题问题必须来自输入且不能重复归属')
        seen.update(q);out.append({**x,'id':'I'+digest([name,sorted(q)])[:12]})
    for q in sorted(set(qs)-seen):out.append({'id':'I'+digest(q)[:12],'name':q,'questions':[q],'description':'未聚合问题'})
    if len({x['id'] for x in out})!=len(out):raise ValueError('重复议题ID')
    return out

def demo_match(c,issues):
    out=[]
    for r in c['records']:
        for i in issues:
            relevant=i['name']=='驱虫频率与必要性'
            out.append({'record_no':str(r['record_no']),'issue_id':i['id'],'match_type':'direct' if relevant else 'unrelated','evidence_type':'用户实际做法' if relevant else None,'quote':'一般三个月一次' if relevant else None,'questions':[{'question':q,'match_type':'partial','missing_fields':['驱虫类型']+(['年龄'] if '幼猫' in q else [])} for q in i['questions']] if relevant else [],'missing_fields':['年龄','驱虫类型'] if relevant else [],'reason':'频率明确，类型年龄未知' if relevant else '无相关事实'})
    return {'matches':out}

def match(c,issues,call,cache):
    raw=cached(call,'match',{'comment':c,'issues':issues},cache) if call else demo_match(c,issues)
    lookup={str(r['record_no']):r for r in c['records']}; ids={i['id']:i for i in issues};out=[];seen=set()
    for x in raw['matches']:
        rid=str(x['record_no']); iid=x.get('issue_id');typ=x['match_type'];key=(rid,iid)
        if rid not in lookup or typ not in {'direct','partial','new','unrelated'} or (iid not in ids and not (typ=='new' and iid is None)) or key in seen:raise ValueError('非法匹配记录')
        seen.add(key);r=lookup[rid];quote=x.get('quote');questions=x.get('questions',[])
        if typ!='unrelated' and (not isinstance(quote,str) or not quote or quote not in r['comment_snapshot']):raise ValueError('匹配缺少评论原文证据')
        if any(q['question'] not in ids.get(iid,{}).get('questions',[]) or q['match_type'] not in {'direct','partial','unrelated'} for q in questions):raise ValueError('非法问题匹配')
        out.append({**x,'comment_external_id':c['id'],'record_no':rid,'comment_type':r.get('comment_type')})
    for rid in lookup:
        for iid in ids:
            if (rid,iid) not in seen:out.append({'comment_external_id':c['id'],'record_no':rid,'issue_id':iid,'match_type':'unrelated','reason':'模型未返回，保守排除','questions':[]})
        if not ids and (rid,None) not in seen:out.append({'comment_external_id':c['id'],'record_no':rid,'issue_id':None,'match_type':'new','reason':'无候选议题，待审核','questions':[]})
    return out

def scoped(comments,mappings,iid):
    keys={(m['comment_external_id'],m['record_no']) for m in mappings if m['issue_id']==iid and m['match_type'] in {'direct','partial'}}
    return [{**c,'records':[r for r in c['records'] if (c['id'],str(r['record_no'])) in keys]} for c in comments if any((c['id'],str(r['record_no'])) in keys for r in c['records'])]

def dedup_topics(topics,stats,call=None):
    def ids(t):return {cid for s in t['stat_ids'] for g in stats[s]['groups'] for cid in g['comment_ids']}
    kept=[];audit=[]
    for t in topics:
        duplicate=False
        for u in kept:
            a,b=ids(t),ids(u);overlap=len(a&b)/len(a|b) if a|b else 0
            same=re.sub(r'\W','',t['title'])==re.sub(r'\W','',u['title'])
            decision={'duplicate':same,'reason':'标题相同' if same else '离线仅判断标题及相同统计'}
            if call and not same:decision=call('dedup',{'candidate':t,'existing':u,'jaccard':overlap,'candidate_stats':[stats[s] for s in t['stat_ids']],'existing_stats':[stats[s] for s in u['stat_ids']]})
            elif not call and set(t['stat_ids'])==set(u['stat_ids']):decision={'duplicate':True,'reason':'统计证据相同'}
            duplicate=decision.get('duplicate') is True
            audit.append({'candidate':t['title'],'existing':u['title'],'jaccard':overlap,**decision})
            if duplicate:break
        if not duplicate:kept.append(t)
    return kept,audit
