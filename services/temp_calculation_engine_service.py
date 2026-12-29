"""Unified calculation engine adapter for isolated temporary products.

Executes the exact same protein, fat, fiber/starch, feature-input, risk-model,
and six-dimension portrait calculations in memory while keeping formal master,
feature, score, risk, and portrait tables 100% read-only.
"""

from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import pymysql

from app_config import get_feature_mysql_config, get_mysql_config
from services.fat_science_materialization_service import build_science_features
from services.fiber_science_materialization_service import build_science_payload
from services.formula_calculation_service import dependency_fingerprint, snapshot_nutrition
from services.product_portrait_summary_service import (
    DEFAULT_FEATURE_VERSION,
    PORTRAIT_VERSION,
    build_portrait,
    validated_feature_row,
)


ENGINE_VERSION = "unified-temp-engine-v1"
BASE_DIR = Path(__file__).resolve().parents[1]
FEATURE_PIPELINE_DIR = BASE_DIR / "vendor" / "feature_score_pipeline"
FEATURE_SCRIPTS_DIR = FEATURE_PIPELINE_DIR / "scripts"

DEFAULT_POSITION_WEIGHTS = [
    (1, 1, 1.2),
    (2, 3, 1.0),
    (4, 5, 0.8),
    (6, 8, 0.6),
    (9, 12, 0.4),
    (13, 9999, 0.2),
]

DEFAULT_FAT_SCORE_RANGES = {
    "animal_fat_load_score_raw": (0.0, 4.0),
    "plant_fat_interference_score_raw": (0.0, 3.0),
    "fish_oil_load_score_raw": (0.0, 2.0),
    "fish_source_score_raw": (0.0, 2.0),
    "antioxidant_protection_score_raw": (0.0, 4.0),
    "micronutrient_support_score_raw": (0.0, 3.0),
    "omega3_score_raw": (0.0, 4.0),
    "omega6_animal_score_raw": (0.0, 4.0),
    "omega6_plant_score_raw": (0.0, 3.0),
    "omega6_score_raw": (0.0, 4.0),
    "fat_mix_complexity_score_raw": (0.0, 3.0),
}

EXPLICIT_FISH_OIL_KEYWORDS = (
    "鱼油", "三文鱼油", "鲑鱼油", "鳕鱼油", "鱈鱼油", "沙丁鱼油",
    "凤尾鱼油", "鲱鱼油", "金枪鱼油", "明太鱼油", "海洋鱼油", "深海鱼油",
    "磷虾油", "虾油",
)
FISH_SOURCE_KEYWORDS = (
    "鱼类脂肪", "三文鱼", "鳕鱼", "鱈鱼", "鲱鱼", "沙丁鱼", "凤尾鱼",
    "金枪鱼", "鲭鱼", "比目鱼", "白鱼", "明太鱼", "海鱼", "磷虾", "磷虾粉",
)
ANIMAL_FAT_KEYWORDS = (
    "鸡油", "鸡脂", "鸡脂肪", "鸭油", "鸭脂", "鸭脂肪", "牛油", "牛脂", "牛脂肪",
    "羊油", "羊脂", "羊脂肪", "猪油", "猪脂", "猪脂肪", "鹅油", "鹅脂", "鹅脂肪",
    "动物脂肪", "动物油", "磷虾油", "虾油", "磷虾粉",
)
PLANT_FAT_KEYWORDS = (
    "植物脂肪", "植物油", "亚麻籽油", "亚麻籽", "椰子油", "葵花籽油",
    "葵花油", "菜籽油", "芥花油", "芥花籽油", "大豆油", "豆油",
    "玉米油", "橄榄油", "紫苏籽油", "紫苏籽", "海藻油",
)


def _ensure_feature_paths() -> None:
    for path in (FEATURE_PIPELINE_DIR, FEATURE_SCRIPTS_DIR):
        text = str(path)
        if text not in sys.path:
            sys.path.insert(0, text)


def _json_obj(value: Any, default: Any = None) -> Any:
    if value in (None, ""):
        return {} if default is None else default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError):
        return {} if default is None else default


def _safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _round_num(value: Any, digits: int = 4) -> float | None:
    num = _safe_float(value)
    return round(num, digits) if num is not None else None


def _position_weight(position: Any, rules: list[tuple[int, int, float]], unknown: float) -> float:
    try:
        rank = int(position)
    except (TypeError, ValueError):
        return unknown
    return next((weight for start, end, weight in rules if start <= rank <= end), unknown)


