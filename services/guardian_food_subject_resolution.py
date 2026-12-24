"""Resolve colloquial comparison roles before catalog lookup, using owned evidence."""
from __future__ import annotations

import re
import uuid

SLOT = '_food_subject_resolution'
CHOICE_SLOT = 'food_subject_choice'
ROLES = {'habitual', 'current', 'history', 'trial', 'uploaded', 'context', 'named'}
SPECIAL = {'habitual', 'trial', 'uploaded'}
TRIAL_QUESTION = '先分析试吃粮'
TRIAL_DAILY_SLOT = '_trial_daily_food'
TRIAL_CONTEXT_SLOT = '_trial_comparison_context'
DAILY_QUESTION = '你家猫咪平时吃的是哪款粮？直接回复品牌或商品名称就可以。\n例如：\n【蓝氏】 【鲜朗】 【网易严选】 【皇家】。'


def _role(text):
    s = text.strip(' 的，,。？！?！')
    if re.search(r'试用|试吃|试粮|小样|试用装', s): return 'trial'
    if re.search(r'上传|投稿|发的(?:图|照片)|照片里|图片里', s): return 'uploaded'
    if re.search(r'常吃|经常吃|平时吃|一直吃|长期吃|日常吃|日常(?:口粮|猫粮|粮食|粮)|平常吃|常喂|平时喂|一直喂|经常喂|长期喂|平常喂|天天喂|每天吃|每天喂', s): return 'habitual'
    if re.search(r'当前|现在|目前|正在|在吃|在喂', s): return 'current'
    if re.search(r'历史|以前|之前|过去|原来|上次吃|曾经|吃过', s): return 'history'
    if s in {'新粮','新猫粮','旧粮','原粮'} or re.search(r'新买|刚买|准备买', s) or re.fullmatch(r'(?:这|那|前|后)(?:个|款|种|袋|包|者)?(?:粮|猫粮|产品|食品)?', s): return 'context'
    return 'named'


def parse_comparison(message, model=None, context=None):
    """Return two quoted roles; generic/new-product references never become identities."""
    text = str(message or '').strip()
    if not re.search(r'对比|比较|区别|差异|哪个好|哪款好|(?:和|与).{1,40}比(?:呢|吗|一下)?[？?。！!]*$', text): return None
    # Do not intercept normal current/history comparison or ordinary two-name lookup.
    query = re.sub(r'^(?:请|帮我|麻烦)?(?:帮我)?(?:对比|比较)(?:一下|下)?\s*', '', text)
    query = re.sub(r'(?:有什么区别|有何区别|的区别|区别|差异|哪个好|哪款好|对比一下|比较一下|比(?:呢|吗|一下)?)[？?。！!]*$', '', query).strip()
    parts = [p.strip() for p in re.split(r'\s*(?:和|与| versus | vs\.? | VS |、)\s*', query) if p.strip()]
    fallback = None
    if len(parts) == 2:
        roles = [_role(p) for p in parts]
        if set(roles) & SPECIAL:
            ambiguous = [r == 'named' and bool(re.search(r'天天|每天|给它|那袋|那包|之前|以前|原来|平常|平时', p)) for p, r in zip(parts,roles)]
            fallback = [{'text':p, 'role':'context' if uncertain else r} for p,r,uncertain in zip(parts,roles,ambiguous)]
            if not any(ambiguous): return fallback
    # An optional semantic parser only identifies original quoted spans and roles.
    # Never accepts identifiers or creates facts; if uncertain, ask about the reference.
    if not model or not re.search(r'常|平时|平常|日常|天天|每天|那袋|那包|之前|以前|原来|新买|新粮|旧粮|试用|试吃|试粮|小样|上传|投稿|照片|图片', text): return fallback
    try:
        value = model('''只识别用户要求比较的两个食品主体，不作推断或回答。返回JSON {"subjects":[{"text":"用户原文连续片段","role":"habitual|current|history|trial|uploaded|context|named"}, ...]}。
常吃/平时吃为habitual，当前绑定为current，以前吃过为history，试用为trial，上传为uploaded，这款/那款为context，明确产品名为named。新粮含义不明确时不要猜为current或trial；信息不足返回空数组。不得输出产品ID。''',
                      {'question':text, 'recent_context':context or []}, tokens=280)
        subjects = value.get('subjects') if isinstance(value,dict) else None
        if (not isinstance(subjects,list) or len(subjects)!=2 or
            any(not isinstance(x,dict) or x.get('role') not in ROLES or not isinstance(x.get('text'),str)
                or not x['text'].strip() or x['text'] not in text
                or (_role(x['text']) != x['role'] and _role(x['text']) != 'named')
                for x in subjects) or
            len({x['text'] for x in subjects}) != 2 or not ({x['role'] for x in subjects} & SPECIAL)):
            return fallback
        return [{'text':x['text'], 'role':x['role'],
                 'semantic_candidate':_role(x['text']) != x['role']} for x in subjects]
    except Exception:
        return fallback


