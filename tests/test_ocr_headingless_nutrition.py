import json
from decimal import Decimal
from pathlib import Path

from services.orchestrator_service import output_check
from vendor.csv_mysql_labeling.src.parse_catfood_ocr import parse_ocr_json_fields
from vendor.csv_mysql_labeling.src.parse_catfood_guarantee import (
    _convert_extracted_data, _extract_guarantee_from_ocr_text,
    extract_guarantees_from_ocr_text,
)

OCR_TEXT = '''商品信息：成猫粮
产品配方
新鲜去骨鸡肉(30%)、脱水鸡肉(28%)、马铃薯、鸡脂肪、脱水全蛋、鲱鱼油。
添加物：维生素A 18000IU、维生素E 600mg。
粗蛋白(min)...........44.00%
粗脂肪(min)...........20.00%
粗纤维(max)...........1.80%
水分(max).............8.00%
粗灰分(max)...........8.50%
DHA(min).............0.50%
EPA(min).............0.30%
钙(min)..............1.50%
磷(min).............1.30%
镁(min).............0.09%
Ω-6(min)............3.30%
Ω-3(min)............0.90%
全新配方，动物源蛋白92%起
'''


def test_extract_ingredients_and_twelve_guarantees_without_cross_section_contamination():
    parsed = parse_ocr_json_fields(json.dumps({'full_text': OCR_TEXT}, ensure_ascii=False))
    assert parsed['ingredient_composition'] == '新鲜去骨鸡肉(30%)、脱水鸡肉(28%)、马铃薯、鸡脂肪、脱水全蛋、鲱鱼油'
    assert parsed['ocr_text'] == OCR_TEXT.strip()
    extracted = _extract_guarantee_from_ocr_text(OCR_TEXT)
    _, items = _convert_extracted_data(extracted, {'source_id': 1, 'ocr_text': OCR_TEXT}, Path('/tmp/food.jpg'))
    values = {x['metric_name']: (x['operator_symbol'], x['metric_value'], x['metric_unit']) for x in items}
    assert len(values) == 12
    assert values['粗蛋白'] == ('>=', Decimal('44.00'), '%')
    assert values['粗脂肪'] == ('>=', Decimal('20.00'), '%')
    assert values['粗纤维'] == ('<=', Decimal('1.80'), '%')
    assert values['水分'] == ('<=', Decimal('8.00'), '%')
    assert values['Omega-6脂肪酸'] == ('>=', Decimal('3.30'), '%')
    assert values['Omega-3脂肪酸'] == ('>=', Decimal('0.90'), '%')
    assert values['DHA'] == ('>=', Decimal('0.50'), '%')
    assert values['EPA'] == ('>=', Decimal('0.30'), '%')
    assert all(value[1] != Decimal('92') for value in values.values())
    result = output_check('ocr_formula', {'ocr_text': OCR_TEXT})
    assert result.passed and result.details['nutrition_pattern_count'] >= 2


def test_headingless_guarantees_require_multiple_consecutive_core_rows():
    assert not extract_guarantees_from_ocr_text('粗蛋白(min)........44.00%\n动物源蛋白92%')
    assert not extract_guarantees_from_ocr_text('粗蛋白44%\n这是一条宣传说明\n粗脂肪20%')
    assert not extract_guarantees_from_ocr_text('广告宣称粗蛋白44%\n广告宣称粗脂肪20%')


def test_product_formula_words_inside_name_do_not_start_ingredients():
    parsed = parse_ocr_json_fields(json.dumps({'full_text': '品名：美味产品配方猫粮\n原料组成：鸡肉、鸡油、鱼油'}, ensure_ascii=False))
    assert parsed['ingredient_composition'] == '鸡肉、鸡油、鱼油'


def test_named_guarantee_section_and_decimal_values_remain_supported():
    text = '营养成分分析保证值\n粗蛋白 ≥38.50%\n粗脂肪 ≥18.00%'
    values = {item['metric_name']: item['metric_raw_value'] for item in extract_guarantees_from_ocr_text(text)}
    assert values['粗蛋白'] == '≥38.50%'
    assert values['粗脂肪'] == '≥18.00%'
