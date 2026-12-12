"""Route common pet questions to their knowledge base and preserve source scope."""
import json
import logging
import re
import pymysql
from services.guardian_point_knowledge import database_name, parsed
from services import guardian_point_knowledge as point_reader

log = logging.getLogger(__name__)
TABLES = {
    'daily_care': ('daily_care_knowledge_point', ('source_question', 'care_activity_name', 'care_objective'),
                   ('care_activity_name','care_objective','applicable_conditions','schedule','tools_materials','methods','avoidances','observations','adjustment_rules')),
    'behavior': ('behavior_knowledge_point', ('observation_name','category_name'),
                 ('observation_name','normal_scenarios','abnormal_scenarios','unmapped_health_issues')),
    'solution': ('solution_knowledge_point', ('scenario',),
                 ('scenario','possible_causes','steps','record_fields','verification','stop_conditions')),
}

def route(query):
    # Symptoms are handled first by guardian_task_knowledge.health_answer.
    if re.search(r'牛磺酸|营养素|维生素|矿物质|膳食纤维|益生元|营养缺乏|营养过量', query): return 'nutrition'
    if re.search(r'选粮|猫粮|狗粮|主粮|粮食配方|换粮怎么选', query): return 'selection'
    if re.search(r'记录|登记|追踪|验证效果|观察表', query): return 'solution'
    if re.search(r'行为|抓沙发|乱尿|咬人|扑人|训练|半夜叫|夜间叫|焦虑|吠叫', query): return 'behavior'
    if re.search(r'驱虫|体内驱|体外驱|疫苗|梳毛|洗澡|刷牙|清洁|护理|剪指甲|耳朵护理', query): return 'daily_care'
    return None

def _values(value):
    if isinstance(value, str):
        try: value=json.loads(value)
        except (ValueError,TypeError): return [value]
    if isinstance(value,list):
        out=[]
        for x in value:
            if isinstance(x,dict) and 'value' in x: out.extend(_values(x['value']))
            else: out.extend(_values(x))
        return out
    if isinstance(value,dict):
        return [json.dumps(value,ensure_ascii=False,sort_keys=True)] if value else []
    return [] if value is None else [str(value)]

def scope_matches(row, plan):
    species=plan.get('species')
    if species not in ('cat','dog') or row.get('species_code') != species: return False
    pet=plan.get('pet_scope') or {}; breed=row.get('breed_code')
    if breed and breed not in ('all_'+species, 'unknown_'+species, 'all', 'unknown') and breed != pet.get('breed_code'):
        return False
    stage=row.get('life_stage_code') or ''
    query=plan.get('query',''); explicit='kitten' if re.search('幼猫',query) else 'puppy' if re.search('幼犬|幼狗',query) else 'adult' if re.search('成猫|成犬|成年',query) else None
    if explicit and stage != explicit:
        if stage not in ('', 'all', 'all_stages', 'unknown'):
            return False
        conditions = ' '.join(_values(row.get('applicable_conditions')))
        labels = {'kitten': r'幼猫|奶猫|小猫', 'puppy': r'幼犬|幼狗|小狗',
                  'adult': r'成猫|成犬|成年猫|成年犬|成年', 'senior': r'老年猫|老年犬|老年狗'}
        if not re.search(labels[explicit], conditions):
            return False
    # Unknown or general stage does not establish suitability for a specified stage.
    return True

def knowledge_need(query):
    """Identify the requested knowledge, separately from the subject and database."""
    if re.search(r'药|药品|药物|成分|产品', query) and re.search(r'驱虫|体内驱|体外驱', query):
        return 'product'
    if re.search(r'多大|几岁|几周|月龄|年龄', query): return 'age'
    if re.search(r'多重|体重', query): return 'weight'
    if re.search(r'多久|频率|间隔|几次', query): return 'frequency'
    if re.search(r'为什么|原因|怎么回事', query): return 'cause'
    if re.search(r'怎么做|怎么办|如何处理', query): return 'method'
    return 'general'


NEED_FIELDS = {
    'product': ('tools_materials', 'methods', 'applicable_conditions', 'avoidances'),
    'age': ('applicable_conditions', 'schedule', 'avoidances'),
    'weight': ('applicable_conditions', 'tools_materials', 'avoidances'),
    'frequency': ('schedule', 'adjustment_rules', 'applicable_conditions'),
    'cause': ('possible_causes', 'unmapped_health_issues', 'care_objective'),
    'method': ('methods', 'steps', 'avoidances', 'adjustment_rules'),
}