def _label(row):
    return ' '.join(str(x).strip() for x in (row.get('brand'), row.get('product_name') or row.get('product')) if x)


def diet_candidates(context, role):
    records=[]
    current=context.get('current_food') or {}
    if role in {'habitual','current'} and current: records.append({**current,'is_current':True})
    if role in {'habitual','history'}:
        records.extend(x for x in context.get('diet_history') or [] if role != 'history' or not x.get('is_current'))
    result={}
    for item in records:
        fid=item.get('formula_id')
        if not fid: continue
        fid=int(fid)
        result.setdefault(fid, {'formula_id':fid,'label':_label(item) or f'配方 F{fid}',
                                'source':'profile_current_food' if item.get('is_current') else 'diet_history'})
    return list(result.values())[:10]


def _new_request(subjects, user_id, pet_id, conversation_id):
    return {'id':uuid.uuid4().hex,'user_id':user_id,'pet_id':pet_id,'conversation_id':conversation_id,
            'subjects':[dict(s) for s in subjects], 'index':0,'choices':[]}


def start(subjects, user_id, conversation, state):
    request=_new_request(subjects,user_id,conversation.get('pet_id'),conversation['id'])
    state['slots'][SLOT]=request
    state['slots'].pop('_ingredient_guide',None)
    state.update(primary_intent='food_analysis',secondary_intent=None,current_step=None,missing_slots=[])
    return request


def choice_reply(request, index, options, question):
    token=uuid.uuid4().hex[:12]
    request.update(index=index,choice_token=token,choices=options,awaiting='choice')
    return {'response_type':'single_select','reply':question,
            'interaction':{'slot':CHOICE_SLOT,'options':[{'label':x['label'],'value':f'{token}:{i}'} for i,x in enumerate(options)]},
            'result':{'intent':'food_analysis','status':'subject_confirmation_needed','subject_role':request['subjects'][index]['role']}}


def validate_choice(request, user_id, conversation, value):
    if (not request or request.get('user_id')!=user_id or request.get('pet_id')!=conversation.get('pet_id')
        or request.get('conversation_id')!=conversation.get('id') or request.get('awaiting')!='choice'):
        raise ValueError('这组选粮已失效，请重新发起对比。')
    match=re.fullmatch(r'([a-f0-9]{12}):(\d+)',str(value or ''))
    if not match or match[1]!=request.get('choice_token') or int(match[2])>=len(request.get('choices') or []):
        raise ValueError('这组选粮已失效，请重新发起对比。')
    choice=request['choices'][int(match[2])]
    subject=request['subjects'][request['index']]
    subject['resolved']={**choice,'confirmed_by':'user_selection'}
    request.update(choices=[],choice_token=None,awaiting=None)


def needs_text_reply(request,index,reason):
    request.update(index=index,choices=[],choice_token=None,awaiting='text')
    role=request['subjects'][index]['role']
    return {'response_type':'text','reply':reason,
            'result':{'intent':'food_analysis','status':'subject_details_needed','subject_role':role}}