def _load_scoring_configs() -> tuple[list[tuple[int, int, float]], float, dict[str, tuple[float, float]]]:
    rules = list(DEFAULT_POSITION_WEIGHTS)
    unknown = 0.5
    fat_ranges = dict(DEFAULT_FAT_SCORE_RANGES)
    try:
        with pymysql.connect(**get_mysql_config(), cursorclass=pymysql.cursors.DictCursor, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT rank_start, rank_end, position_weight, is_unknown
                    FROM catfood_score_position_weight_config
                    WHERE active=1 AND config_version='v1' AND domain_code='global'
                    ORDER BY is_unknown, rank_start
                    """
                )
                pos_rows = cur.fetchall() or []
                configured = []
                for row in pos_rows:
                    if row.get("is_unknown"):
                        unknown = float(row["position_weight"])
                    else:
                        configured.append(
                            (int(row["rank_start"]), int(row["rank_end"]), float(row["position_weight"]))
                        )
                if configured:
                    rules = configured

                cur.execute(
                    """
                    SELECT dimension_code, range_min, range_max
                    FROM catfood_score_enum_config
                    WHERE active=1 AND config_version='v1' AND domain_code='fat'
                      AND range_min IS NOT NULL AND range_max IS NOT NULL
                    """
                )
                key_map = {key.replace("_score_raw", ""): key for key in fat_ranges}
                for row in cur.fetchall() or []:
                    key = key_map.get(str(row.get("dimension_code") or ""))
                    if key:
                        fat_ranges[key] = (float(row["range_min"]), float(row["range_max"]))
    except Exception:
        pass
    return rules, unknown, fat_ranges


def _extract_nutrition_metric(nutrition: dict[str, Any], metric_name: str) -> tuple[float | None, str | None, str | None]:
    candidates = [
        item
        for item in (nutrition or {}).values()
        if isinstance(item, dict) and str(item.get("metric_name") or "").strip() == metric_name
    ]
    if not candidates:
        return None, None, None
    candidates.sort(key=lambda row: str(row.get("basis") or "") == "干物质", reverse=True)
    chosen = candidates[0]
    return _safe_float(chosen.get("value")), chosen.get("unit"), chosen.get("operator")


def _main_protein_form(forms: list[str]) -> str | None:
    if not forms:
        return None
    leading = forms[:3]
    if "鲜肉" in leading and "冻肉" in leading:
        return "鲜肉/冻肉为主"
    mapping = {
        "鲜肉": "鲜肉为主",
        "冻肉": "冻肉为主",
        "肉粉": "肉粉为主",
        "水解蛋白": "水解蛋白为主",
    }
    return mapping.get(forms[0], forms[0])


def _protein_complexity(animal_sources: list[str], protein_items: list[dict[str, Any]]) -> str:
    source_count = len(animal_sources)
    if source_count <= 1:
        if len(protein_items) <= 1:
            return "单一来源"
        return "同类双源" if len(protein_items) == 2 else "同类多源"
    families = {
        str(item.get("ingredient_family") or "")
        for item in protein_items
        if item.get("ingredient_family")
    }
    if len(families) <= 1:
        return "同类双源" if source_count == 2 else "同类多源"
    return "跨类双源" if source_count == 2 else "跨类多源"


def _build_protein_aggregate_row(
    *,
    temp_formula_id: int,
    product_key: str,
    brand_name: str,
    product_name: str,
    effective_items: list[dict[str, Any]],
    science_profiles: dict[str, dict[str, Any]],
    nutrition: dict[str, Any],
    position_rules: list[tuple[int, int, float]],
    unknown_weight: float,
) -> dict[str, Any]:
    protein_items = []
    for item in effective_items:
        sid = str(item.get("standard_ingredient_id") or "")
        prof = science_profiles.get(sid) or item.get("science_profile") or {}
        if prof.get("science_status") == "active" and prof.get("nutrition_category") == "protein":
            enriched = dict(item)
            enriched["_science_domain"] = _json_obj(prof.get("domain_attributes_json"), {})
            protein_items.append(enriched)

    animal_items = [item for item in protein_items if item.get("source_type") != "plant"]
    plant_items = [item for item in protein_items if item.get("source_type") == "plant"]
    animal_sources = list(
        dict.fromkeys(
            str(item.get("animal_source") or "").strip()
            for item in animal_items
            if str(item.get("animal_source") or "").strip()
        )
    )
    form_labels = {
        "fresh": "鲜肉",
        "frozen": "冻肉",
        "meal": "肉粉",
        "hydrolyzed": "水解蛋白",
        "concentrate": "浓缩蛋白",
        "isolate": "分离蛋白",
        "other": "其他蛋白",
    }
    forms = [
        form_labels.get(str((item.get("_science_domain") or {}).get("protein_form") or item.get("protein_form") or ""))
        for item in animal_items
    ]
    forms = [form for form in forms if form]
    main_form = _main_protein_form(forms)
    secondary_forms = list(dict.fromkeys(forms[1:]))
    plant_forms = [
        str((item.get("_science_domain") or {}).get("plant_protein_form") or item.get("protein_form") or "")
        for item in plant_items
    ]
    if not plant_items:
        plant_interference = "无植物蛋白"
    elif len(plant_items) > 1:
        plant_interference = "3级｜多源植物蛋白补强型"
    elif any(form in {"concentrate", "isolate"} for form in plant_forms):
        plant_interference = "2级｜单一高浓缩型植物蛋白"
    else:
        plant_interference = "1级｜单一温和型植物蛋白"

    hydrolyzed_count = sum(form == "水解蛋白" for form in forms)
    hydrolyzed_role = "主要出现" if forms and forms[0] == "水解蛋白" else "少量辅助" if hydrolyzed_count else None
    protein_weights = [_position_weight(item.get("position"), position_rules, unknown_weight) for item in protein_items]
    animal_weights = [_position_weight(item.get("position"), position_rules, unknown_weight) for item in animal_items]
    plant_weights = [_position_weight(item.get("position"), position_rules, unknown_weight) for item in plant_items]
    crude_protein_val, crude_protein_unit, _ = _extract_nutrition_metric(nutrition, "粗蛋白")

    return {
        "formula_id": int(temp_formula_id),
        "source_id": int(temp_formula_id),
        "product_key": product_key,
        "brand_name": brand_name,
        "product_name": product_name,
        "animal_sources": "、".join(animal_sources) or None,
        "animal_source_level1_categories": "、".join(
            list(dict.fromkeys(str(item.get("ingredient_family") or "") for item in animal_items if item.get("ingredient_family")))
        ) or None,
        "animal_source_level2_sources": "、".join(animal_sources) or None,
        "protein_source_details": "、".join(
            list(dict.fromkeys(str(item.get("standard_name") or item.get("raw_name") or "") for item in protein_items if item.get("standard_name") or item.get("raw_name")))
        ) or None,
        "primary_meat_source_species": animal_sources[0] if animal_sources else None,
        "secondary_meat_source_species": "、".join(animal_sources[1:]) or None,
        "primary_meat_source_type": forms[0] if forms else None,
        "secondary_meat_source_type": "、".join(secondary_forms) or None,
        "meat_source_complexity": _protein_complexity(animal_sources, protein_items),
        "main_protein_form": main_form,
        "secondary_protein_form": "、".join(secondary_forms) or None,
        "hydrolyzed_protein_role": hydrolyzed_role,
        "plant_protein_interference": plant_interference,
        "plant_protein_labels": "、".join(
            list(dict.fromkeys(str(item.get("standard_name") or item.get("raw_name") or "") for item in plant_items if item.get("standard_name") or item.get("raw_name")))
        ) or None,
        "guarantee_crude_protein_value": crude_protein_val,
        "guarantee_crude_protein_unit": crude_protein_unit,
        "protein_position_weight": round(sum(protein_weights) / len(protein_weights), 4) if protein_weights else unknown_weight,
        "main_protein_position_weight": round(animal_weights[0], 4) if animal_weights else unknown_weight,
        "secondary_protein_position_weight": round(sum(animal_weights[1:]) / len(animal_weights[1:]), 4) if len(animal_weights) > 1 else unknown_weight,
        "plant_protein_position_weight": round(sum(plant_weights) / len(plant_weights), 4) if plant_weights else unknown_weight,
    }


def _score_protein_in_memory(protein_agg_row: dict[str, Any], feature_engine=None) -> dict[str, Any]:
    _ensure_feature_paths()
    import pandas as pd
    from vendor.feature_score_pipeline.scripts import protein_score1

    df = pd.DataFrame([protein_agg_row])
    label_maps = protein_score1.DEFAULT_LABEL_SCORE_MAPS
    quality_weights = protein_score1.PROTEIN_QUALITY_WEIGHTS
    pressure_weights = protein_score1.PROTEIN_PRESSURE_WEIGHTS
    if feature_engine is not None:
        try:
            label_maps, quality_weights, pressure_weights = protein_score1.load_score_config(feature_engine)
        except Exception:
            pass
    scored_df = protein_score1.add_score_columns(
        df,
        label_score_maps=label_maps,
        quality_weights=quality_weights,
        pressure_weights=pressure_weights,
    )
    if scored_df.empty:
        return {"protein_quality_score": 0.5, "protein_structure_score": 0.5}
    record = scored_df.iloc[0].to_dict()
    return {
        **protein_agg_row,
        **record,
        "protein_quality_score": _round_num(record.get("protein_quality_score"), 3),
        "protein_structure_score": _round_num(record.get("protein_structure_score"), 3),
    }


def _split_csv_items(text: Any) -> list[str]:
    if not text:
        return []
    cleaned = str(text).replace("，", ",").replace("、", ",").replace("；", ",").replace("|", ",")
    return [part.strip() for part in cleaned.split(",") if part.strip()]


def _contains_any(text: str, keywords: tuple[str, ...]) -> bool:
    return any(kw in text for kw in keywords)


def _score_fat_in_memory(
    *,
    fat_features: dict[str, Any],
    effective_items: list[dict[str, Any]],
    nutrition: dict[str, Any],
    position_rules: list[tuple[int, int, float]],
    unknown_weight: float,
    fat_ranges: dict[str, tuple[float, float]],
) -> dict[str, Any]:
    """Mirror fat_score1.py scoring formulas in memory without touching DB tables."""
    pos_by_name: dict[str, int] = {}
    for item in effective_items:
        pos = int(item.get("position") or 0)
        if pos <= 0:
            continue
        for key in (item.get("standard_name"), item.get("raw_name"), item.get("normalized_name")):
            text = str(key or "").strip()
            if text and text not in pos_by_name:
                pos_by_name[text] = pos

    def _item_weight(name: str) -> float:
        pos = pos_by_name.get(name)
        if pos is None:
            for k, v in pos_by_name.items():
                if name in k or k in name:
                    pos = v
                    break
        return _position_weight(pos, position_rules, unknown_weight)

    def _weighted(items_text: Any, base_fn) -> float:
        total = 0.0
        for item in _split_csv_items(items_text):
            base = base_fn(item)
            if base > 0:
                total += base * _item_weight(item)
        return total

    fat_sources = str(fat_features.get("fat_sources") or "")
    fat_source_types = str(fat_features.get("fat_source_types") or "")
    antiox_sources = str(fat_features.get("antioxidant_sources") or "")
    micro_sources = str(fat_features.get("micronutrient_sources") or "")
    omega3_sources = str(fat_features.get("omega3_sources") or "")
    omega6_sources = str(fat_features.get("omega6_sources") or "")

    combined_fat_text = " ".join([fat_sources, omega3_sources, omega6_sources])
    has_explicit_fish_oil = _contains_any(combined_fat_text, EXPLICIT_FISH_OIL_KEYWORDS)
    has_fish_source = _contains_any(combined_fat_text, FISH_SOURCE_KEYWORDS)
    has_animal_fat = (
        "动物脂肪" in fat_source_types
        or _contains_any(combined_fat_text, ANIMAL_FAT_KEYWORDS)
    )
    has_plant_fat = (
        "植物脂肪" in fat_source_types
        or _contains_any(combined_fat_text, PLANT_FAT_KEYWORDS)
    )

    def animal_fat_base(item: str) -> float:
        if _contains_any(item, ("鸡油", "鸭油", "牛油", "羊油", "猪油", "鹅油")):
            return 2.0
        if _contains_any(item, ("磷虾油", "虾油")):
            return 1.4
        if "磷虾粉" in item:
            return 0.8
        if _contains_any(item, ("动物脂肪", "动物油", "鸡脂", "鸭脂", "牛脂", "羊脂", "猪脂", "鹅脂")):
            return 1.8
        return 0.0

    def plant_fat_base(item: str) -> float:
        if _contains_any(item, ("植物脂肪", "植物油")):
            return 1.2
        if _contains_any(item, ("大豆油", "豆油", "玉米油", "菜籽油", "芥花油", "葵花籽油", "葵花油")):
            return 1.0
        if _contains_any(item, ("亚麻籽油", "亚麻籽", "紫苏籽油", "紫苏籽", "橄榄油", "海藻油")):
            return 0.8
        if "椰子油" in item:
            return 0.9
        return 0.0

    def fish_oil_base(item: str) -> float:
        return 2.0 if _contains_any(item, EXPLICIT_FISH_OIL_KEYWORDS) else 0.0

    def fish_source_base(item: str) -> float:
        if "鱼类脂肪" in item:
            return 1.2
        return 1.0 if _contains_any(item, FISH_SOURCE_KEYWORDS) else 0.0

    def omega3_base(item: str) -> float:
        if _contains_any(item, EXPLICIT_FISH_OIL_KEYWORDS):
            return 2.0
        if "鱼类脂肪" in item:
            return 1.1
        if _contains_any(item, FISH_SOURCE_KEYWORDS) or "海洋" in item:
            return 0.9
        if _contains_any(item, ("亚麻籽", "紫苏", "奇亚籽", "藻油")):
            return 0.8
        return 0.0

    def omega6_animal_base(item: str) -> float:
        if _contains_any(item, ("鸡油", "鸭油", "牛油", "羊油", "猪油", "鹅油")):
            return 2.0
        if _contains_any(item, ("动物脂肪", "动物油", "鸡脂", "鸭脂", "牛脂", "羊脂", "猪脂", "鹅脂")):
            return 1.8
        return 0.0

    def omega6_plant_base(item: str) -> float:
        if _contains_any(item, ("植物脂肪", "植物油")):
            return 1.5
        if _contains_any(item, ("大豆油", "豆油", "玉米油", "菜籽油", "芥花油", "葵花籽油", "葵花油")):
            return 1.4
        if _contains_any(item, ("亚麻籽油", "亚麻籽", "紫苏籽油", "紫苏籽", "橄榄油")):
            return 0.8
        if _contains_any(item, ("椰子油", "海藻油")):
            return 0.6
        return 0.0

    def norm_val(raw: float, key: str) -> float:
        lower, upper = fat_ranges.get(key, (0.0, 1.0))
        width = max(float(upper) - float(lower), 1e-9)
        return max(0.0, min(1.0, (float(raw) - float(lower)) / width))

    animal_fat_raw = _weighted(fat_sources, animal_fat_base)
    plant_fat_raw = _weighted(fat_sources, plant_fat_base)
    fish_oil_raw = _weighted(fat_sources, fish_oil_base)
    if has_explicit_fish_oil and not _contains_any(fat_sources, EXPLICIT_FISH_OIL_KEYWORDS):
        fish_oil_raw += 1.0
    fish_source_raw = _weighted(fat_sources, fish_source_base)
    if has_fish_source and not has_explicit_fish_oil and fish_source_raw == 0:
        fish_source_raw += 0.8
    antiox_raw = _weighted(antiox_sources, lambda x: 1.0 if x else 0.0)
    micro_raw = _weighted(micro_sources, lambda x: 0.5 if ("矿物质" in x or "微量元素" in x) else 0.3)

    omega3_raw = _weighted(omega3_sources, omega3_base)
    if has_explicit_fish_oil and not _contains_any(omega3_sources, EXPLICIT_FISH_OIL_KEYWORDS):
        omega3_raw += 1.4
    elif has_fish_source and omega3_raw == 0:
        omega3_raw += 0.7

    omega6_animal_raw = _weighted(omega6_sources, omega6_animal_base)
    if omega6_animal_raw == 0 and has_animal_fat:
        omega6_animal_raw += 0.7 * _weighted(fat_sources, omega6_animal_base)

    omega6_plant_raw = _weighted(omega6_sources, omega6_plant_base)
    if omega6_plant_raw == 0 and has_plant_fat:
        omega6_plant_raw += 0.7 * _weighted(fat_sources, omega6_plant_base)

    omega6_raw = 0.7 * omega6_animal_raw + 0.3 * omega6_plant_raw

    fat_type_count = int(has_animal_fat) + int(has_plant_fat) + int(has_explicit_fish_oil or has_fish_source)
    mix_raw = 1.0 if fat_type_count <= 1 else (2.0 if fat_type_count == 2 else 3.0)

    animal_fat_score = norm_val(animal_fat_raw, "animal_fat_load_score_raw")
    plant_fat_score = norm_val(plant_fat_raw, "plant_fat_interference_score_raw")
    antiox_score = norm_val(antiox_raw, "antioxidant_protection_score_raw")
    micro_score = norm_val(micro_raw, "micronutrient_support_score_raw")
    omega3_score = norm_val(omega3_raw, "omega3_score_raw")
    omega6_score = norm_val(omega6_raw, "omega6_score_raw")
    mix_score = norm_val(mix_raw, "fat_mix_complexity_score_raw")

    omega_imbalance_score = 0.65 * omega6_score + 0.35 * (1.0 - omega3_score)
    fat_oily_score = 0.70 * animal_fat_score + 0.30 * plant_fat_score
    fat_regulation_score = (
        0.35 * antiox_score
        + 0.25 * micro_score
        + 0.30 * omega3_score
        + 0.10 * (1.0 - omega6_score)
    )
    fat_score = (
        0.50 * fat_oily_score
        + 0.35 * omega_imbalance_score
        + 0.15 * mix_score
    )

    if fat_type_count >= 3:
        fat_structure_type = "动物+植物+鱼油复合脂肪型"
    elif has_animal_fat and has_plant_fat:
        fat_structure_type = "动物+植物复合脂肪型"
    elif has_animal_fat and (has_explicit_fish_oil or has_fish_source):
        fat_structure_type = "动物脂肪+海洋鱼油型"
    elif has_animal_fat:
        fat_structure_type = "动物脂肪主导型"
    elif has_plant_fat:
        fat_structure_type = "植物油脂主导型"
    elif has_explicit_fish_oil or has_fish_source:
        fat_structure_type = "海洋鱼油主导型"
    else:
        fat_structure_type = "未识别明确脂肪来源"

    tags = []
    if animal_fat_score >= 0.70:
        tags.append("动物脂肪负担偏高")
    if plant_fat_score >= 0.70:
        tags.append("植物油脂干扰偏高")
    if omega6_score >= 0.70:
        tags.append("Omega-6压力偏高")
    if omega3_score <= 0.30:
        tags.append("Omega-3支持不足")
    if omega_imbalance_score >= 0.70:
        tags.append("Omega脂肪酸比例偏失衡")
    if mix_score >= 0.70:
        tags.append("脂肪来源较复杂")
    if fat_regulation_score <= 0.30:
        tags.append("脂肪调节支持不足")
    if not tags:
        tags.append("暂无明显脂肪结构风险")

    crude_fat_val, crude_fat_unit, crude_fat_op = _extract_nutrition_metric(nutrition, "粗脂肪")
    return {
        **fat_features,
        "guarantee_crude_fat_value": crude_fat_val,
        "guarantee_crude_fat_unit": crude_fat_unit,
        "guarantee_crude_fat_operator": crude_fat_op,
        "fat_structure_type": fat_structure_type,
        "fat_reason_tags": ",".join(tags),
        "animal_fat_load_score": round(animal_fat_score, 3),
        "plant_fat_interference_score": round(plant_fat_score, 3),
        "omega3_score": round(omega3_score, 3),
        "omega6_score": round(omega6_score, 3),
        "omega_imbalance_score": round(omega_imbalance_score, 3),
        "fat_mix_complexity_score": round(mix_score, 3),
        "fat_oily_score": round(fat_oily_score, 3),
        "fat_regulation_score": round(fat_regulation_score, 3),
        "fat_score": round(fat_score, 3),
    }


def _score_fiber_in_memory(main_ingredient_text: str, fiber_payload: dict[str, Any]) -> dict[str, Any]:
    _ensure_feature_paths()
    from vendor.feature_score_pipeline.scripts import fiber_remark_score

    try:
        with pymysql.connect(**get_mysql_config(), autocommit=True) as conn:
            fiber_remark_score.load_editable_score_config(conn)
    except Exception:
        pass

    feature_json = fiber_payload.get("ingredient_feature_json") or {}
    computed = fiber_remark_score.compute_scores(main_ingredient_text or "", feature_json)
    starch_items = fiber_payload.get("starch_ingredients_json") or []
    starch_score = _safe_float(computed.get("starch_burden_score"))
    if starch_score is None:
        starch_score = round(
            min(5.0, sum(float(item.get("weighted_score") or 0.0) for item in starch_items)),
            4,
        )
    return {
        **computed,
        "starch_burden_score": round(float(starch_score or 0.0), 4),
        "p_form_score": _round_num(computed.get("p_form_score"), 4) or 0.0,
        "p_bulk_score": _round_num(computed.get("p_bulk_score"), 4) or 0.0,
        "p_buffer_score": _round_num(computed.get("p_buffer_score"), 4) or 0.0,
        "p_total_score": _round_num(computed.get("p_total_score"), 4) or 0.0,
        "q_feed_score": _round_num(computed.get("q_feed_score"), 4) or 0.0,
        "q_scfa_score": _round_num(computed.get("q_scfa_score"), 4) or 0.0,
        "q_total_score": _round_num(computed.get("q_total_score"), 4) or 0.0,
        "p_level": computed.get("p_level"),
        "q_level": computed.get("q_level"),
        "pq_combo_name": computed.get("pq_combo_name"),
    }


def _score_risks_in_memory(
    *,
    temp_formula_id: int,
    temp_fingerprint_id: str,
    product_key: str,
    brand_name: str,
    product_name: str,
    wide_row: dict[str, Any],
    feature_engine=None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None]:
    """Evaluate soft_stool & black_chin relative risks against the formal reference pool (read-only)."""
    _ensure_feature_paths()
    import pandas as pd

    risks: list[dict[str, Any]] = []
    soft_row_dict: dict[str, Any] | None = None
    black_row_dict: dict[str, Any] | None = None

    if feature_engine is None:
        return risks, soft_row_dict, black_row_dict

    target_base = {
        "formula_id": int(temp_formula_id),
        "sku_id": product_key,
        "sku_name": product_name,
        "brand_name": brand_name,
        "batch_id": f"temp-{temp_fingerprint_id}",
        "data_type": "temporary",
        "protein_score": float(wide_row.get("protein_structure_score") or 0.0),
        "protein_quality_score": float(wide_row.get("protein_quality_score") or 0.0),
        "carb_score": float(wide_row.get("starch_burden_score") or 0.0),
        "fiber_score": float(wide_row.get("p_total_score") or 0.0),
        "fat_score": float(wide_row.get("fat_score") or 0.0),
        "prebiotic_score": float(wide_row.get("q_feed") or 0.0),
        "antioxidant_score": float(wide_row.get("fat_regulation_score") or 0.0),
        "p_buffer": float(wide_row.get("p_buffer") or 0.0),
        "p_buffer_score": float(wide_row.get("p_buffer") or 0.0),
        "p_form_score": float(wide_row.get("p_form_score") or 0.0),
        "p_bulk_score": float(wide_row.get("p_bulk_score") or 0.0),
        "q_feed": float(wide_row.get("q_feed") or 0.0),
        "q_feed_score": float(wide_row.get("q_feed") or 0.0),
        "q_scfa": float(wide_row.get("q_scfa") or 0.0),
        "q_scfa_score": float(wide_row.get("q_scfa") or 0.0),
        "fat_regulation_score": float(wide_row.get("fat_regulation_score") or 0.0),
        "omega_imbalance_score": float(wide_row.get("omega_imbalance_score") or 0.0),
        "fat_oily_score": float(wide_row.get("fat_oily_score") or 0.0),
        "fat_mix_complexity_score": float(wide_row.get("fat_mix_complexity_score") or 0.0),
        "fat_structure_type": wide_row.get("fat_structure_type") or "",
        "fat_reason_tags": wide_row.get("fat_reason_tags") or "",
    }

    def _parse_tags(val: Any) -> list[str]:
        if isinstance(val, list):
            return [str(v) for v in val[:5]]
        if not val:
            return []
        try:
            parsed = json.loads(str(val))
            if isinstance(parsed, list):
                return [str(v) for v in parsed[:5]]
        except ValueError:
            pass
        return [s.strip() for s in re.split(r"[,，、;；]+", str(val)) if s.strip()][:5]

    try:
        from vendor.feature_score_pipeline import soft_risk_done

        ref_ver = soft_risk_done.get_active_reference_pool_version(feature_engine, DEFAULT_FEATURE_VERSION)
        ref_df = soft_risk_done.load_reference_pool(feature_engine, ref_ver, DEFAULT_FEATURE_VERSION)
        current_pool_df = soft_risk_done.load_sku_feature_input(feature_engine, DEFAULT_FEATURE_VERSION)
        target_df = pd.DataFrame([{**target_base, "feature_version": DEFAULT_FEATURE_VERSION}])
        scored = soft_risk_done.calculate_scores(target_df, ref_df, current_pool_df=current_pool_df)
        brand_stats = soft_risk_done.load_brand_symptom_stats(feature_engine, symptom_type="soft_stool")
        scored = soft_risk_done.attach_brand_symptom(scored, brand_stats)
        final_df = soft_risk_done.finalize_result(scored, ref_ver, DEFAULT_FEATURE_VERSION)
        if not final_df.empty:
            soft_row_dict = {
                k: (None if pd.isna(v) else (v.item() if hasattr(v, "item") else v))
                for k, v in final_df.iloc[0].to_dict().items()
            }
            risks.append(
                {
                    "kind": "soft_stool",
                    "model_version": str(soft_row_dict.get("score_model_version") or "SOFT_STOOL_M2_PQ_NO_G_FAT_B"),
                    "reference_pool_version": str(soft_row_dict.get("reference_pool_version") or ref_ver),
                    "relative_risk_level": soft_row_dict.get("current_pool_risk_level"),
                    "percentile": _round_num(soft_row_dict.get("current_pool_percentile"), 4),
                    "reason_tags": _parse_tags(soft_row_dict.get("main_reason_tags")),
                    "support_reason_tags": _parse_tags(soft_row_dict.get("support_reason_tags")),
                    "fat_detail_tags": _parse_tags(soft_row_dict.get("fat_detail_tags")),
                    "note": "相对于模型参考池的结构风险，不是患病概率或病因。",
                }
            )
    except Exception:
        pass

    try:
        from vendor.feature_score_pipeline import black_risk_done

        ref_ver = black_risk_done.get_active_reference_pool_version(feature_engine)
        ref_df = black_risk_done.load_reference_pool(feature_engine, ref_ver, "v1")
        current_pool_df = black_risk_done.load_sku_feature_input(feature_engine, "v1")
        target_df = pd.DataFrame([{**target_base, "feature_version": "v1"}])
        scored = black_risk_done.calculate_scores(target_df, ref_df, current_pool_df=current_pool_df)
        brand_stats = black_risk_done.load_brand_symptom_stats(feature_engine, symptom_type="black_chin")
        scored = black_risk_done.attach_brand_symptom(scored, brand_stats)
        final_df = black_risk_done.finalize_result(scored, ref_ver, "v1")
        if not final_df.empty:
            black_row_dict = {
                k: (None if pd.isna(v) else (v.item() if hasattr(v, "item") else v))
                for k, v in final_df.iloc[0].to_dict().items()
            }
            risks.append(
                {
                    "kind": "black_chin",
                    "model_version": str(black_row_dict.get("score_model_version") or "BLACK_CHIN_M2_FAT_OMEGA_FAT_B"),
                    "reference_pool_version": str(black_row_dict.get("reference_pool_version") or ref_ver),
                    "relative_risk_level": black_row_dict.get("current_pool_risk_level"),
                    "percentile": _round_num(black_row_dict.get("current_pool_percentile"), 4),
                    "reason_tags": _parse_tags(black_row_dict.get("main_reason_tags")),
                    "support_reason_tags": _parse_tags(black_row_dict.get("support_reason_tags")),
                    "fat_detail_tags": _parse_tags(black_row_dict.get("fat_detail_tags")),
                    "note": "相对于模型参考池的结构风险，不是患病概率或病因。",
                }
            )
    except Exception:
        pass

    return risks, soft_row_dict, black_row_dict


def _build_feature_engine():
    try:
        from sqlalchemy import create_engine

        cfg = get_feature_mysql_config()
        url = (
            f"mysql+pymysql://{cfg['user']}:{cfg.get('password') or ''}"
            f"@{cfg['host']}:{cfg['port']}/{cfg['database']}?charset={cfg.get('charset', 'utf8mb4')}"
        )
        return create_engine(url, future=True)
    except Exception:
        return None


def compute_temp_formula_bundle(
    *,
    temp_formula_id: int,
    temp_fingerprint_id: str,
    brand_name: str,
    product_name: str,
    raw_ingredient_composition: str,
    mapping_result: dict[str, Any],
    nutrition: dict[str, Any],
    input_fingerprint: str,
    dep_fingerprint: str | None = None,
    use_feature_db: bool = True,
) -> dict[str, Any]:
    """Run the unified calculation engine in memory for one temporary formula.

    Zero writes to any formal table. Produces a portrait, feature vector,
    wide score row, risk evaluations, and material role evidence 100% compatible
    with formal product comparison.
    """
    position_rules, unknown_weight, fat_ranges = _load_scoring_configs()
    effective_items = list(mapping_result.get("effective_items") or [])
    science_profiles = dict(mapping_result.get("science_profiles") or {})
    main_ingredient_text = str(mapping_result.get("main_ingredient_text") or raw_ingredient_composition or "")
    product_key = f"temp://{temp_fingerprint_id}"

    feature_engine = _build_feature_engine() if use_feature_db else None
    try:
        # 1. Protein aggregate + protein score
        protein_agg = _build_protein_aggregate_row(
            temp_formula_id=temp_formula_id,
            product_key=product_key,
            brand_name=brand_name,
            product_name=product_name,
            effective_items=effective_items,
            science_profiles=science_profiles,
            nutrition=nutrition,
            position_rules=position_rules,
            unknown_weight=unknown_weight,
        )
        protein_scored = _score_protein_in_memory(protein_agg, feature_engine=feature_engine)

        # 2. Fat science features + fat score
        fat_features = build_science_features(effective_items, science_profiles)
        fat_scored = _score_fat_in_memory(
            fat_features=fat_features,
            effective_items=effective_items,
            nutrition=nutrition,
            position_rules=position_rules,
            unknown_weight=unknown_weight,
            fat_ranges=fat_ranges,
        )

        # 3. Fiber + starch science payload + fiber score
        fiber_payload = build_science_payload(effective_items, science_profiles, main_ingredient_text)
        fiber_scored = _score_fiber_in_memory(main_ingredient_text, fiber_payload)

        # 4. Unified wide score row & feature vector
        wide_row = {
            "id": int(temp_formula_id),
            "formula_id": int(temp_formula_id),
            "temp_formula_id": int(temp_formula_id),
            "temp_fingerprint_id": temp_fingerprint_id,
            "product_key": product_key,
            "sku_id": product_key,
            "brand": brand_name,
            "brand_name": brand_name,
            "product_name": product_name,
            "sku_name": product_name,
            "feature_version": DEFAULT_FEATURE_VERSION,
            "protein_quality_score": _round_num(protein_scored.get("protein_quality_score"), 4),
            "protein_structure_score": _round_num(protein_scored.get("protein_structure_score"), 4),
            "protein_score": _round_num(protein_scored.get("protein_structure_score"), 4),
            "fat_score": _round_num(fat_scored.get("fat_score"), 4),
            "fat_oily_score": _round_num(fat_scored.get("fat_oily_score"), 4),
            "fat_regulation_score": _round_num(fat_scored.get("fat_regulation_score"), 4),
            "omega_imbalance_score": _round_num(fat_scored.get("omega_imbalance_score"), 4),
            "fat_mix_complexity_score": _round_num(fat_scored.get("fat_mix_complexity_score"), 4),
            "fat_structure_type": fat_scored.get("fat_structure_type"),
            "fat_reason_tags": fat_scored.get("fat_reason_tags"),
            "starch_burden_score": _round_num(fiber_scored.get("starch_burden_score"), 4),
            "carb_score": _round_num(fiber_scored.get("starch_burden_score"), 4),
            "p_form_score": _round_num(fiber_scored.get("p_form_score"), 4),
            "p_bulk_score": _round_num(fiber_scored.get("p_bulk_score"), 4),
            "p_buffer": _round_num(fiber_scored.get("p_buffer_score"), 4),
            "p_total_score": _round_num(fiber_scored.get("p_total_score"), 4),
            "fiber_score": _round_num(fiber_scored.get("p_total_score"), 4),
            "q_feed": _round_num(fiber_scored.get("q_feed_score"), 4),
            "q_scfa": _round_num(fiber_scored.get("q_scfa_score"), 4),
            "q_total_score": _round_num(fiber_scored.get("q_total_score"), 4),
            "prebiotic_score": _round_num(fiber_scored.get("q_feed_score"), 4),
            "antioxidant_score": _round_num(fat_scored.get("fat_regulation_score"), 4),
            "p_level": fiber_scored.get("p_level"),
            "q_level": fiber_scored.get("q_level"),
            "pq_combo_name": fiber_scored.get("pq_combo_name"),
        }

        # 5. Risk models against formal reference pool (read-only)
        risks, soft_row, black_row = _score_risks_in_memory(
            temp_formula_id=temp_formula_id,
            temp_fingerprint_id=temp_fingerprint_id,
            product_key=product_key,
            brand_name=brand_name,
            product_name=product_name,
            wide_row=wide_row,
            feature_engine=feature_engine,
        )
    finally:
        if feature_engine is not None:
            try:
                feature_engine.dispose()
            except Exception:
                pass

    # 6. Six-dimension portrait (exact same schema as formal portraits)
    if dep_fingerprint is None:
        try:
            dep_fingerprint = dependency_fingerprint()
        except Exception:
            dep_fingerprint = ENGINE_VERSION

    features = validated_feature_row(wide_row)
    portrait = build_portrait(features)
    portrait["calculation_version"] = dep_fingerprint
    portrait["is_temporary"] = True
    portrait["temp_fingerprint_id"] = temp_fingerprint_id
    portrait["result_stage"] = "temporary"

    quality_flags = ["temporary_product"]
    if int(mapping_result.get("virtual_ingredient_count") or 0) > 0:
        quality_flags.append("virtual_ingredient_proxy")
    estimates = (fiber_payload.get("ingredient_feature_json") or {}).get("compound_estimates") or []
    if estimates:
        quality_flags.append("estimated_compound_fraction")
    if not nutrition:
        quality_flags.append("nutrition_incomplete")
    portrait["quality_flags"] = list(quality_flags)

    canonical_nutrition = snapshot_nutrition({"nutrition_json": nutrition or {}})
    material_role_evidence = {
        "raw_ingredient_text": raw_ingredient_composition or main_ingredient_text,
        "ingredient_items": [
            {
                "position": item["position"],
                "raw_name": item["raw_name"],
                "standard_ingredient_id": item.get("standard_ingredient_id"),
                "standard_name": item.get("standard_name") or item.get("normalized_name"),
                "ingredient_family": item.get("ingredient_family"),
                "primary_nutrition_role": item.get("primary_nutrition_role"),
                "is_protein": bool(item.get("is_protein")),
                "is_plant_protein": bool(item.get("is_plant_protein")),
                "is_virtual": bool(item.get("is_virtual")),
                "match_method": item.get("match_method"),
            }
            for item in effective_items
        ],
        "protein_roles": {
            k: protein_agg.get(k)
            for k in (
                "animal_sources",
                "animal_source_level1_categories",
                "animal_source_level2_sources",
                "protein_source_details",
                "primary_meat_source_species",
                "secondary_meat_source_species",
                "primary_meat_source_type",
                "secondary_meat_source_type",
                "plant_protein_labels",
                "guarantee_crude_protein_value",
                "guarantee_crude_protein_unit",
            )
            if protein_agg.get(k) is not None
        },
        "protein_score_rules": {
            k: protein_scored.get(k)
            for k in (
                "meat_source_complexity_norm",
                "main_protein_form_norm",
                "secondary_protein_form_norm",
                "plant_protein_interference_norm",
                "hydrolyzed_protein_role",
                "crude_protein_for_score",
            )
            if protein_scored.get(k) is not None
        },
        "fat_roles": {
            k: fat_scored.get(k)
            for k in (
                "fat_sources",
                "fat_source_types",
                "antioxidant_sources",
                "antioxidant_types",
                "micronutrient_sources",
                "micronutrient_types",
                "omega6_sources",
                "omega3_sources",
                "guarantee_crude_fat_value",
                "guarantee_crude_fat_unit",
                "guarantee_crude_fat_operator",
            )
            if fat_scored.get(k) is not None
        },
        "fiber_carb_roles": {
            "raw_ingredient_text": main_ingredient_text,
            "ingredient_feature_json": fiber_payload.get("ingredient_feature_json") or {},
            "starch_ingredients_json": fiber_payload.get("starch_ingredients_json") or [],
        },
    }

    return {
        "engine_version": ENGINE_VERSION,
        "feature_version": DEFAULT_FEATURE_VERSION,
        "portrait_version": PORTRAIT_VERSION,
        "input_fingerprint": input_fingerprint,
        "dependency_fingerprint": dep_fingerprint,
        "calculation_version": dep_fingerprint,
        "result_stage": "temporary",
        "is_temporary": True,
        "temp_formula_id": int(temp_formula_id),
        "temp_fingerprint_id": temp_fingerprint_id,
        "features": {**features, "wide_score_row": wide_row, "material_role_evidence": material_role_evidence},
        "wide_score_row": wide_row,
        "portrait": portrait,
        "risks": risks,
        "risk_rows": {"soft_stool": soft_row, "black_chin": black_row},
        "nutrition": canonical_nutrition,
        "quality_flags": quality_flags,
        "virtual_ingredients": mapping_result.get("virtual_ingredients") or [],
        "ingredient_summary": {
            "total": mapping_result.get("total_ingredient_count", 0),
            "matched_standard": mapping_result.get("matched_standard_count", 0),
            "virtual": mapping_result.get("virtual_ingredient_count", 0),
            "ignored": mapping_result.get("ignored_ingredient_count", 0),
        },
    }
