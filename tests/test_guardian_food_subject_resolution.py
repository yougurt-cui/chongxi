from copy import deepcopy
import pytest
from services import guardian_food_subject_resolution as subject

USER='owner'; CONV={'id':'c','pet_id':'p'}
DIET={'current_food':{'brand':'密特思','product_name':'鳕鱼','formula_id':385},
      'diet_history':[{'brand':'密特思','product':'鳕鱼','formula_id':385,'is_current':True},
                      {'brand':'蓝氏','product':'乳鸽','formula_id':290,'is_current':False}],
      'diet_history_status':'available',
      'food_list':[{'brand':'密特思','product_name':'鹿肉','catalog_key':'formula:386','recognition_status':'success'}]}

def request(text):
    state={'slots':{}}
    return subject.start(subject.parse_comparison(text),USER,CONV,state)

@pytest.mark.parametrize('sentence,expected',[
 ('帮我对比常吃的粮食和试用粮区别',['habitual','trial']),
 ('对比平时吃的猫粮和试吃装',['habitual','trial']),
 ('把现在吃的粮和刚上传的粮对比一下',['current','uploaded']),
 ('比较之前吃过的粮与试用粮',['history','trial']),
 ('对比这款和试用粮',['context','trial']),
])
def test_parse_roles(sentence,expected):
    assert [x['role'] for x in subject.parse_comparison(sentence)]==expected


def test_diet_candidates_do_not_guess_which_is_habitual_or_assume_upload_is_trial():
    req=request('帮我对比常吃的粮食和试用粮区别')
    reply=subject.resolve(req,deepcopy(DIET),lambda _:pytest.fail('should not search catalog'))
    assert reply['result']['subject_role']=='habitual'
    assert {x['label'] for x in reply['interaction']['options']}=={'密特思 鳕鱼','蓝氏 乳鸽'}
    subject.validate_choice(req,USER,CONV,reply['interaction']['options'][0]['value'])
    reply2=subject.resolve(req,deepcopy(DIET),lambda _:pytest.fail('trial is not a catalog name'))
    assert reply2['result']['subject_role']=='trial'
    assert '试用粮具体' in reply2['reply']
    assert req['subjects'][0]['resolved']['formula_id']==385
    assert 'resolved' not in req['subjects'][1]


def test_confirm_name_resolves_trial_without_writing_a_trial_or_feeding_record():
    req=request('对比常吃的粮食和试用粮区别')
    first=subject.resolve(req,deepcopy(DIET),lambda _:[])
    subject.validate_choice(req,USER,CONV,first['interaction']['options'][1]['value'])
    subject.resolve(req,deepcopy(DIET),lambda _:[])
    subject.provide_name(req,'密特思鹿肉')
    rows=subject.resolve(req,deepcopy(DIET),lambda n:[{'formula_id':386,'label':'密特思 鹿肉','source':'catalog'}])
    assert [(r['formula_id'],r['role']) for r in rows]==[(290,'habitual'),(386,'trial')]


def test_stale_or_other_users_choice_is_rejected():
    req=request('对比常吃的粮食和试用粮区别')
    first=subject.resolve(req,deepcopy(DIET),lambda _:[])
    token=first['interaction']['options'][0]['value']
    with pytest.raises(ValueError): subject.validate_choice(req,'other',CONV,token)
    with pytest.raises(ValueError): subject.validate_choice(req,USER,CONV,'000000000000:0')
    subject.validate_choice(req,USER,CONV,token)
    with pytest.raises(ValueError): subject.validate_choice(req,USER,CONV,token)


def test_upload_is_selected_from_uploads_only_when_explicitly_referenced():
    req=request('把现在吃的粮和刚上传的粮对比一下')
    reply=subject.resolve(req,deepcopy(DIET),lambda _:[])
    assert req['subjects'][0]['resolved']['formula_id']==385
    assert [x['label'] for x in reply['interaction']['options']]==['密特思 鹿肉']
    assert req['subjects'][1]['role']=='uploaded'