def resolve(request, context, lookup):
    """Resolve stored roles; return clarification or a list of auditable subjects."""
    for index, subject in enumerate(request['subjects']):
        if subject.get('resolved'): continue
        role=subject['role']
        if subject.get('provided_name'):
            role='named'
        if role in {'habitual','history','current'}:
            trial_context = any(s.get('role') == 'trial' for s in request['subjects'])
            saved = context.get('trial_daily_food') if trial_context and role in {'habitual', 'current'} else None
            if saved and saved.get('formula_id'):
                subject['resolved'] = {**saved, 'confirmed_by': 'conversation'}
                continue
            if (trial_context and role in {'habitual', 'current'}
                    and (not request.get('pet_id') or not (context.get('current_food') or {}).get('formula_id'))):
                return needs_text_reply(request,index,DAILY_QUESTION)
            if not request.get('pet_id'):
                return needs_text_reply(request,index,'还没有选择宠物，请先选择宠物查看口粮记录，或直接提供这款粮的完整产品名称。')
            choices=diet_candidates(context,role)
            if role=='current' and len(choices)==1 and not subject.get('semantic_candidate'):
                subject['resolved']={**choices[0],'confirmed_by':'profile'};continue
            if (trial_context and role=='habitual' and len(choices)==1
                    and choices[0]['source']=='profile_current_food' and not subject.get('semantic_candidate')):
                subject['resolved']={**choices[0],'confirmed_by':'profile'};continue
            if choices:
                label='常吃的粮' if role=='habitual' else '历史粮' if role=='history' else '当前粮'
                return choice_reply(request,index,choices,f'你说的{label}是哪一款？请从口粮记录中选择。')
            if trial_context and role in {'habitual', 'current'}:
                return needs_text_reply(request,index,DAILY_QUESTION)
            if context.get('diet_history_status')=='unavailable' and role!='current':
                return needs_text_reply(request,index,'口粮记录暂时无法读取，请稍后重试，或提供这款粮的完整名称。')
            return needs_text_reply(request,index,'口粮记录中没有能确认的对应粮款，请提供完整产品名称。')
        if role=='trial':
            choices=context.get('trial_food_choices') or []
            if len(choices) == 2:
                named=[item for item in choices if any(flavor in subject['text'] and flavor in item['label']
                                                       for flavor in ('鳕鱼', '鹿肉'))]
                if len(named) == 1:
                    subject['resolved']={**named[0], 'confirmed_by':'explicit_trial_name'}
                    continue
                return choice_reply(request,index,choices,'想和日常粮对比哪款试吃粮？请选择。')
            # Uploads alone do not establish a formula-level trial identity.
            return needs_text_reply(request,index,'试用粮具体是哪一款？请提供品牌和完整产品名称；上传记录不会自动视为试用记录。')
        if role=='uploaded':
            choices=[]
            for row in context.get('food_list') or []:
                key=str(row.get('catalog_key') or '')
                if row.get('recognition_status')=='success' and re.fullmatch(r'formula:\d+',key):
                    candidate={'formula_id':int(key.split(':')[1]),'label':_label(row), 'source':'uploaded_submission'}
                    if candidate['label'] and not any(x['formula_id']==candidate['formula_id'] for x in choices): choices.append(candidate)
            if choices:
                return choice_reply(request,index,choices[:10],'你指的是哪一款已上传的粮？请选择。')
            return needs_text_reply(request,index,'没有找到可确认的上传粮，请提供品牌和完整产品名称。')
        if role=='context':
            refs=request.get('context_candidates') or []
            mention=subject['text']
            if mention in {'新粮','新猫粮','旧粮','原粮'} or re.search(r'新买|刚买|准备买', mention):
                return needs_text_reply(request,index,'请确认你说的是哪款粮，提供品牌和完整产品名称。')
            if len(refs)==1 and not subject.get('semantic_candidate'):
                subject['resolved']={**refs[0],'confirmed_by':'conversation_reference'};continue
            if len(refs)==2 and ('前者' in mention or '后者' in mention):
                subject['resolved']={**refs[0 if '前者' in mention else 1], 'confirmed_by':'conversation_reference'};continue
            if refs:
                return choice_reply(request,index,refs[:10],'你说的是刚才讨论的哪一款？请选择。')
            return needs_text_reply(request,index,'请提供你指的是哪款粮的品牌和完整产品名称。')
        name=subject.get('provided_name') or subject['text']
        try: matches=lookup(name)
        except Exception:
            return needs_text_reply(request,index,'产品目录暂时无法读取，请稍后重试。')
        if not matches:
            return needs_text_reply(request,index,f'暂时没有找到“{name}”的明确配方，请补充品牌和完整名称。')
        if len(matches)>1:
            return choice_reply(request,index,matches[:10],f'“{name}”有多个可能的配方，请选择具体版本。')
        subject['resolved']={**matches[0], 'confirmed_by':'unique_catalog_match'}
    return [s['resolved'] | {'role':s['role'],'mention':s['text']} for s in request['subjects']]


def provide_name(request, name):
    index=request['index'];subject=request['subjects'][index]
    subject['provided_name']=re.sub(r'^(?:(?:试用粮|试吃粮|常吃的粮|当前粮|那款粮|这款粮)(?:是|叫|为|[：:])|名称是|产品是|是|叫|为)\s*','',name).strip()
    request['awaiting']=None
