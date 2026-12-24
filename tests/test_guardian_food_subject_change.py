"""Changing a pet's bound food must end stale food guidance, not its conversation."""
from services import miniprogram_chat_service as chat


def conversation(brand=None, product=None, formula=None):
    return {'id': 'c', 'pet_id': 'p', 'profile_id': 'p', 'profile_food_brand': brand,
            'profile_food_product': product, 'profile_food_formula_id': formula}


def test_first_turn_records_empty_food_then_binding_starts_new_food_subject():
    state = chat._default_state('c')
    assert not chat._sync_profile_food_subject(state, conversation())
    assert state['slots']['_profile_diet_signature'] == [None, None, None]
    state['primary_intent'] = 'ingredient_analysis'
    state['slots'].update({chat.ingredient_guide.SLOT: {'pet_id': 'p'},
                           'food_name': '之前没找到的粮',
                           chat.dialogue_context.SLOT: {'other_topics': ['健康咨询']}})
    assert chat._sync_profile_food_subject(state, conversation('蓝氏', '猎鸟乳鸽2.0', 290))
    assert chat.ingredient_guide.SLOT not in state['slots']
    assert 'food_name' not in state['slots']
    assert state['slots'][chat.dialogue_context.SLOT]['other_topics'] == ['健康咨询']
    assert state['slots']['_profile_diet_signature'] == ['蓝氏', '猎鸟乳鸽2.0', 290]
    assert state['primary_intent'] is None


def test_same_food_keeps_existing_guidance_and_pending_analysis():
    state = chat._default_state('c')
    pet = conversation('蓝氏', '猎鸟乳鸽2.0', 290)
    chat._sync_profile_food_subject(state, pet)
    guide = {'pet_id': 'p'}
    state['slots'][chat.ingredient_guide.SLOT] = guide
    state['slots'][chat.health_flow.STATE_KEY] = {'stage': 'pending'}
    assert not chat._sync_profile_food_subject(state, pet)
    assert state['slots'][chat.ingredient_guide.SLOT] is guide
    assert state['slots'][chat.health_flow.STATE_KEY]['stage'] == 'pending'


def test_switch_or_unbind_supersedes_old_confirmation_without_erasing_memory():
    state = chat._default_state('c')
    chat._sync_profile_food_subject(state, conversation('A', '粮A', 1))
    state['primary_intent'] = 'food_analysis'
    state['current_step'] = chat.health_flow.CONFIRM_SLOT
    old_snapshot = state['slots'][chat.health_flow.STATE_KEY] = {'stage': 'pending'}
    assert chat._sync_profile_food_subject(state, conversation('B', '粮B', 2))
    assert old_snapshot['stage'] == 'superseded'
    assert chat.health_flow.STATE_KEY not in state['slots']
    assert state['current_step'] is None
    assert chat._sync_profile_food_subject(state, conversation())