def test_semantic_model_cannot_invent_spans_or_product_ids():
    def model(*args,**kwargs):return {'subjects':[{'text':'用户没说的粮','role':'habitual'},{'text':'试用粮','role':'trial'}]}
    assert subject.parse_comparison('试用粮跟原来的能否比较',model=model) is None


def test_context_ref_uses_source_candidates_not_latest_upload():
    req=request('对比这款和试用粮')
    req['context_candidates']=[{'formula_id':290,'label':'蓝氏 乳鸽','source':'conversation_message'}]
    reply=subject.resolve(req,deepcopy(DIET),lambda _:[])
    assert req['subjects'][0]['resolved']['formula_id']==290
    assert reply['result']['subject_role']=='trial'


def test_missing_pet_is_not_reported_as_database_error():
    req=subject.start(subject.parse_comparison('对比常吃的粮食和试用粮区别'),USER,{'id':'c','pet_id':None},{'slots':{}})
    reply=subject.resolve(req,{'diet_history_status':'unavailable'},lambda _:[])
    assert reply['reply'] == subject.DAILY_QUESTION
    assert '暂时无法读取' not in reply['reply']


def test_missing_current_food_prompts_even_when_historical_food_exists():
    req=request('对比常吃的粮和试用粮')
    context={**deepcopy(DIET),'current_food':None}
    assert subject.resolve(req,context,lambda _:[])['reply'] == subject.DAILY_QUESTION


def test_trial_comparison_uses_unambiguous_bound_current_food():
    req=request('对比常吃的粮和试用粮')
    context={**deepcopy(DIET),'diet_history':[],
             'trial_food_choices':[{'formula_id':385,'label':'密特思 鳕鱼猫粮'},
                                   {'formula_id':386,'label':'密特思 鹿肉猫粮'}]}
    reply=subject.resolve(req,context,lambda _:[])
    assert req['subjects'][0]['resolved']['formula_id']==385
    assert reply['result']['subject_role']=='trial'
    assert [x['label'] for x in reply['interaction']['options']]==['密特思 鳕鱼猫粮','密特思 鹿肉猫粮']


def test_trial_guidance_offered_without_pet_and_for_existing_pet(monkeypatch):
    from services import miniprogram_chat_service as chat
    for pet in (None, 'p'):
        conv={'id':'c','pet_id':pet}
        state=chat._default_state('c')
        req=subject.start(subject.parse_comparison('对比常吃的粮和试用粮'),USER,conv,state)
        monkeypatch.setattr(chat, '_build_context', lambda *a, **kw: deepcopy(DIET))
        reply=chat._subject_comparison_turn(USER,conv,state,req,{})
        assert reply['result']['context_answer']['questions']==['先分析试吃粮']
        assert reply['result']['trial_comparison_entry'] is True


def test_deleted_pet_returns_clarification_not_exception(monkeypatch):
    from services import miniprogram_chat_service as chat
    state=chat._default_state('c')
    req=subject.start(subject.parse_comparison('对比常吃的粮和试用粮'),USER,CONV,state)
    def missing(*args, **kwargs): raise LookupError('档案不存在')
    monkeypatch.setattr(chat, '_build_context', missing)
    reply=chat._subject_comparison_turn(USER,CONV,state,req,{})
    assert reply['result']['status']=='pet_unavailable'
    assert subject.SLOT not in state['slots']


def test_semantic_role_without_explicit_alias_requires_confirmation():
    sentence='对比天天投喂的那袋与试用粮'
    def model(*args,**kwargs):
        return {'subjects':[{'text':'天天投喂的那袋','role':'current'}, {'text':'试用粮','role':'trial'}]}
    parsed=subject.parse_comparison(sentence,model=model)
    assert parsed[0]['role']=='current' and parsed[0]['semantic_candidate']
    req=subject.start(parsed,USER,CONV,{'slots':{}})
    reply=subject.resolve(req,deepcopy(DIET),lambda _:[])
    assert reply['result']['status']=='subject_confirmation_needed'
    assert 'resolved' not in req['subjects'][0]