def relevance(row, need):
    """Prefer actual relevant fields; unrelated recent rows cannot crowd them out."""
    if need == 'general': return 0
    title = str(row.get('source_question') or row.get('scenario') or '')
    patterns = {'product': r'药|药物|药品|成分|产品', 'age': r'年龄|多大|月龄|周龄',
                'weight': r'体重|多重', 'frequency': r'频率|多久|间隔|几次',
                'cause': r'原因|为什么', 'method': r'方法|怎么做|怎么办|处理'}
    score = 8 if re.search(patterns[need], title) else 0
    for i, field in enumerate(NEED_FIELDS.get(need, ())):
        values = ' '.join(_values(row.get(field)))
        if values and re.search(patterns[need], values):
            score += 30 if need == 'product' and field == 'tools_materials' else max(1, 6-i)
    return score


def retrieve(plan, base):
    table, search_fields, fields=TABLES[base]
    query=plan.get('query',''); anchors=[x for x in plan.get('anchors',[]) if len(x)>=2 and x not in ('幼猫','幼犬','成猫','成年')]
    if not anchors:
        anchors=[w for w in ('夜间叫','半夜叫','抓沙发','乱尿','咬人','扑人','训练','记录','换粮','排便','观察','清洁','护理') if w in query]
    terms=list(dict.fromkeys(anchors))[:8]
    if not terms or plan.get('species') not in ('cat','dog'):
        return {'status':'no_match','items':[],'source_table':table,'knowledge_base':base}
    database=database_name('GUARDIAN_KNOWLEDGE_DATABASE','chongxi_model_knowledge')
    need = knowledge_need(query)
    patterns=[]; args=[]
    for term in terms:
        pattern='%'+term.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
        for field in search_fields:
            patterns.append('CAST(`'+field+'` AS CHAR) LIKE %s');args.append(pattern)
    try:
        with point_reader._connect() as conn, conn.cursor() as cur:
            active=' AND active=1' if base=='daily_care' else ''
            cur.execute('SELECT * FROM '+database+'.`'+table+'` WHERE species_code=%s'+active+' AND ('+' OR '.join(patterns)+') ORDER BY id DESC LIMIT 1000',[plan['species'],*args])
            rows=cur.fetchall()
        rows.sort(key=lambda row: relevance(row, need), reverse=True)
        chosen=[]
        for row in rows:
            if not scope_matches(row,plan):continue
            if need == 'product' and relevance(row, need) < 8: continue
            from services.guardian_knowledge_service import UNSAFE_SOURCE, UNVERIFIED_MEDICAL, NEGATIVE_CLAIM
            lines=[]
            ordered_fields = tuple(dict.fromkeys((*NEED_FIELDS.get(need, ()), *fields)))
            for field in ordered_fields:
                if field not in fields: continue
                for val in _values(row.get(field)):
                    line=field+'：'+val.replace('\n',' ')[:1100]
                    if not (UNSAFE_SOURCE.search(line) or UNVERIFIED_MEDICAL.search(line) or NEGATIVE_CLAIM.search(line)) and line not in lines:lines.append(line)
            if not lines:continue
            chosen.append({'id':row['id'],'topic':base,'subtopic':row.get('source_question') or row.get('observation_name') or row.get('scenario'),
                'content':'\n'.join(lines[:25]),'evidence_status':'待验证','status':'待审核',
                'source_table':table,'knowledge_base':base,'matched_need':need,'fields_used':list(dict.fromkeys(line.split('：',1)[0] for line in lines[:25])),'conditions_json':json.dumps({'species':row.get('species_code'),
                'breed':row.get('breed_code'),'life_stage':row.get('life_stage_code')},ensure_ascii=False),
                'source_task_ids':parsed(row.get('source_task_ids'),[]),'review_status':row.get('review_status')})
            if len(chosen)>=8:break
        return {'status':'matched' if chosen else 'no_match','items':chosen,'source_table':table,'knowledge_base':base,'knowledge_need':need,'scope':plan.get('pet_scope') or {}}
    except pymysql.MySQLError as exc:
        log.warning('guardian_kb_retrieval_failed base=%s error=%s',base,type(exc).__name__)
        return {'status':'unavailable','items':[],'source_table':table,'knowledge_base':base}
