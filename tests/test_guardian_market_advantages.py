from unittest.mock import patch
from copy import deepcopy
import pymysql
from services import guardian_task_knowledge as task
from test_guardian_task_knowledge import dim, pair, rule


def test_market_tags_hide_unmapped_and_only_show_matching_observations():
    products = [dict(id='a', formula_id=343, status='ready'), dict(id='b', formula_id=342, status='ready')]
    rules = [rule(1,'protein_quality','protein_quality','increase',True),
             rule(2,'fiber_support','fiber','increase',True),
             rule(3,'protein_pressure','protein','decrease',True)]
    dims = [dim('fiber',1,3,5), dim('protein',.7,.2,kind='higher_is_burden')]
    with patch.object(task,'load_rules',return_value=rules), patch.object(task,'switch_health_rows',return_value=[]), patch.object(task,'load_market_advantages',return_value={343:['动物蛋白','脂肪','功能性营养'],342:['纤维','适口性']}):
        result = task.nutrition_pairs([pair(dims)],'cat',products)['pairs'][0]
    a,b = result['products']
    assert [s['title'] for s in a['strengths']] == ['动物蛋白']
    assert [s['title'] for s in b['strengths']] == ['纤维']
    assert a['strengths'][0]['rule_id'] == 1
    assert b['strengths'][0]['rule_id'] == 2
    assert {o['rule_id'] for o in a['observations']} == {1}
    assert {o['rule_id'] for o in b['observations']} == {2}
    assert all(s['title'] != 'protein' for s in b['strengths'])


def test_shared_tags_and_market_failure_do_not_reuse_pairwise_advantages():
    rules = [rule(1,'fiber_support','fiber','increase',True)]
    assert task.market_strengths(['纤维'],rules,{'纤维'})[0]['shared']
    assert task.market_strengths(['适口性'],rules,set()) == []
    with patch.object(task,'load_rules',return_value=rules), patch.object(task,'switch_health_rows',return_value=[]), patch.object(task,'load_market_advantages',side_effect=pymysql.OperationalError('offline')):
        r=task.nutrition_pairs([pair([dim('fiber',1,3,5)])],'cat')['pairs'][0]
    assert all(not p['strengths'] and p['market_status']=='unavailable' for p in r['products'])
    assert not r['products'][1]['observations']


def test_advantage_observations_deduplicate_text():
    products = [dict(id='a', formula_id=1, status='ready')]
    rules = [rule(1,'fiber_support','fiber','increase',True), rule(2,'prebiotic_support','prebiotic','increase',True)]
    rules[0]['owner_observation'] = '便便形态、排便规律'
    rules[1]['owner_observation'] = '便便形态，排便规律。'
    with patch.object(task,'load_rules',return_value=rules), patch.object(task,'switch_health_rows',return_value=[]), patch.object(task,'load_market_advantages',return_value={1:['纤维','益生元']}):
        result=task.nutrition_pairs([pair([])],'cat',products)['pairs'][0]['products'][0]
    assert len(result['strengths']) == 2
    assert len(result['observations']) == 1


def test_compact_comparison_groups_same_category_and_keeps_all_evidence():
    rules = [rule(1,'protein_quality','protein_quality','increase',True),
             rule(19,'carb_burden','carbohydrate','decrease',True),
             rule(21,'carb_burden','carbohydrate','decrease',True),
             rule(22,'fiber_support','fiber','increase',True)]
    products = [dict(id='a', formula_id=385, status='ready'), dict(id='b', formula_id=386, status='ready')]
    with patch.object(task,'load_rules',return_value=rules), patch.object(task,'switch_health_rows',return_value=[]), \
         patch.object(task,'load_market_advantages',return_value={385:['动物蛋白','淀粉碳水'],386:['纤维']}):
        original = task.nutrition_pairs([pair([])],'cat',products)
    result = task.compact_comparison_nutrition(original)
    a, b = result['pairs'][0]['products']
    assert [s['text'] for s in a['strengths']] == ['动物蛋白：蛋白质量评价相对较高。', '淀粉碳水：碳水相关负担评价相对较低。']
    assert a['strengths'][1]['rule_ids'] == [19,21]
    assert len(a['strengths'][1]['rule_texts']) == 2
    assert {o['rule_id'] for o in a['observations']} == {1,19,21}
    assert b['strengths'][0]['text'] == '纤维：纤维支持评价相对突出。'
    assert result['note'].startswith('营养优势为当前市场样本中的相对评价。')


def test_compact_comparison_keeps_missing_evidence_empty():
    data={'note':'原提示','pairs':[{'products':[{'strengths':[],'observations':[]}]}]}
    assert task.compact_comparison_nutrition(data) == {'note':'原提示','pairs':[{'products':[{'strengths':[],'observations':[]}]}]}


def test_only_product_comparison_uses_short_display_copy():
    from services import guardian_report_service as report
    p = [dict(id='a',label='A',status='ready'), dict(id='b',label='B',status='ready')]
    nutrition = {'note':'原提示','pairs':[{'products':[{'strengths':[
        {'title':'动物蛋白','text':'原有长文案','rule_id':1,'rule_text':'原规则'}], 'observations':[]}]}]}
    with patch.object(report,'load_profiles',return_value={}), patch.object(report,'product_evidence',return_value=p), \
         patch.object(report,'compare_products',return_value=[{'status':'comparable'}]), \
         patch.object(report,'community_evidence',return_value={'items':[]}), \
         patch.object(task,'nutrition_pairs',side_effect=lambda *a:deepcopy(nutrition)):
        comparison=report.attach_report({'result':{}},{},[],scene='product_comparison')['result']['guardian_report']
        switch=report.attach_report({'result':{}},{},[],scene='switch_impact')['result']['guardian_report']
    assert comparison['feeding']['task_nutrition']['pairs'][0]['products'][0]['strengths'][0]['text'] == '动物蛋白：蛋白质量评价相对较高。'
    assert switch['feeding']['task_nutrition']['pairs'][0]['products'][0]['strengths'][0]['text'] == '原有长文案'
