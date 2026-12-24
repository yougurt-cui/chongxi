"""Live-orchestrator routing regression; older local orchestrators skip this suite."""
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch
from services import miniprogram_chat_service as chat
from services import guardian_ingredient_assembly_service as ingredient

@unittest.skipUnless(hasattr(chat, '_resolve_scene'), 'requires deployed scene-aware orchestrator')
class IngredientChatRoute(unittest.TestCase):
 def setUp(self):
  self.stack=ExitStack();self.addCleanup(self.stack.close)
  self.conv={'id':'c','pet_id':'cat','profile_species':'cat','profile_name':'测试猫','profile_age':36}
  self.state=chat._default_state('c');self.sequence=0
  self.mock(chat,'_get_conversation',return_value=self.conv)
  self.mock(chat,'_load_state',return_value=self.state)
  self.mock(chat,'_save_state')
  self.mock(chat,'_connect',return_value=MagicMock())
  self.mock(chat,'_save_message',side_effect=self.save)
  self.trial_catalog=self.mock(chat,'_trial_catalog_choices',return_value=[])
  self.scene=self.mock(chat,'_resolve_scene',return_value=(None,[],None))
  self.mock(chat.health_flow,'confirmation_interaction',return_value=None)
  self.context=self.mock(chat,'_build_context',return_value={'current_food':{'formula_id':285}})
  self.assemble=self.mock(ingredient,'handle_question',side_effect=lambda m,c,s,p: ingredient._reply('已核对配方',s,{'status':'ok','formula_id':285}))
  self.recognize=self.mock(chat,'_recognize_guardian_turn',side_effect=AssertionError('must not call intent model'))
 def mock(self,obj,name,**kwargs):return self.stack.enter_context(patch.object(obj,name,**kwargs))
 def save(self,**kwargs):
  self.sequence+=1;return {'id':str(self.sequence),**kwargs}
 def turn(self,text):return chat.handle_message('owner','c',{'message':text})['message']
 def test_current_food_ingredient_takes_precedence_and_persists_evidence(self):
  reply=self.turn('当前吃的粮有没有鸡肉粉，为什么添加？')
  self.assertEqual(reply['result']['pipeline'],'current_food_ingredient_assembly')
  self.assertEqual(self.assemble.call_args.args[3],'cat')
  self.assertFalse(self.scene.call_args.kwargs['allow_text'])
  self.recognize.assert_not_called()
 def test_explicit_current_food_exits_failed_upload_guide(self):
  self.state['slots'][chat.ingredient_guide.SLOT]={'pet_id':'cat','failure_node':'ocr_formula'}
  advance=self.mock(chat.ingredient_guide,'advance',side_effect=AssertionError('must use current food'))
  reply=self.turn('当前口粮有没有鱼油？')
  self.assertEqual(reply['result']['pipeline'],'current_food_ingredient_assembly')
  advance.assert_not_called()
 def test_binding_change_routes_current_food_as_new_analysis(self):
  from types import SimpleNamespace
  self.conv.update(profile_id='cat', profile_food_brand='蓝氏', profile_food_product='猎鸟乳鸽2.0', profile_food_formula_id=290)
  self.state['slots']['_profile_diet_signature']=[None,None,None]
  self.state['slots'][chat.ingredient_guide.SLOT]={'pet_id':'cat','failure_node':'catalog_missing','requested_product':'常吃的粮食'}
  self.state['primary_intent']='ingredient_analysis'
  self.scene.return_value=({'task':'product_analysis','needs':[]},[],None)
  advance=self.mock(chat.ingredient_guide,'advance',side_effect=AssertionError('stale guide must not run'))
  def run(user_id,conversation,message,state,source_message_id,**kwargs):
   self.assertNotIn(chat.ingredient_guide.SLOT,state['slots'])
   self.assertEqual(kwargs['intent_result'][0]['primary_intent'],'food_analysis')
   context={'current_food':{'formula_id':290,'brand':'蓝氏','product_name':'猎鸟乳鸽2.0'},'diet_history':[]}
   state['primary_intent']='food_analysis'
   with patch.object(chat,'_food_analysis_by_formula',return_value={'product':{'formula_id':290}}):
    chat._prepare_saved_food_analysis(message,state,context)
   self.assertEqual(context['food_analysis_scope'],'current')
   self.assertEqual(context['food_analysis']['product']['formula_id'],290)
   return {'reply':'当前粮已进入分析','response_type':'result_card','result':{}}
  strategy=SimpleNamespace(name='general',handle=run)
  self.mock(chat,'select_strategy',return_value=strategy)
  reply=self.turn('帮我分析一下现在吃的粮')
  advance.assert_not_called()
  self.assertEqual(reply['content'],'当前粮已进入分析')
  self.assertEqual(self.state['slots']['_profile_diet_signature'],['蓝氏','猎鸟乳鸽2.0',290])

 def test_habitual_and_trial_followup_resolve_then_compare(self):
  self.context.return_value={'current_food':{'formula_id':385,'brand':'密特思','product_name':'鳕鱼'},
    'diet_history':[{'formula_id':290,'brand':'蓝氏','product':'乳鸽','is_current':False}], 'diet_history_status':'available'}
  self.mock(chat,'_subject_catalog_lookup',return_value=[{'formula_id':386,'label':'密特思 鹿肉','source':'catalog'}])
  self.mock(chat,'_food_analysis_by_formula',side_effect=lambda fid:{'product':{'formula_id':fid}})
  def build(user_id,conversation,state,context):
   self.assertEqual([x['role'] for x in context['named_food_analyses']],['habitual','trial'])
   self.assertEqual([x['food_analysis']['product']['formula_id'] for x in context['named_food_analyses']],[385,386])
   return {'reply':'完成对比','response_type':'result_card','result':{'intent':'food_analysis'}}
  self.mock(chat.health_flow,'build_analysis_reply',side_effect=build)
  first=self.turn('帮我对比常吃的粮食和试用粮区别')
  self.assertEqual(first['result']['status'],'subject_confirmation_needed')
  self.assertEqual(first['interaction']['slot'],chat.food_subjects.CHOICE_SLOT)
  selected=first['interaction']['options'][0]['value']
  second=chat.handle_message('owner','c',{'interaction':{'slot':chat.food_subjects.CHOICE_SLOT,'value':selected}})['message']
  self.assertEqual(second['result']['subject_role'],'trial')
  third=self.turn('密特思鹿肉')
  self.assertEqual(third['content'],'完成对比')
  self.assertEqual([(x['role'],x['formula_id']) for x in third['result']['subject_resolution']],[('habitual',385),('trial',386)])
  self.assertNotIn(chat.food_subjects.SLOT,self.state['slots'])

 def test_trial_question_compares_two_fixed_products_without_pet(self):
  from services import taobao_sku_import_service as catalog
  self.conv['pet_id']=None
  self.context.return_value={'current_food':None,'diet_history':[],'diet_history_status':'unavailable'}
  def load(connect,user,conversation,state,source_id=None,question=''):
   memory=chat.dialogue_context.from_state(user,conversation,state)
   if source_id and question=='先分析试吃粮': memory['trial_comparison_source']=source_id
   return memory
  self.mock(chat.dialogue_context,'load',side_effect=load)
  first=self.turn('帮我对比常吃的粮食和试用粮区别')
  self.assertEqual(first['result']['context_answer']['questions'],['先分析试吃粮'])
  self.assertEqual(first['content'],chat.food_subjects.DAILY_QUESTION)
  self.trial_catalog.return_value=[{'formula_id':385,'label':'密特思 鳕鱼猫粮','source':'trial_catalog'},
                                   {'formula_id':386,'label':'密特思 鹿肉猫粮','source':'trial_catalog'}]
  self.mock(chat,'_food_analysis_by_formula',side_effect=lambda fid:{'product':{'formula_id':fid},'product_portrait':{'result_stage':'official'}})
  def build(user,conv,state,context):
   self.assertEqual(context['food_analysis_scope'],'named_comparison')
   self.assertEqual([x['food_analysis']['product']['formula_id'] for x in context['named_food_analyses']],[385,386])
   return {'reply':'完成试吃粮对比','response_type':'result_card','result':{'intent':'food_analysis'}}
  self.mock(chat.health_flow,'build_analysis_reply',side_effect=build)
  reply=chat.handle_message('owner','c',{'message':'先分析试吃粮','source_message_id':'a'*32})['message']
  self.assertEqual(reply['content'],'完成试吃粮对比')
  self.assertEqual(reply['result']['context_resolution']['formula_ids'],[385,386])
  self.assertNotIn(chat.food_subjects.SLOT,self.state['slots'])
  self.assertIn(chat.food_subjects.TRIAL_CONTEXT_SLOT,self.state['slots'])
  later=self.turn('鹿肉款和我日常粮比呢')
  self.assertEqual(later['content'],chat.food_subjects.DAILY_QUESTION)

 def test_no_pet_daily_food_disambiguation_and_later_trial_reference(self):
  self.conv['pet_id']=None
  self.context.return_value={'current_food':None,'diet_history':[],'diet_history_status':'no_records'}
  self.trial_catalog.return_value=[{'formula_id':385,'label':'密特思 鳕鱼猫粮','source':'trial_catalog'},
                                   {'formula_id':386,'label':'密特思 鹿肉猫粮','source':'trial_catalog'}]
  self.mock(chat,'_subject_catalog_lookup',return_value=[
   {'formula_id':5,'label':'蓝氏 猎鸟乳鸽','source':'catalog'},
   {'formula_id':290,'label':'蓝氏 猎鸟乳鸽2.0','source':'catalog'}])
  self.mock(chat,'_food_analysis_by_formula',side_effect=lambda fid:{'product':{'formula_id':fid}})
  analyses=[]
  def build(user,conv,state,context):
   analyses.append([x['food_analysis']['product']['formula_id'] for x in context['named_food_analyses']])
   return {'reply':'完成对比','response_type':'result_card','result':{'intent':'food_analysis'}}
  self.mock(chat.health_flow,'build_analysis_reply',side_effect=build)
  first=self.turn('帮我对比常吃的粮食和试用粮区别')
  self.assertEqual(first['content'],chat.food_subjects.DAILY_QUESTION)
  self.assertEqual(first['result']['context_answer']['questions'],['先分析试吃粮'])
  second=self.turn('蓝氏')
  self.assertEqual(len(second['interaction']['options']),2)
  daily=second['interaction']['options'][1]['value']
  third=chat.handle_message('owner','c',{'interaction':{'slot':chat.food_subjects.CHOICE_SLOT,'value':daily}})['message']
  self.assertEqual([o['label'] for o in third['interaction']['options']],['密特思 鳕鱼猫粮','密特思 鹿肉猫粮'])
  self.assertEqual(self.state['slots'][chat.food_subjects.TRIAL_DAILY_SLOT]['food']['formula_id'],290)
  chosen=third['interaction']['options'][1]['value']
  fourth=chat.handle_message('owner','c',{'interaction':{'slot':chat.food_subjects.CHOICE_SLOT,'value':chosen}})['message']
  self.assertEqual(fourth['content'],'完成对比')
  self.assertEqual(analyses[-1],[290,386])
  fifth=self.turn('鳕鱼款和我日常粮比呢')
  self.assertEqual(fifth['content'],'完成对比')
  self.assertEqual(analyses[-1],[385,290])

 def test_unknown_daily_food_can_skip_without_inventing_a_record(self):
  self.conv['pet_id']=None
  self.context.return_value={'current_food':None,'diet_history':[],'diet_history_status':'no_records'}
  self.trial_catalog.return_value=[{'formula_id':385,'label':'密特思 鳕鱼猫粮','source':'trial_catalog'},
                                   {'formula_id':386,'label':'密特思 鹿肉猫粮','source':'trial_catalog'}]
  self.mock(chat,'_context_comparison',return_value={'reply':'先看试吃粮','response_type':'result_card',
    'result':{'context_resolution':{'action':'compare','formula_ids':[385,386]}}})
  self.assertEqual(self.turn('帮我对比常吃的粮食和试用粮区别')['content'],chat.food_subjects.DAILY_QUESTION)
  reply=self.turn('不知道')
  self.assertEqual(reply['content'],'先看试吃粮')
  self.assertNotIn(chat.food_subjects.TRIAL_DAILY_SLOT,self.state['slots'])
  self.assertIn(chat.food_subjects.TRIAL_CONTEXT_SLOT,self.state['slots'])

 def test_urgent_question_keeps_emergency_route(self):
  self.scene.return_value=({'task':'health_consult','needs':[]},[],None)
  route=self.mock(chat,'_scene_reply',return_value={'reply':'立即就医','response_type':'risk_alert','result':{}})
  reply=self.turn('当前口粮里的鸡肉粉是什么，猫呼吸困难了')
  self.assemble.assert_not_called();route.assert_called_once()
  self.assertEqual(reply['response_type'],'risk_alert')
