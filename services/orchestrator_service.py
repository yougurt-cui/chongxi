"""Lightweight data pipeline orchestration service."""

from __future__ import annotations

import importlib
import json
import re
import uuid
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pymysql

from app_config import get_cat_food_upload_root, get_feature_mysql_config, get_mysql_config


TASK_CREATED = "created"
TASK_PROCESSING = "processing"
TASK_WAITING_INPUT = "waiting_input"
TASK_NEED_REVIEW = "need_review"
TASK_DONE = "done"
TASK_FAILED = "failed"
TASK_CANCELLED = "cancelled"

NODE_PENDING = "pending"
NODE_READY = "ready"
NODE_RUNNING = "running"
NODE_SUCCESS = "success"
NODE_FAILED = "failed"
NODE_BLOCKED = "blocked"
NODE_NEED_REVIEW = "need_review"
NODE_WAITING_RESULT = "waiting_result"
NODE_SKIPPED = "skipped"
_schema_ready = False
_schema_lock = threading.Lock()


def wake_dispatcher() -> None:
    # Lazy import avoids starting threads or importing Flask during CLI usage.
    from services.orchestrator_worker import wake
    wake()

SUCCESS_CALL_STATUSES = {"success", "succeeded", "ok", "done"}
FAILURE_CALL_STATUSES = {"failure", "failed", "fail", "error", "timeout", "cancelled", "canceled"}
WAITING_CALL_STATUSES = {"waiting_result", "waiting", "pending", "running", "processing"}
STANDARDIZATION_STATUS_FIELDS = {
    "brand_standardize": "brand_status",
    "product_standardize": "product_status",
    "formula_standardize": "formula_status",
}

BASE_DIR = Path(__file__).resolve().parents[1]
FIXED_UPLOAD_ROOT = get_cat_food_upload_root(BASE_DIR / "var" / "cat_food_uploads")

INGREDIENT_STANDARDIZE_POSITIVE_FIELDS = (
    "protein_structure_score",
    "protein_quality_score",
    "fat_oily_score",
    "fat_regulation_score",
    "fat_score",
    "omega_imbalance_score",
    "fat_mix_complexity_score",
    "p_form_score",
    "p_bulk_score",
    "p_buffer",
    "p_total_score",
    "q_feed",
    "q_scfa",
    "q_total_score",
    "starch_burden_score",
)

INGREDIENT_STANDARDIZE_ZERO_ALLOWED_FIELDS = {
    "protein_structure_score",
    "protein_quality_score",
    "fat_oily_score",
    "fat_regulation_score",
    "fat_score",
    "omega_imbalance_score",
    "fat_mix_complexity_score",
    "p_form_score",
    "p_bulk_score",
    "p_buffer",
    "p_total_score",
    "q_feed",
    "q_scfa",
    "q_total_score",
    "starch_burden_score",
}

FORMULA_PROFILE_REQUIRED_FIELDS = (
    "protein_score",
    "fat_burden_score",
    "carb_burden_score",
    "fiber_support_score",
)

OCR_KEYWORDS = (
    "配料",
    "成分",
    "营养",
    "保证",
    "粗蛋白",
    "粗脂肪",
    "粗纤维",
    "水分",
)

NUTRITION_PATTERNS = (
    re.compile(r"粗?蛋白[^0-9０-９]{0,12}[0-9０-９]+(?:[.．][0-9０-９]+)?\s*%?"),
    re.compile(r"粗?脂肪[^0-9０-９]{0,12}[0-9０-９]+(?:[.．][0-9０-９]+)?\s*%?"),
    re.compile(r"粗?纤维[^0-9０-９]{0,12}[0-9０-９]+(?:[.．][0-9０-９]+)?\s*%?"),
    re.compile(r"水分[^0-9０-９]{0,12}[0-9０-９]+(?:[.．][0-9０-９]+)?\s*%?"),
)

INGREDIENT_PERCENT_PATTERN = re.compile(
    r"[^,，、;；:\s]{1,24}\s*[0-9０-９]+(?:[.．][0-9０-９]+)?\s*%"
)


def _has_ingredient_list_evidence(text: str) -> bool:
    """Return whether OCR text looks like a concrete ingredient list.

    Headings such as ``配料`` are useful but are frequently cropped out.  A list
    with several delimited items and multiple percentages is stronger evidence
    than the heading itself.
    """
    items = [item.strip() for item in re.split(r"[,，、;；\n]+", text) if item.strip()]
    percentage_items = INGREDIENT_PERCENT_PATTERN.findall(text)
    return len(items) >= 3 and len(percentage_items) >= 2


@dataclass(frozen=True)
class ApiRoute:
    method: str
    url: str
    timeout_seconds: int = 30


@dataclass(frozen=True)
class NodeDefinition:
    node_code: str
    node_name: str
    callable_path: str | None = None
    api: ApiRoute | None = None
    depends_on: tuple[str, ...] = ()
    payload_patch: dict[str, Any] = field(default_factory=dict)
    required_task_fields: tuple[str, ...] = ()
    skippable: bool = False
    priority: int = 100


@dataclass(frozen=True)
class CheckResult:
    passed: bool
    status: str
    reason: str
    details: dict[str, Any] = field(default_factory=dict)


PIPELINE_DEFINITIONS: dict[str, tuple[NodeDefinition, ...]] = {
    "catfood_image_analysis": (
        NodeDefinition(
            node_code="upload_check",
            node_name="上传内容检查",
            callable_path="services.orchestrator_service.noop_node",
            required_task_fields=("image_path",),
            priority=10,
        ),
        NodeDefinition(
            node_code="ocr_formula",
            node_name="配料表 OCR 识别",
            callable_path="services.orchestrator_service.noop_node",
            api=ApiRoute(method="POST", url="/api/catfood/ingredients/ingest", timeout_seconds=300),
            depends_on=("upload_check",),
            priority=20,
        ),
        NodeDefinition(
            node_code="ingredient_extract",
            node_name="原料标准化与 Profile 生成",
            callable_path="services.orchestrator_service.noop_node",
            api=ApiRoute(method="POST", url="/api/catfood/standardization/formula-profile/build", timeout_seconds=300),
            depends_on=("formula_input_build",),
            priority=30,
        ),
        NodeDefinition(
            node_code="brand_standardize",
            node_name="品牌标准化",
            callable_path="services.catfood_standardization_service.standardize_brand",
            api=ApiRoute(method="POST", url="/api/catfood/standardization/brand", timeout_seconds=60),
            depends_on=("ocr_formula",),
            priority=21,
        ),
        NodeDefinition(
            node_code="product_standardize",
            node_name="产品标准化",
            callable_path="services.catfood_standardization_service.standardize_product",
            api=ApiRoute(method="POST", url="/api/catfood/standardization/product", timeout_seconds=60),
            depends_on=("formula_precheck",),
            priority=23,
        ),
        NodeDefinition(
            node_code="formula_precheck",
            node_name="配方预检",
            callable_path="services.catfood_standardization_service.precheck_formula_identity",
            api=ApiRoute(method="POST", url="/api/catfood/standardization/formula/precheck", timeout_seconds=60),
            depends_on=("brand_standardize",),
            priority=22,
        ),
        NodeDefinition(
            node_code="formula_standardize",
            node_name="配方标准化",
            callable_path="services.catfood_standardization_service.standardize_formula",
            api=ApiRoute(method="POST", url="/api/catfood/standardization/formula", timeout_seconds=60),
            depends_on=("product_standardize",),
            priority=24,
        ),
        NodeDefinition(
            node_code="formula_input_build",
            node_name="配方计算输入准备",
            callable_path="services.catfood_standardization_service.build_formula_feature_input",
            api=ApiRoute(
                method="POST",
                url="/api/catfood/standardization/formula-input/build",
                timeout_seconds=60,
            ),
            depends_on=("formula_standardize",),
            priority=25,
        ),
        NodeDefinition(
            node_code="science_feature_materialize",
            node_name="科学属性→配方特征物化",
            callable_path="services.orchestrator_service.noop_node",
            api=ApiRoute(
                method="POST",
                url="/api/catfood/standardization/formula-science/materialize",
                timeout_seconds=600,
            ),
            depends_on=("ingredient_extract",),
            priority=35,
        ),
        NodeDefinition(
            node_code="ingredient_standardize",
            node_name="增量评分物化",
            callable_path="services.orchestrator_service.noop_node",
            api=ApiRoute(method="POST", url="/api/catfood/standardization/formula-materialize", timeout_seconds=600),
            depends_on=("science_feature_materialize",),
            priority=40,
        ),
        NodeDefinition(
            node_code="product_portrait_summary",
            node_name="五维产品画像生成",
            callable_path="services.product_portrait_summary_service.materialize_product_portrait",
            api=ApiRoute(
                method="POST",
                url="/api/catfood/standardization/formula-portrait/materialize",
                timeout_seconds=120,
            ),
            depends_on=("ingredient_standardize",),
            priority=45,
        ),
        NodeDefinition(
            node_code="formula_profile",
            node_name="增量风险画像生成",
            callable_path="services.orchestrator_service.noop_node",
            api=ApiRoute(method="POST", url="/api/catfood/standardization/formula-risk/materialize", timeout_seconds=600),
            depends_on=("product_portrait_summary",),
            priority=50,
        ),
        NodeDefinition(
            node_code="market_profile_build",
            node_name="全量配方画像构建",
            callable_path=(
                "services.market_profile_rebuild_service."
                "rebuild_market_profile_for_orchestrator"
            ),
            api=ApiRoute(
                method="POST",
                url="/api/data-pipeline/rebuild-market-profile-node",
                timeout_seconds=1200,
            ),
            depends_on=("formula_profile",),
            priority=60,
        ),
    ),
    "catfood_temp_analysis": (
        NodeDefinition(
            node_code="upload_check",
            node_name="上传内容检查",
            callable_path="services.orchestrator_service.noop_node",
            required_task_fields=("image_path",),
            priority=10,
        ),
        NodeDefinition(
            node_code="ocr_formula",
            node_name="配料表 OCR 识别",
            callable_path="services.orchestrator_service.noop_node",
            api=ApiRoute(method="POST", url="/api/catfood/ingredients/ingest", timeout_seconds=300),
            depends_on=("upload_check",),
            priority=20,
        ),
        NodeDefinition(
            node_code="temp_product_process",
            node_name="临时商品库指纹匹配与统一计算",
            callable_path="services.temp_product_service.run_temp_product_node",
            api=ApiRoute(method="POST", url="/api/catfood/temp-products/process", timeout_seconds=180),
            depends_on=("ocr_formula",),
            priority=30,
        ),
    ),
    "catfood_ingredient_ingest": (
        NodeDefinition(
            node_code="ocr_import",
            node_name="原料图片 OCR 导入",
            callable_path="services.pipeline_service.ingest_catfood_ingredients",
            api=ApiRoute(method="POST", url="/api/catfood/ingredients/ingest", timeout_seconds=300),
            payload_patch={"steps": ["ocr_import"]},
            priority=10,
        ),
        NodeDefinition(
            node_code="parse_ocr_json",
            node_name="OCR JSON 结构化解析",
            callable_path="services.pipeline_service.ingest_catfood_ingredients",
            api=ApiRoute(method="POST", url="/api/catfood/ingredients/ingest", timeout_seconds=300),
            depends_on=("ocr_import",),
            payload_patch={"steps": ["parse_ocr_json"]},
            priority=20,
        ),
        NodeDefinition(
            node_code="parse_guarantee",
            node_name="保证值解析",
            callable_path="services.pipeline_service.ingest_catfood_ingredients",
            api=ApiRoute(method="POST", url="/api/catfood/ingredients/ingest", timeout_seconds=300),
            depends_on=("parse_ocr_json",),
            payload_patch={"steps": ["parse_guarantee"]},
            priority=30,
        ),
    ),
    "process_signal": (
        NodeDefinition(
            node_code="extract_candidates",
            node_name="工艺信号候选抽取",
            callable_path="services.process_signal_service.run_process_signal_pipeline",
            api=ApiRoute(method="POST", url="/api/process-signals/run", timeout_seconds=300),
            payload_patch={"steps": ["extract_candidates"]},
            priority=10,
        ),
        NodeDefinition(
            node_code="standardize",
            node_name="工艺信号标准化",
            callable_path="services.process_signal_service.run_process_signal_pipeline",
            api=ApiRoute(method="POST", url="/api/process-signals/run", timeout_seconds=300),
            depends_on=("extract_candidates",),
            payload_patch={"steps": ["standardize"]},
            priority=20,
        ),
    ),
}


def noop_node(payload: dict[str, Any]) -> dict[str, Any]:
    """Placeholder node callable for initialized pipelines that are not wired to workers yet."""
    return {
        "ok": True,
        "message": "节点已初始化，等待接入具体执行器。",
        "orchestrator_task_id": payload.get("orchestrator_task_id"),
        "orchestrator_node_code": payload.get("orchestrator_node_code"),
    }


def _is_non_empty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True


def _get_output_value(output: dict[str, Any], field_name: str) -> Any:
    if field_name in output:
        return output.get(field_name)
    profile = output.get("profile")
    if isinstance(profile, dict) and field_name in profile:
        return profile.get(field_name)
    metrics = output.get("metrics")
    if isinstance(metrics, dict) and field_name in metrics:
        return metrics.get(field_name)
    data = output.get("data")
    if isinstance(data, dict) and field_name in data:
        return data.get(field_name)
    return None


def _effective_text_ratio(text: str) -> float:
    if not text:
        return 0.0
    total_chars = [char for char in text if not char.isspace()]
    if not total_chars:
        return 0.0
    effective_chars = [
        char
        for char in total_chars
        if re.match(r"[\u4e00-\u9fffA-Za-z0-9０-９]", char)
    ]
    return len(effective_chars) / len(total_chars)


def _repeat_ngram_ratio(text: str, ngram_size: int = 8) -> float:
    normalized = re.sub(r"\s+", "", text or "")
    if len(normalized) < ngram_size * 2:
        return 0.0
    ngrams = [
        normalized[index:index + ngram_size]
        for index in range(0, len(normalized) - ngram_size + 1)
    ]
    if not ngrams:
        return 0.0
    repeated = len(ngrams) - len(set(ngrams))
    return repeated / len(ngrams)


def _nutrition_match_count(text: str) -> int:
    text = text or ""
    inline_count = sum(1 for pattern in NUTRITION_PATTERNS if pattern.search(text))
    if inline_count >= 2:
        return inline_count

    # OCR engines commonly serialize a two-column guarantee table by emitting
    # the complete metric column first and the complete value column second.
    # The inline regexes above cannot associate those rows because the matching
    # values may be many lines away.  Reuse the guarantee parser, which already
    # pairs that layout deterministically, instead of weakening the distance
    # limit and accidentally matching unrelated feeding-guide numbers.
    try:
        from vendor.csv_mysql_labeling.src.parse_catfood_guarantee import (
            extract_guarantees_from_ocr_text,
        )

        core_metrics = {"粗蛋白", "粗脂肪", "粗纤维", "水分"}
        parsed_metrics = {
            str(item.get("metric_name") or "").strip()
            for item in extract_guarantees_from_ocr_text(text)
            if isinstance(item, dict)
        }
        return max(inline_count, len(core_metrics & parsed_metrics))
    except (ImportError, TypeError, ValueError):
        return inline_count


def _check_upload(output: dict[str, Any], task_payload: dict[str, Any]) -> CheckResult:
    image_path_value = output.get("image_path") or task_payload.get("image_path")
    if not image_path_value:
        return CheckResult(False, NODE_BLOCKED, "缺少 image_path")

    image_path = Path(str(image_path_value)).expanduser()
    if not image_path.exists() or not image_path.is_file():
        return CheckResult(False, NODE_FAILED, f"图片文件不存在: {image_path}")

    try:
        image_path.resolve().relative_to(FIXED_UPLOAD_ROOT.resolve())
    except ValueError:
        return CheckResult(
            False,
            NODE_FAILED,
            f"图片未落到固定上传目录: {FIXED_UPLOAD_ROOT}",
            {"image_path": str(image_path), "expected_root": str(FIXED_UPLOAD_ROOT)},
        )

    return CheckResult(
        True,
        NODE_SUCCESS,
        "上传图片已落到固定目录",
        {"image_path": str(image_path), "fixed_upload_root": str(FIXED_UPLOAD_ROOT)},
    )


def _check_ocr_formula(output: dict[str, Any], *, allow_partial_nutrition: bool = False) -> CheckResult:
    ocr_text = str(output.get("ocr_text") or output.get("text") or "").strip()
    if not ocr_text:
        return CheckResult(False, NODE_FAILED, "ocr_text 为空")

    nutrition_values = output.get("nutrition_values") or output.get("guarantee_values")
    has_structured_nutrition = isinstance(nutrition_values, dict) and any(_is_non_empty(value) for value in nutrition_values.values())
    keyword_hits = [keyword for keyword in OCR_KEYWORDS if keyword in ocr_text]
    has_ingredient_list = _has_ingredient_list_evidence(ocr_text)
    has_parsed_ingredients = bool(str(output.get("ingredient_composition") or "").strip())
    if not keyword_hits and not has_ingredient_list and not has_structured_nutrition and not has_parsed_ingredients:
        return CheckResult(False, NODE_NEED_REVIEW, "OCR 初步文本未命中配料/营养关键词")

    # Leader dots in nutrition tables are formatting, not low-quality OCR.
    quality_text = re.sub(r"(?<!\d)[.．·…]{2,}\s*(?=\d)", "", ocr_text)
    nutrition_count = _nutrition_match_count(quality_text)

    effective_ratio = _effective_text_ratio(quality_text)
    if effective_ratio < 0.55:
        return CheckResult(
            False,
            NODE_NEED_REVIEW,
            "OCR 有效字符占比过低",
            {
                "effective_ratio": round(effective_ratio, 4),
                "threshold": 0.55,
                "nutrition_pattern_count": nutrition_count,
                "has_structured_nutrition": has_structured_nutrition,
            },
        )
    if effective_ratio < 0.7 and nutrition_count < 2 and not has_structured_nutrition and not (allow_partial_nutrition and has_parsed_ingredients):
        return CheckResult(
            False,
            NODE_NEED_REVIEW,
            "OCR 有效字符占比偏低且营养数值证据不足",
            {
                "effective_ratio": round(effective_ratio, 4),
                "threshold": 0.7,
                "nutrition_pattern_count": nutrition_count,
                "has_structured_nutrition": has_structured_nutrition,
            },
        )

    repeat_ratio = _repeat_ngram_ratio(quality_text)
    if repeat_ratio > 0.35:
        return CheckResult(
            False,
            NODE_NEED_REVIEW,
            "OCR 文本重复率过高",
            {"repeat_ratio": round(repeat_ratio, 4)},
        )

    if nutrition_count < 2 and not has_structured_nutrition:
        if not (allow_partial_nutrition and has_parsed_ingredients):
            return CheckResult(
                False,
                NODE_NEED_REVIEW,
                "营养数值识别不足",
                {
                    "nutrition_pattern_count": nutrition_count,
                    "effective_ratio": round(effective_ratio, 4),
                },
            )

    return CheckResult(
        True,
        NODE_SUCCESS,
        "OCR 输出检查通过",
        {
            "keyword_hits": keyword_hits,
            "effective_ratio": round(effective_ratio, 4),
            "effective_ratio_warning": effective_ratio < 0.7,
            "repeat_ratio": round(repeat_ratio, 4),
            "nutrition_pattern_count": nutrition_count,
        },
    )


def _check_ingredient_extract(output: dict[str, Any]) -> CheckResult:
    source_id = _get_output_value(output, "source_id")
    parsed_row_id = _get_output_value(output, "parsed_row_id")
    formula_id = _get_output_value(output, "formula_id")
    product_key = _get_output_value(output, "product_key")
    if not _is_non_empty(product_key):
        brand = _get_output_value(output, "brand")
        product_name = _get_output_value(output, "product_name")
        if _is_non_empty(brand) and _is_non_empty(product_name):
            product_key = f"{brand}||{product_name}"

    if not any(_is_non_empty(value) for value in (formula_id, source_id, parsed_row_id, product_key)):
        return CheckResult(
            False,
            NODE_FAILED,
            "原料特征检查缺少单图定位字段",
            {
                "required_identity_fields": ["formula_id", "source_id", "parsed_row_id", "product_key"],
            },
        )

    parsed_check = _check_parsed_ingredient_ready(
        source_id=source_id,
        parsed_row_id=parsed_row_id,
        product_key=product_key,
        output=output,
    )
    if parsed_check:
        return parsed_check

    return _check_ingredient_feature_tables(
        source_id=source_id,
        parsed_row_id=parsed_row_id,
        product_key=product_key,
        formula_id=formula_id,
    )


def _check_parsed_ingredient_ready(
    *,
    source_id: Any,
    parsed_row_id: Any,
    product_key: Any,
    output: dict[str, Any] | None = None,
) -> CheckResult | None:
    parsed = (output or {}).get("parsed")
    ingredient_text = _get_output_value(output or {}, "ingredient_composition")
    details: dict[str, Any] = {
        "source_id": source_id,
        "parsed_row_id": parsed_row_id,
        "product_key": product_key,
        "table": "catfood_ingredient_ocr_parsed",
    }

    if isinstance(parsed, dict):
        details["parsed"] = {
            key: parsed.get(key)
            for key in ("id", "source_id", "brand", "product_name", "ingredient_composition")
            if key in parsed
        }
        ingredient_text = ingredient_text or parsed.get("ingredient_composition")

    row = None
    if not _is_non_empty(ingredient_text):
        try:
            row = _fetch_parsed_ingredient_row(source_id=source_id, parsed_row_id=parsed_row_id)
        except Exception as exc:
            return CheckResult(False, NODE_FAILED, f"原料解析表检查失败: {exc}", details)
        if row:
            details["parsed"] = {
                key: row.get(key)
                for key in ("id", "source_id", "brand", "product_name", "ingredient_composition")
                if key in row
            }
            ingredient_text = row.get("ingredient_composition")

    if not row and not isinstance(parsed, dict):
        details["parsed"] = {"found": False}

    if not _is_non_empty(ingredient_text):
        return CheckResult(
            False,
            NODE_FAILED,
            "原料解析结果为空，请先重跑 OCR 解析",
            details,
        )
    return None


def _check_ingredient_feature_tables(
    *,
    source_id: Any,
    parsed_row_id: Any,
    product_key: Any,
    formula_id: Any,
) -> CheckResult:
    details: dict[str, Any] = {
        "source_id": source_id,
        "parsed_row_id": parsed_row_id,
        "product_key": product_key,
        "formula_id": formula_id,
        "tables": {},
    }
    missing_tables: list[str] = []
    missing_fields: dict[str, list[str]] = {}

    try:
        with _connect_feature() as conn:
            with conn.cursor() as cursor:
                protein_row = _fetch_protein_feature_row(cursor, formula_id)
                fat_row = _fetch_fat_feature_row(cursor, formula_id)
                fiber_row = _fetch_fiber_feature_row(cursor, formula_id)
    except Exception as exc:
        return CheckResult(False, NODE_FAILED, f"原料特征表检查失败: {exc}", details)

    protein_required = ("animal_sources", "protein_source_details", "animal_source_level1_categories")
    fat_any_fields = (
        "fat_sources",
        "antioxidant_sources",
        "micronutrient_sources",
        "omega6_sources",
        "omega3_sources",
        "guarantee_crude_fat_value",
    )
    fiber_required = ("ingredient_feature_json",)

    _collect_feature_check_result(
        table_name="protein_source_aggregate",
        row=protein_row,
        required_fields=protein_required,
        missing_tables=missing_tables,
        missing_fields=missing_fields,
        details=details,
    )
    _collect_feature_check_result(
        table_name="catfood_fiber_feature_json",
        row=fiber_row,
        required_fields=fiber_required,
        missing_tables=missing_tables,
        missing_fields=missing_fields,
        details=details,
    )
    if not fat_row:
        missing_tables.append("catfood_fat_material_features")
        details["tables"]["catfood_fat_material_features"] = {"found": False}
    else:
        present_fat_fields = [field for field in fat_any_fields if _is_non_empty(fat_row.get(field))]
        details["tables"]["catfood_fat_material_features"] = {
            "found": True,
            "required_any_fields": list(fat_any_fields),
            "present_fields": present_fat_fields,
            "row_identity": {
                key: fat_row.get(key)
                for key in ("id", "source_id", "product_key")
                if key in fat_row
            },
        }
        if not present_fat_fields:
            missing_fields["catfood_fat_material_features"] = ["/".join(fat_any_fields)]

    if missing_tables or missing_fields:
        return CheckResult(
            False,
            NODE_FAILED,
            "原料特征表检查未通过",
            {
                **details,
                "missing_tables": missing_tables,
                "missing_fields": missing_fields,
            },
        )

    return CheckResult(True, NODE_SUCCESS, "原料特征表检查通过", details)


def _collect_feature_check_result(
    *,
    table_name: str,
    row: dict[str, Any] | None,
    required_fields: tuple[str, ...],
    missing_tables: list[str],
    missing_fields: dict[str, list[str]],
    details: dict[str, Any],
) -> None:
    if not row:
        missing_tables.append(table_name)
        details["tables"][table_name] = {"found": False}
        return
    missing = [field for field in required_fields if not _is_non_empty(row.get(field))]
    present_fields = [field for field in required_fields if _is_non_empty(row.get(field))]
    details["tables"][table_name] = {
        "found": True,
        "required_fields": list(required_fields),
        "present_fields": present_fields,
        "missing_fields": missing,
        "row_identity": {
            key: row.get(key)
            for key in ("id", "source_id", "product_key", "source_ids")
            if key in row
        },
    }
    if missing:
        missing_fields[table_name] = missing


def _check_ingredient_standardize(output: dict[str, Any]) -> CheckResult:
    if any(_is_non_empty(_get_output_value(output, field_name)) for field_name in INGREDIENT_STANDARDIZE_POSITIVE_FIELDS):
        return _check_required_fields(
            output,
            INGREDIENT_STANDARDIZE_POSITIVE_FIELDS,
            positive=True,
            zero_allowed_fields=INGREDIENT_STANDARDIZE_ZERO_ALLOWED_FIELDS,
        )

    source_id = _get_output_value(output, "source_id")
    product_key = _get_output_value(output, "product_key")
    if not _is_non_empty(product_key):
        brand = _get_output_value(output, "brand")
        product_name = _get_output_value(output, "product_name")
        if _is_non_empty(brand) and _is_non_empty(product_name):
            product_key = f"{brand}||{product_name}"

    if not any(_is_non_empty(value) for value in (source_id, product_key)):
        return CheckResult(
            False,
            NODE_FAILED,
            "标准化评分检查缺少单图定位字段",
            {"required_identity_fields": ["source_id", "product_key"]},
        )

    try:
        with _connect_feature() as conn:
            with conn.cursor() as cursor:
                row = _fetch_score_wide_row(cursor, source_id=source_id, product_key=product_key)
    except Exception as exc:
        return CheckResult(False, NODE_FAILED, f"标准化评分表检查失败: {exc}")

    if not row:
        return CheckResult(
            False,
            NODE_FAILED,
            "标准化评分宽表缺少单图记录",
            {"source_id": source_id, "product_key": product_key, "table": "catfood_protein_fat_fiber_score_wide"},
        )

    missing_fields: list[str] = []
    non_positive_fields: list[str] = []
    for field_name in INGREDIENT_STANDARDIZE_POSITIVE_FIELDS:
        value = row.get(field_name)
        if not _is_non_empty(value):
            missing_fields.append(field_name)
            continue
        try:
            if float(value) < 0 or (
                field_name not in INGREDIENT_STANDARDIZE_ZERO_ALLOWED_FIELDS and float(value) == 0
            ):
                non_positive_fields.append(field_name)
        except (TypeError, ValueError):
            non_positive_fields.append(field_name)

    details = {
        "source_id": source_id,
        "product_key": product_key,
        "table": "catfood_protein_fat_fiber_score_wide",
        "required_fields": list(INGREDIENT_STANDARDIZE_POSITIVE_FIELDS),
        "missing_fields": missing_fields,
        "non_positive_fields": non_positive_fields,
    }
    if missing_fields or non_positive_fields:
        return CheckResult(False, NODE_FAILED, "标准化评分字段检查未通过", details)

    return CheckResult(True, NODE_SUCCESS, "标准化评分宽表检查通过", details)


def _fetch_score_wide_row(cursor: pymysql.cursors.DictCursor, source_id: Any, product_key: Any) -> dict[str, Any] | None:
    where, params = _feature_identity_where(source_id=source_id, product_key=product_key)
    if not where:
        return None
    cursor.execute(
        f"""
        SELECT source_id, product_key, brand, product_name,
               protein_structure_score, protein_quality_score,
               fat_oily_score, fat_regulation_score, fat_score,
               omega_imbalance_score, fat_mix_complexity_score,
               p_form_score, p_bulk_score, p_buffer, p_total_score,
               q_feed, q_scfa, q_total_score, starch_burden_score
        FROM catfood_protein_fat_fiber_score_wide
        WHERE {where}
        LIMIT 1
        """,
        params,
    )
    return cursor.fetchone()


def _check_formula_profile(output: dict[str, Any]) -> CheckResult:
    if any(_is_non_empty(_get_output_value(output, field_name)) for field_name in FORMULA_PROFILE_REQUIRED_FIELDS):
        return _check_required_fields(output, FORMULA_PROFILE_REQUIRED_FIELDS)

    source_id = _get_output_value(output, "source_id")
    product_key = _get_output_value(output, "product_key") or _get_output_value(output, "sku_id")
    if not _is_non_empty(product_key):
        brand = _get_output_value(output, "brand")
        product_name = _get_output_value(output, "product_name")
        if _is_non_empty(brand) and _is_non_empty(product_name):
            product_key = f"{brand}||{product_name}"

    if not any(_is_non_empty(value) for value in (source_id, product_key)):
        return CheckResult(
            False,
            NODE_FAILED,
            "配方画像检查缺少单图定位字段",
            {"required_identity_fields": ["source_id", "product_key/sku_id"]},
        )

    try:
        with _connect_feature() as conn:
            with conn.cursor() as cursor:
                wide_row = _fetch_score_wide_row(cursor, source_id=source_id, product_key=product_key)
                product_key_candidates = _formula_profile_product_key_candidates(product_key, wide_row)
                if not _is_non_empty(product_key) and product_key_candidates:
                    product_key = product_key_candidates[0]
                sku_feature_row, resolved_product_key = _fetch_first_sku_feature_input_row(
                    cursor,
                    product_key_candidates,
                )
                if _is_non_empty(resolved_product_key):
                    product_key = resolved_product_key
                risk_rows = _fetch_risk_result_rows(cursor, product_key,
                    batch_id=_get_output_value(output, "batch_id"))
    except Exception as exc:
        return CheckResult(False, NODE_FAILED, f"配方画像结果表检查失败: {exc}")

    details = {
        "source_id": source_id,
        "product_key": product_key,
        "wide_product_key": wide_row.get("product_key") if wide_row else None,
        "tables": {
            "sku_feature_input": {"found": bool(sku_feature_row)},
            "sku_risk_score_result": {
                "found_count": len(risk_rows),
                "required_score_model_versions": [
                    "BLACK_CHIN_M2_FAT_OMEGA_FAT_B",
                    "SOFT_STOOL_M2_PQ_NO_G_FAT_B",
                ],
            },
        },
    }
    if not sku_feature_row:
        return CheckResult(False, NODE_FAILED, "画像输入表缺少单图记录", details)

    sku_required = ("protein_score", "fat_score", "carb_score", "fiber_score")
    sku_missing = [field for field in sku_required if not _is_non_empty(sku_feature_row.get(field))]
    details["tables"]["sku_feature_input"]["required_fields"] = list(sku_required)
    details["tables"]["sku_feature_input"]["missing_fields"] = sku_missing
    if sku_missing:
        return CheckResult(False, NODE_FAILED, "画像输入字段检查未通过", details)

    risk_versions = {str(row.get("score_model_version") or "") for row in risk_rows}
    required_versions = {
        "BLACK_CHIN_M2_FAT_OMEGA_FAT_B",
        "SOFT_STOOL_M2_PQ_NO_G_FAT_B",
    }
    missing_versions = sorted(required_versions - risk_versions)
    details["tables"]["sku_risk_score_result"]["present_score_model_versions"] = sorted(risk_versions)
    details["tables"]["sku_risk_score_result"]["missing_score_model_versions"] = missing_versions
    if missing_versions:
        return CheckResult(False, NODE_FAILED, "风险画像结果表缺少模型结果", details)

    risk_required = ("history_percentile", "current_pool_percentile", "final_risk_type")
    risk_missing: dict[str, list[str]] = {}
    for row in risk_rows:
        version = str(row.get("score_model_version") or "")
        if version not in required_versions:
            continue
        missing = [field for field in risk_required if not _is_non_empty(row.get(field))]
        if missing:
            risk_missing[version] = missing
    details["tables"]["sku_risk_score_result"]["required_fields"] = list(risk_required)
    details["tables"]["sku_risk_score_result"]["missing_fields_by_model"] = risk_missing
    if risk_missing:
        return CheckResult(False, NODE_FAILED, "风险画像结果字段检查未通过", details)

    return CheckResult(True, NODE_SUCCESS, "配方画像结果表检查通过", details)


def _check_market_profile_build(output: dict[str, Any]) -> CheckResult:
    formula_id = _get_output_value(output, "formula_id")
    if not _is_non_empty(formula_id):
        return CheckResult(False, NODE_FAILED, "全量配方画像构建缺少 formula_id")

    try:
        with _connect_feature() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) AS n FROM catfood_module_market_ranking WHERE formula_id=%s",
                    (int(formula_id),),
                )
                ranking_found = int((cursor.fetchone() or {}).get("n") or 0)
                cursor.execute(
                    "SELECT COUNT(*) AS n FROM catfood_formula_structure_labels WHERE formula_id=%s",
                    (int(formula_id),),
                )
                structure_found = int((cursor.fetchone() or {}).get("n") or 0)
                cursor.execute(
                    """SELECT structure_labels, market_rankings
                       FROM catfood_formula_profile WHERE formula_id=%s LIMIT 1""",
                    (int(formula_id),),
                )
                profile = cursor.fetchone()
                cursor.execute(
                    """SELECT COUNT(*) AS n
                       FROM catfood_protein_fat_fiber_score_wide w
                       LEFT JOIN catfood_module_market_ranking r ON r.formula_id=w.formula_id
                       WHERE w.formula_id IS NOT NULL AND r.formula_id IS NULL"""
                )
                wide_missing_ranking = int((cursor.fetchone() or {}).get("n") or 0)
                cursor.execute(
                    """SELECT COUNT(*) AS n
                       FROM catfood_module_market_ranking r
                       LEFT JOIN catfood_formula_profile p ON p.formula_id=r.formula_id
                       WHERE p.formula_id IS NULL"""
                )
                ranking_missing_profile = int((cursor.fetchone() or {}).get("n") or 0)
    except Exception as exc:
        return CheckResult(False, NODE_FAILED, f"全量配方画像结果检查失败: {exc}")

    details = {
        "formula_id": int(formula_id),
        "scope": "full_market",
        "tables": {
            "catfood_module_market_ranking": {"trigger_formula_rows": ranking_found},
            "catfood_formula_structure_labels": {"trigger_formula_rows": structure_found},
            "catfood_formula_profile": {"found": bool(profile)},
        },
        "wide_missing_ranking": wide_missing_ranking,
        "ranking_missing_profile": ranking_missing_profile,
    }
    if not ranking_found:
        return CheckResult(False, NODE_FAILED, "排名表缺少触发配方", details)
    if not structure_found:
        return CheckResult(False, NODE_FAILED, "结构标签表缺少触发配方", details)
    if not profile:
        return CheckResult(False, NODE_FAILED, "最终配方画像表缺少触发配方", details)
    if not _is_non_empty(profile.get("structure_labels")) or not _is_non_empty(profile.get("market_rankings")):
        return CheckResult(False, NODE_FAILED, "最终配方画像字段不完整", details)
    if wide_missing_ranking or ranking_missing_profile:
        return CheckResult(False, NODE_FAILED, "全市场画像表覆盖不完整", details)
    return CheckResult(True, NODE_SUCCESS, "全量配方画像构建结果检查通过", details)


def _formula_profile_product_key_candidates(
    product_key: Any,
    wide_row: dict[str, Any] | None,
) -> list[str]:
    candidates: list[str] = []

    def add(value: Any) -> None:
        if not _is_non_empty(value):
            return
        text = str(value)
        if text not in candidates:
            candidates.append(text)

    add(product_key)
    if wide_row:
        add(wide_row.get("product_key"))
        add(_normalized_product_key(brand=wide_row.get("brand"), product_name=wide_row.get("product_name")))
    return candidates


def _normalized_product_key(*, brand: Any, product_name: Any) -> str:
    if not (_is_non_empty(brand) and _is_non_empty(product_name)):
        return ""
    try:
        brand_normalizer = importlib.import_module("vendor.feature_score_pipeline.scripts.brand_normalizer")
        canonical_brand = brand_normalizer.canonicalize_brand(brand)
        if canonical_brand and not brand_normalizer.is_generic_brand(canonical_brand):
            corrected_brand = canonical_brand
        else:
            corrected_brand = brand_normalizer.correct_brand(brand, product_name)
        return brand_normalizer.build_product_key(corrected_brand, product_name)
    except Exception:
        return f"{brand}||{product_name}"


def _fetch_sku_feature_input_row(cursor: pymysql.cursors.DictCursor, product_key: Any) -> dict[str, Any] | None:
    if not _is_non_empty(product_key):
        return None
    cursor.execute(
        """
        SELECT sku_id, sku_name, brand_name, feature_version,
               protein_score, carb_score, fiber_score, fat_score,
               prebiotic_score, antioxidant_score, p_buffer, q_feed, q_scfa
        FROM sku_feature_input
        WHERE sku_id = %s
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (str(product_key),),
    )
    return cursor.fetchone()


def _fetch_first_sku_feature_input_row(
    cursor: pymysql.cursors.DictCursor,
    product_keys: list[str],
) -> tuple[dict[str, Any] | None, str | None]:
    for key in product_keys:
        row = _fetch_sku_feature_input_row(cursor, key)
        if row:
            return row, key
    return None, None


def _fetch_risk_result_rows(cursor: pymysql.cursors.DictCursor, product_key: Any, *, batch_id: Any = None) -> list[dict[str, Any]]:
    if not _is_non_empty(product_key):
        return []
    batch_clause = " AND batch_id = %s" if _is_non_empty(batch_id) else ""
    params = [str(product_key)]
    if batch_clause:
        params.append(str(batch_id))
    cursor.execute(
        f"""
        SELECT sku_id, sku_name, brand_name, feature_version, score_model_version,
               history_percentile, history_risk_level,
               current_pool_percentile, current_pool_risk_level,
               final_risk_type, reason_tags, calculated_at
        FROM sku_risk_score_result
        WHERE sku_id = %s{batch_clause}
        ORDER BY calculated_at DESC
        """,
        tuple(params),
    )
    return list(cursor.fetchall() or [])


def _fetch_protein_feature_row(cursor: pymysql.cursors.DictCursor, formula_id: Any) -> dict[str, Any] | None:
    if not _is_non_empty(formula_id):
        return None
    cursor.execute(
        """
        SELECT formula_id, animal_sources, animal_source_level1_categories,
               animal_source_level2_sources, protein_source_details,
               primary_meat_source_type, secondary_meat_source_type
        FROM protein_source_aggregate
        WHERE formula_id = %s
        LIMIT 1
        """,
        (int(formula_id),),
    )
    return cursor.fetchone()


def _fetch_parsed_ingredient_row(source_id: Any, parsed_row_id: Any) -> dict[str, Any] | None:
    with _connect() as conn:
        with conn.cursor() as cursor:
            if _is_non_empty(source_id):
                cursor.execute(
                    """
                    SELECT id, source_id, brand, product_name, ingredient_composition
                    FROM catfood_ingredient_ocr_parsed
                    WHERE source_id = %s
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (int(source_id),),
                )
                row = cursor.fetchone()
                if row:
                    return row
            if _is_non_empty(parsed_row_id):
                cursor.execute(
                    """
                    SELECT id, source_id, brand, product_name, ingredient_composition
                    FROM catfood_ingredient_ocr_parsed
                    WHERE id = %s
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (int(parsed_row_id),),
                )
                return cursor.fetchone()
    return None


def _fetch_fat_feature_row(cursor: pymysql.cursors.DictCursor, formula_id: Any) -> dict[str, Any] | None:
    if not _is_non_empty(formula_id):
        return None
    cursor.execute(
        """
        SELECT formula_id, fat_sources, antioxidant_sources,
               micronutrient_sources, omega6_sources, omega3_sources,
               guarantee_crude_fat_value
        FROM catfood_fat_material_features
        WHERE formula_id = %s
        LIMIT 1
        """,
        (int(formula_id),),
    )
    return cursor.fetchone()


def _fetch_fiber_feature_row(cursor: pymysql.cursors.DictCursor, formula_id: Any) -> dict[str, Any] | None:
    if not _is_non_empty(formula_id):
        return None
    cursor.execute(
        """
        SELECT formula_id, raw_ingredient_text,
               ingredient_feature_json, starch_ingredients_json
        FROM catfood_fiber_feature_json
        WHERE formula_id = %s
        LIMIT 1
        """,
        (int(formula_id),),
    )
    return cursor.fetchone()


def _feature_identity_where(*, source_id: Any, product_key: Any) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if _is_non_empty(source_id):
        clauses.append("source_id = %s")
        params.append(int(source_id))
    if _is_non_empty(product_key):
        clauses.append("product_key = %s")
        params.append(str(product_key))
    return " OR ".join(clauses), params


def _check_required_fields(
    output: dict[str, Any],
    required_fields: tuple[str, ...],
    *,
    positive: bool = False,
    zero_allowed_fields: set[str] | None = None,
) -> CheckResult:
    missing_fields = []
    non_positive_fields = []
    zero_allowed_fields = zero_allowed_fields or set()
    for field_name in required_fields:
        value = _get_output_value(output, field_name)
        if not _is_non_empty(value):
            missing_fields.append(field_name)
            continue
        if positive:
            try:
                numeric_value = float(value)
                if numeric_value < 0 or (field_name not in zero_allowed_fields and numeric_value == 0):
                    non_positive_fields.append(field_name)
            except (TypeError, ValueError):
                non_positive_fields.append(field_name)

    if missing_fields or non_positive_fields:
        details = {
            "missing_fields": missing_fields,
            "non_positive_fields": non_positive_fields,
            "required_fields": list(required_fields),
        }
        return CheckResult(False, NODE_FAILED, "节点输出字段检查未通过", details)

    return CheckResult(True, NODE_SUCCESS, "节点输出字段检查通过", {"required_fields": list(required_fields)})


def output_check(node_code: str, output: dict[str, Any], task_payload: dict[str, Any] | None = None) -> CheckResult:
    task_payload = dict(task_payload or {})
    output = dict(output or {})
    if node_code in {"science_feature_materialize", "ingredient_standardize", "formula_profile"} and output.get("status") in {"need_review", "science_features_not_ready"}:
        return CheckResult(False, NODE_NEED_REVIEW, "原料或科学属性资料不完整，等待核对后继续", {"source_status": output.get("status")})
    if node_code == "upload_check":
        return _check_upload(output, task_payload)
    if node_code == "ocr_formula":
        return _check_ocr_formula(
            output,
            allow_partial_nutrition=bool(task_payload.get("temp_product_flow")),
        )
    if node_code == "temp_product_process":
        if output.get("ok") and (output.get("formula_id") or output.get("temp_formula_id")):
            stage = "命中正式配方指纹库" if output.get("matched_formal") else "临时商品库计算完成"
            return CheckResult(True, NODE_SUCCESS, stage, {"source_type": output.get("source_type")})
        return CheckResult(False, NODE_FAILED, str(output.get("error") or "临时商品处理未产出结果"))
    if node_code == "formula_precheck":
        status = str(output.get("precheck_status") or "").strip()
        if status in {"matched", "clear", "conflict", "pending"}:
            return CheckResult(True, NODE_SUCCESS, f"配方预检完成: {status}")
        return CheckResult(False, NODE_FAILED, f"配方预检状态异常: {status or 'empty'}")
    if node_code in {"brand_standardize", "product_standardize", "formula_standardize"}:
        status_field = STANDARDIZATION_STATUS_FIELDS[node_code]
        status = str(output.get(status_field) or "").strip()
        if status in {"matched", "provisional"}:
            return CheckResult(
                True,
                NODE_SUCCESS,
                f"{node_code} {'暂定匹配，可继续初算' if status == 'provisional' else '匹配成功'}",
                {"standardization_status": status},
            )
        if status in {"pending", "conflict", "blocked"}:
            return CheckResult(
                False,
                NODE_NEED_REVIEW,
                str(output.get("reason") or f"{node_code} 状态: {status}"),
                {"standardization_status": status},
            )
        return CheckResult(False, NODE_FAILED, f"{node_code} 返回未知状态: {status or 'empty'}")
    if node_code == "formula_input_build":
        status = str(output.get("build_status") or "").strip()
        if status in {"ready", "nutrition_missing"} and output.get("formula_id"):
            return CheckResult(True, NODE_SUCCESS, f"配方输入已准备: {status}")
        if status == "blocked":
            return CheckResult(False, NODE_NEED_REVIEW, "配方输入缺少有效原料")
        return CheckResult(False, NODE_FAILED, f"配方输入状态异常: {status or 'empty'}")
    if node_code == "ingredient_extract":
        status = str(output.get("overall_status") or "")
        if status in {"ready_for_rebuild", "provisional_ready"}:
            message = "原料粗分类已完成，可继续初算" if status == "provisional_ready" else "原料标准化与 Profile 检查通过"
            return CheckResult(True, NODE_SUCCESS, message, {"result_stage": "provisional" if status == "provisional_ready" else "official"})
        if status in {"partially_ready", "need_review"}:
            return CheckResult(False, NODE_NEED_REVIEW, f"Profile 状态需要复核: {status}")
        return CheckResult(False, NODE_FAILED, f"Profile 状态异常: {status or 'empty'}")
    if node_code == "science_feature_materialize":
        status = str(output.get("status") or output.get("overall_status") or "").strip()
        if status == "materialized":
            return CheckResult(True, NODE_SUCCESS, "科学特征物化完成")
        if status in {"need_review", "partially_materialized", "partial"}:
            return CheckResult(False, NODE_NEED_REVIEW, f"科学特征物化需要复核: {status}",
                               {"source_statuses": output.get("source_statuses")})
        return CheckResult(False, NODE_FAILED, f"科学特征物化状态异常: {status or 'empty'}")
    if node_code == "ingredient_standardize":
        return _check_ingredient_standardize(output)
    if node_code == "formula_profile":
        return _check_formula_profile(output)
    if node_code == "market_profile_build":
        if output.get('scope') == 'deferred_market':
            if output.get('queued'):
                return CheckResult(True, NODE_SUCCESS, "市场更新已独立排队，不阻塞当前结果")
            if output.get('reason') == 'provisional_result_not_published_to_market':
                return CheckResult(True, NODE_SUCCESS, "初算结果不进入市场画像，正式结果生成后再更新")
        return _check_market_profile_build(output)
    if output:
        return CheckResult(True, NODE_SUCCESS, "默认输出检查通过")
    return CheckResult(False, NODE_FAILED, "输出为空")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _connect() -> pymysql.connections.Connection:
    cfg = get_mysql_config()
    return pymysql.connect(
        host=cfg["host"],
        port=int(cfg.get("port", 3306)),
        user=cfg["user"],
        password=str(cfg.get("password", "")),
        database=cfg["database"],
        charset=str(cfg.get("charset") or "utf8mb4"),
        autocommit=False,
        cursorclass=pymysql.cursors.DictCursor,
    )


def _connect_feature() -> pymysql.connections.Connection:
    cfg = get_feature_mysql_config()
    return pymysql.connect(
        host=cfg["host"],
        port=int(cfg.get("port", 3306)),
        user=cfg["user"],
        password=str(cfg.get("password", "")),
        database=cfg["database"],
        charset=str(cfg.get("charset") or "utf8mb4"),
        autocommit=False,
        cursorclass=pymysql.cursors.DictCursor,
    )


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _json_loads(value: str | None, fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return fallback


def init_db() -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if not _schema_ready:
            _initialize_schema()
            _schema_ready = True


def _initialize_schema() -> None:
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS pipeline_task (
                    id VARCHAR(64) PRIMARY KEY,
                    task_type VARCHAR(96) NOT NULL,
                    task_status VARCHAR(32) NOT NULL,
                    payload_json LONGTEXT NOT NULL,
                    error_message TEXT,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    finished_at DATETIME NULL,
                    KEY idx_pipeline_task_type_status (task_type, task_status),
                    KEY idx_pipeline_task_updated_at (updated_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS pipeline_task_node (
                    id VARCHAR(96) PRIMARY KEY,
                    task_id VARCHAR(64) NOT NULL,
                    node_code VARCHAR(96) NOT NULL,
                    node_name VARCHAR(255) NOT NULL,
                    node_status VARCHAR(32) NOT NULL,
                    priority INT NOT NULL DEFAULT 100,
                    error_message TEXT,
                    started_at DATETIME NULL,
                    finished_at DATETIME NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    UNIQUE KEY uniq_pipeline_task_node (task_id, node_code),
                    KEY idx_pipeline_task_node_status (node_status, priority),
                    KEY idx_pipeline_task_node_task_id (task_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS pipeline_node_output (
                    id VARCHAR(96) PRIMARY KEY,
                    task_id VARCHAR(64) NOT NULL,
                    node_code VARCHAR(96) NOT NULL,
                    output_json LONGTEXT NOT NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    UNIQUE KEY uniq_pipeline_node_output (task_id, node_code),
                    KEY idx_pipeline_node_output_task_id (task_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cursor.execute("SELECT COLUMN_NAME FROM information_schema.columns "
                           "WHERE table_schema=DATABASE() AND table_name='pipeline_task_node'")
            columns = {row["COLUMN_NAME"] for row in cursor.fetchall()}
            for name, definition in {
                "claim_token": "VARCHAR(64) NULL",
                "attempt_count": "INT NOT NULL DEFAULT 0",
                "next_attempt_at": "DATETIME NULL",
            }.items():
                if name not in columns:
                    cursor.execute(f"ALTER TABLE pipeline_task_node ADD COLUMN {name} {definition}")
            cursor.execute("""CREATE TABLE IF NOT EXISTS pipeline_recalculation_request (
                task_id VARCHAR(64) PRIMARY KEY,
                node_code VARCHAR(96) NOT NULL,
                generation BIGINT NOT NULL DEFAULT 1,
                reason TEXT,
                waiting_reason TEXT,
                next_check_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                KEY idx_recalculation_check (next_check_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""")
        conn.commit()


def get_pipeline_definition(task_type: str) -> tuple[NodeDefinition, ...]:
    definition = PIPELINE_DEFINITIONS.get(task_type)
    if not definition:
        supported = ", ".join(sorted(PIPELINE_DEFINITIONS))
        raise ValueError(f"unsupported task_type: {task_type}; supported: {supported}")
    return definition


def create_task(task_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    init_db()
    task_type = str(task_type or "").strip()
    payload = dict(payload or {})
    nodes = get_pipeline_definition(task_type)
    task_id = uuid.uuid4().hex
    now = utc_now()
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO pipeline_task
                    (id, task_type, task_status, payload_json, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (task_id, task_type, TASK_CREATED, _json_dumps(payload), now, now),
            )
            for node in nodes:
                cursor.execute(
                    """
                    INSERT INTO pipeline_task_node
                        (id, task_id, node_code, node_name, node_status, priority, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        f"{task_id}:{node.node_code}",
                        task_id,
                        node.node_code,
                        node.node_name,
                        NODE_PENDING,
                        node.priority,
                        now,
                        now,
                    ),
                )
        conn.commit()
    if not payload.get("awaiting_submission_commit"):
        wake_dispatcher()
    return get_task(task_id) or {"id": task_id}


def _task_from_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "task_type": row["task_type"],
        "task_status": row["task_status"],
        "payload": _json_loads(row["payload_json"], {}),
        "error_message": row["error_message"],
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "finished_at": str(row["finished_at"]) if row["finished_at"] else None,
    }


def _node_from_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "node_code": row["node_code"],
        "node_name": row["node_name"],
        "node_status": row["node_status"],
        "claim_token": row.get("claim_token"),
        "attempt_count": row.get("attempt_count", 0),
        "priority": row["priority"],
        "error_message": row["error_message"],
        "started_at": str(row["started_at"]) if row["started_at"] else None,
        "finished_at": str(row["finished_at"]) if row["finished_at"] else None,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _ensure_task_definition_nodes(
    conn: pymysql.connections.Connection,
    task_id: str,
    task_type: str,
    task_status: str,
) -> None:
    now = utc_now()
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT node_code FROM pipeline_task_node WHERE task_id = %s",
            (task_id,),
        )
        existing = {str(row["node_code"]) for row in cursor.fetchall()}
        for node in get_pipeline_definition(task_type):
            if node.node_code in existing:
                continue
            skip_historical = (
                node.node_code == "market_profile_build"
                and task_status in {TASK_DONE, TASK_FAILED, TASK_CANCELLED, TASK_NEED_REVIEW, "success"}
            )
            cursor.execute(
                """
                INSERT INTO pipeline_task_node
                    (id, task_id, node_code, node_name, node_status, priority,
                     error_message, finished_at, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    f"{task_id}:{node.node_code}",
                    task_id,
                    node.node_code,
                    node.node_name,
                    NODE_SKIPPED if skip_historical else NODE_PENDING,
                    node.priority,
                    "节点上线前历史任务，不追溯执行" if skip_historical else None,
                    now if skip_historical else None,
                    now,
                    now,
                ),
            )


def get_task(task_id: str) -> dict[str, Any] | None:
    init_db()
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM pipeline_task WHERE id = %s", (task_id,))
            row = cursor.fetchone()
            if not row:
                return None
            _ensure_task_definition_nodes(conn, task_id, row["task_type"], row["task_status"])
            conn.commit()
            cursor.execute(
                "SELECT * FROM pipeline_task_node WHERE task_id = %s ORDER BY priority ASC, created_at ASC",
                (task_id,),
            )
            node_rows = cursor.fetchall()
            cursor.execute(
                "SELECT * FROM pipeline_node_output WHERE task_id = %s ORDER BY created_at ASC",
                (task_id,),
            )
            output_rows = cursor.fetchall()
    task = _task_from_row(row)
    task["nodes"] = [_node_from_row(node) for node in node_rows]
    task["outputs"] = {
        row["node_code"]: _json_loads(row["output_json"], {})
        for row in output_rows
    }
    return task


def _coerce_int(value: Any) -> int | None:
    """安全转 int：'null'/''/None/非数字一律返回 None，不抛异常。

    JSON_EXTRACT 命中 JSON null 时 JSON_UNQUOTE 会返回字符串 'null'，
    直接 int('null') 会 ValueError，进而让整个列表接口 400。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text or text.lower() in {"null", "none", "nan"}:
        return None
    try:
        return int(float(text)) if "." in text else int(text)
    except (TypeError, ValueError):
        return None


def list_review_items(limit: int = 50, statuses: list[str] | None = None, *, cancelled: bool = False) -> dict[str, Any]:
    init_db()
    limit = max(1, min(int(limit or 50), 200))
    allowed_statuses = [
        str(status).strip()
        for status in (statuses or [NODE_NEED_REVIEW, NODE_FAILED])
        if str(status).strip()
    ]
    if not allowed_statuses:
        allowed_statuses = [NODE_NEED_REVIEW, NODE_FAILED]
    placeholders = ", ".join(["%s"] * len(allowed_statuses))
    if cancelled:
        # One representative node per cancelled task, including tasks whose nodes were skipped.
        condition = """t.task_status = %s AND n.node_code = (
            SELECT n2.node_code FROM pipeline_task_node n2 WHERE n2.task_id = t.id
            ORDER BY (n2.node_status = 'failed') DESC, n2.updated_at DESC, n2.node_code LIMIT 1
        )"""
        params = (TASK_CANCELLED, limit)
        order_by = "t.updated_at"
    else:
        condition = f"n.node_status IN ({placeholders}) AND t.task_status <> %s"
        params = (*allowed_statuses, TASK_CANCELLED, limit)
        order_by = "n.updated_at"
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT
                    t.id AS task_id,
                    t.task_type,
                    t.task_status,
                    t.payload_json,
                    t.created_at AS task_created_at,
                    t.updated_at AS task_updated_at,
                    n.node_code,
                    n.node_name,
                    n.node_status,
                    n.error_message AS node_error_message,
                    n.updated_at AS node_updated_at,
                    o.output_json,
                    NULLIF(
                        COALESCE(
                            JSON_UNQUOTE(JSON_EXTRACT(o.output_json, '$.formula_id')),
                            JSON_UNQUOTE(JSON_EXTRACT(fi.output_json, '$.formula_id')),
                            JSON_UNQUOTE(JSON_EXTRACT(fs.output_json, '$.formula_id'))
                        ),
                        'null'
                    ) AS formula_id
                FROM pipeline_task_node n
                JOIN pipeline_task t ON t.id = n.task_id
                LEFT JOIN pipeline_node_output o
                    ON o.task_id = n.task_id AND o.node_code = n.node_code
                LEFT JOIN pipeline_node_output fi
                    ON fi.task_id = n.task_id AND fi.node_code = 'formula_input_build'
                LEFT JOIN pipeline_node_output fs
                    ON fs.task_id = n.task_id AND fs.node_code = 'formula_standardize'
                WHERE {condition}
                ORDER BY {order_by} DESC
                LIMIT %s
                """,
                params,
            )
            rows = cursor.fetchall()

    items = []
    for row in rows:
        items.append(
            {
                "task_id": row["task_id"],
                "task_type": row["task_type"],
                "task_status": row["task_status"],
                "task_payload": _json_loads(row["payload_json"], {}),
                "task_created_at": str(row["task_created_at"]),
                "task_updated_at": str(row["task_updated_at"]),
                "node_code": row["node_code"],
                "node_name": row["node_name"],
                "node_status": row["node_status"],
                "node_error_message": row["node_error_message"],
                "node_updated_at": str(row["node_updated_at"]),
                "formula_id": _coerce_int(row.get("formula_id")),
                "output": _json_loads(row["output_json"], {}),
            }
        )
    return {"ok": True, "items": items}


def list_formula_formalization_items(limit: int = 100) -> dict[str, Any]:
    """List completed provisional calculations that still need formal review."""
    init_db()
    limit = max(1, min(int(limit or 100), 200))
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SHOW TABLES LIKE 'formula_calculation_current'")
            has_calculation_tables = bool(cursor.fetchone())
            published_select = (
                "published.result_stage AS published_result_stage,"
                if has_calculation_tables else "NULL AS published_result_stage,"
            )
            published_joins = (
                "LEFT JOIN formula_calculation_current current_calc ON current_calc.formula_id=p.formula_id "
                "LEFT JOIN formula_calculation_run published ON published.id=current_calc.published_run_id"
                if has_calculation_tables else ""
            )
            published_condition = (
                "OR published.result_stage='provisional'" if has_calculation_tables else ""
            )
            published_group = ", published.result_stage" if has_calculation_tables else ""
            cursor.execute(
                f"""
                SELECT t.id AS task_id, t.task_status, t.payload_json,
                       n.node_status, n.updated_at AS node_updated_at,
                       CAST(JSON_UNQUOTE(JSON_EXTRACT(fi.output_json,'$.formula_id')) AS UNSIGNED) AS formula_id,
                       p.standardization_coverage, p.unmatched_ingredient_count,
                       p.overall_status, p.quality_metrics_json,
                       f.confirmation_status AS formula_confirmation_status,
                       sp.standard_product_name, b.standard_brand_name,
                       inp.result_stage AS input_result_stage, inp.quality_flags_json,
                       rq.task_id AS recalculation_task_id, rq.waiting_reason,
                       {published_select}
                       GROUP_CONCAT(DISTINCT CASE WHEN ii.match_status='unmatched' AND ii.is_ignored=0
                           THEN ii.raw_name END ORDER BY ii.position SEPARATOR '｜') AS unmatched_names,
                       JSON_UNQUOTE(JSON_EXTRACT(po.output_json,'$.review_candidate_id')) AS product_review_candidate_id
                FROM pipeline_task t
                JOIN pipeline_task_node n ON n.task_id=t.id AND n.node_code='ingredient_extract'
                JOIN pipeline_node_output fi ON fi.task_id=t.id AND fi.node_code='formula_input_build'
                LEFT JOIN pipeline_node_output po ON po.task_id=t.id AND po.node_code='product_standardize'
                LEFT JOIN pipeline_recalculation_request rq ON rq.task_id=t.id
                JOIN catfood_formula_feature_profile p
                  ON p.formula_id=CAST(JSON_UNQUOTE(JSON_EXTRACT(fi.output_json,'$.formula_id')) AS UNSIGNED)
                JOIN catfood_standard_formula f ON f.formula_id=p.formula_id
                JOIN catfood_standard_product sp ON sp.product_id=f.product_id
                JOIN catfood_standard_brand b ON b.brand_id=sp.brand_id
                JOIN catfood_formula_feature_input inp ON inp.formula_id=p.formula_id
                {published_joins}
                LEFT JOIN catfood_formula_ingredient_item ii ON ii.formula_id=p.formula_id
                WHERE n.node_status='success'
                  AND t.task_status<>'cancelled'
                  AND (p.overall_status='provisional_ready' {published_condition} OR rq.task_id IS NOT NULL)
                GROUP BY t.id, t.task_status, t.payload_json, n.node_status, n.updated_at,
                         p.formula_id, p.standardization_coverage, p.unmatched_ingredient_count,
                         p.overall_status, p.quality_metrics_json, f.confirmation_status,
                         sp.standard_product_name, b.standard_brand_name, inp.result_stage,
                         inp.quality_flags_json {published_group}, product_review_candidate_id,
                         rq.task_id, rq.waiting_reason
                ORDER BY n.updated_at DESC
                LIMIT %s
                """,
                (limit,),
            )
            rows = cursor.fetchall()
    items = []
    for row in rows:
        task_payload = _json_loads(row.get("payload_json"), {})
        flags = _json_loads(row.get("quality_flags_json"), [])
        names = [value for value in str(row.get("unmatched_names") or "").split("｜") if value]
        items.append({
            "task_id": str(row["task_id"]),
            "task_status": row["task_status"],
            "task_payload": task_payload,
            "node_code": "ingredient_extract",
            "node_name": "原料特征生成",
            "node_status": row["node_status"],
            "node_updated_at": str(row["node_updated_at"]),
            "formula_id": int(row["formula_id"]),
            "brand": task_payload.get("brand_name") or row.get("standard_brand_name"),
            "product_name": task_payload.get("product_name") or row.get("standard_product_name"),
            "coverage": float(row.get("standardization_coverage") or 0),
            "unmatched_count": int(row.get("unmatched_ingredient_count") or 0),
            "unmatched_names": names,
            "overall_status": row.get("overall_status"),
            "result_stage": row.get("published_result_stage") or row.get("input_result_stage"),
            "input_result_stage": row.get("input_result_stage"),
            "quality_flags": flags,
            "formula_confirmation_status": row.get("formula_confirmation_status"),
            "product_review_candidate_id": _coerce_int(row.get("product_review_candidate_id")),
            "recalculation_pending": bool(row.get('recalculation_task_id')),
            "recalculation_message": row.get('waiting_reason') or (
                '等待当前流程结束及正式门禁通过' if row.get('recalculation_task_id') else ''),
            "can_formalize": not row.get('recalculation_task_id'),
        })
    return {"ok": True, "items": items, "count": len(items)}


def start_formula_formalization(task_id: str, formula_id: int) -> dict[str, Any]:
    """Persist intent; the dispatcher alone checks gates and starts another round."""
    from services import pipeline_recalculation_service as requests
    task = get_task(task_id)
    if not task or requests.task_formula_id(task) != int(formula_id):
        raise ValueError("任务与配方不匹配")
    requests.request(task_id, "formula_input_build", "人工申请正式重算")
    return {"ok": True, "task_id": task_id, "formula_id": int(formula_id),
            "status": "waiting", "message": "已登记，当前流程结束且正式门禁通过后自动重算"}


def _set_task_status(
    conn: pymysql.connections.Connection,
    task_id: str,
    status: str,
    error_message: str | None = None,
) -> None:
    now = utc_now()
    finished_at = now if status in {TASK_DONE, TASK_FAILED, TASK_CANCELLED, TASK_NEED_REVIEW} else None
    with conn.cursor() as cursor:
        cursor.execute(
            """
            UPDATE pipeline_task
            SET task_status = %s,
                error_message = %s,
                updated_at = %s,
                finished_at = COALESCE(%s, finished_at)
            WHERE id = %s
            """,
            (status, error_message, now, finished_at, task_id),
        )


def _set_node_status(
    conn: pymysql.connections.Connection,
    task_id: str,
    node_code: str,
    status: str,
    error_message: str | None = None,
) -> None:
    now = utc_now()
    started_at = now if status == NODE_RUNNING else None
    finished_at = now if status in {NODE_SUCCESS, NODE_FAILED, NODE_NEED_REVIEW, NODE_SKIPPED} else None
    with conn.cursor() as cursor:
        cursor.execute(
            """
            UPDATE pipeline_task_node
            SET node_status = %s,
                claim_token = NULL,
                next_attempt_at = NULL,
                error_message = %s,
                started_at = COALESCE(%s, started_at),
                finished_at = COALESCE(%s, finished_at),
                updated_at = %s
            WHERE task_id = %s AND node_code = %s
            """,
            (status, error_message, started_at, finished_at, now, task_id, node_code),
        )


def _delete_node_output(conn: pymysql.connections.Connection, task_id: str, node_code: str) -> None:
    with conn.cursor() as cursor:
        cursor.execute(
            "DELETE FROM pipeline_node_output WHERE task_id = %s AND node_code = %s",
            (task_id, node_code),
        )


def _save_node_output(
    conn: pymysql.connections.Connection,
    task_id: str,
    node_code: str,
    output: dict[str, Any],
) -> None:
    now = utc_now()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO pipeline_node_output
                (id, task_id, node_code, output_json, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                output_json = VALUES(output_json),
                updated_at = VALUES(updated_at)
            """,
            (
                f"{task_id}:{node_code}",
                task_id,
                node_code,
                _json_dumps(output),
                now,
                now,
            ),
        )


def _load_callable(callable_path: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    module_name, function_name = callable_path.rsplit(".", 1)
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError:
        module = importlib.import_module(f"app.{module_name}")
    return getattr(module, function_name)


def _output_for(task: dict[str, Any], node_code: str) -> dict[str, Any]:
    output = task.get("outputs", {}).get(node_code)
    return output if isinstance(output, dict) else {}


def build_node_input(task: dict[str, Any], node_def: NodeDefinition) -> dict[str, Any]:
    payload = dict(task.get("payload") or {})
    payload.update(node_def.payload_patch)
    payload.setdefault("orchestrator_task_id", task["id"])
    payload.setdefault("orchestrator_node_code", node_def.node_code)

    if task["task_type"] == "catfood_temp_analysis":
        if node_def.node_code == "ocr_formula":
            image_path_value = payload.get("image_path")
            image_path = Path(str(image_path_value)).expanduser() if image_path_value else None
            return {
                "orchestrator_task_id": task["id"],
                "orchestrator_node_code": node_def.node_code,
                "image_path": str(image_path) if image_path else None,
                "image_dir": str(image_path.parent) if image_path else None,
                "image_glob": image_path.name if image_path else None,
                "image_id": payload.get("image_id"),
                "product_name": payload.get("product_name") or "",
                "original_filename": payload.get("original_filename"),
                "sha256": payload.get("sha256"),
                "incremental_only": True,
                "reparse_current_upload": True,
                "move_success_images": False,
            }
        if node_def.node_code == "temp_product_process":
            ocr_output = _output_for(task, "ocr_formula")
            return {
                "orchestrator_task_id": task["id"],
                "orchestrator_node_code": node_def.node_code,
                "submission_id": payload.get("submission_id"),
                "submitted_by_user_id": payload.get("submitted_by_user_id") or payload.get("user_id"),
                "brand_name": payload.get("brand_name") or "",
                "product_name": payload.get("product_name") or "",
                "ocr_output": ocr_output,
                "source_id": ocr_output.get("source_id"),
                "parsed_row_id": ocr_output.get("parsed_row_id"),
            }

    if task["task_type"] == "catfood_image_analysis":
        if node_def.node_code == "ocr_formula":
            image_path_value = payload.get("image_path")
            image_path = Path(str(image_path_value)).expanduser() if image_path_value else None
            return {
                "orchestrator_task_id": task["id"],
                "orchestrator_node_code": node_def.node_code,
                "image_path": str(image_path) if image_path else None,
                "image_dir": str(image_path.parent) if image_path else None,
                "image_glob": image_path.name if image_path else None,
                "image_id": payload.get("image_id"),
                "product_name": payload.get("product_name"),
                "original_filename": payload.get("original_filename"),
                "sha256": payload.get("sha256"),
                "incremental_only": True,
                "reparse_current_upload": True,
                "move_success_images": False,
            }
        if node_def.node_code == "ingredient_extract":
            formula_output = _output_for(task, "formula_input_build")
            return {
                "orchestrator_task_id": task["id"],
                "orchestrator_node_code": node_def.node_code,
                "formula_id": formula_output.get("formula_id"),
            }
        if node_def.node_code == "brand_standardize":
            ocr_output = _output_for(task, "ocr_formula")
            return {
                "orchestrator_task_id": task["id"],
                "orchestrator_node_code": node_def.node_code,
                "source_id": ocr_output.get("source_id"),
                "parsed_row_id": ocr_output.get("parsed_row_id"),
                "file_sha256": ocr_output.get("file_sha256"),
                "image_id": payload.get("image_id"),
                "brand_name": payload.get("brand_name"),
            }
        if node_def.node_code == "product_standardize":
            brand_output = _output_for(task, "brand_standardize")
            formula_precheck_output = _output_for(task, "formula_precheck")
            product_name_candidates: list[str] = []
            standard_brand_name = str(brand_output.get("standard_brand_name") or "").strip()
            for value in (
                payload.get("product_name"),
                brand_output.get("ocr_brand_name"),
                brand_output.get("raw_product_name"),
            ):
                candidate = str(value or "").strip()
                if candidate and candidate != standard_brand_name and candidate not in product_name_candidates:
                    product_name_candidates.append(candidate)
            return {
                "orchestrator_task_id": task["id"],
                "orchestrator_node_code": node_def.node_code,
                "source_id": brand_output.get("source_id"),
                "brand_id": brand_output.get("brand_id"),
                "product_name_candidates": product_name_candidates,
                "product_name": product_name_candidates[0] if product_name_candidates else payload.get("product_name"),
                "formula_precheck": formula_precheck_output,
            }
        if node_def.node_code == "formula_precheck":
            brand_output = _output_for(task, "brand_standardize")
            return {
                "orchestrator_task_id": task["id"],
                "orchestrator_node_code": node_def.node_code,
                "source_id": brand_output.get("source_id"),
                "parsed_row_id": brand_output.get("parsed_row_id"),
                "file_sha256": brand_output.get("file_sha256"),
                "brand_id": brand_output.get("brand_id"),
                "standard_brand_name": brand_output.get("standard_brand_name"),
            }
        if node_def.node_code == "formula_standardize":
            product_output = _output_for(task, "product_standardize")
            return {
                "orchestrator_task_id": task["id"],
                "orchestrator_node_code": node_def.node_code,
                "source_id": product_output.get("source_id"),
                "brand_id": product_output.get("brand_id"),
                "product_id": product_output.get("product_id"),
            }
        if node_def.node_code == "formula_input_build":
            formula_output = _output_for(task, "formula_standardize")
            return {
                "orchestrator_task_id": task["id"],
                "orchestrator_node_code": node_def.node_code,
                "formula_id": formula_output.get("formula_id"),
            }
        if node_def.node_code in {"science_feature_materialize", "ingredient_standardize"}:
            formula_input = _output_for(task, "formula_input_build")
            return {
                "orchestrator_task_id": task["id"],
                "orchestrator_node_code": node_def.node_code,
                "formula_id": formula_input.get("formula_id"),
                "batch_id": f"calc-{formula_input['calculation_run_id']}" if formula_input.get("calculation_run_id") else f"upload-{task['id']}",
            }
        if node_def.node_code == "formula_profile":
            formula_input = _output_for(task, "formula_input_build")
            return {
                "orchestrator_task_id": task["id"],
                "orchestrator_node_code": node_def.node_code,
                "formula_id": formula_input.get("formula_id"),
                "batch_id": f"calc-{formula_input['calculation_run_id']}" if formula_input.get("calculation_run_id") else f"upload-{task['id']}",
            }
        if node_def.node_code in {"product_portrait_summary", "market_profile_build"}:
            formula_input = _output_for(task, "formula_input_build")
            return {
                "orchestrator_task_id": task["id"],
                "orchestrator_node_code": node_def.node_code,
                "formula_id": formula_input.get("formula_id"),
                **({"scope": "full_market"} if node_def.node_code == "market_profile_build" else {}),
            }

    return payload


def _node_map(task: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {node["node_code"]: node for node in task["nodes"]}


def _downstream_node_codes(task_type: str, node_code: str) -> set[str]:
    definitions = get_pipeline_definition(task_type)
    dependents: dict[str, list[str]] = {}
    for node_def in definitions:
        for dep_code in node_def.depends_on:
            dependents.setdefault(dep_code, []).append(node_def.node_code)

    downstream: set[str] = set()
    stack = list(dependents.get(node_code, []))
    while stack:
        current = stack.pop()
        if current in downstream:
            continue
        downstream.add(current)
        stack.extend(dependents.get(current, []))
    return downstream


def _refresh_ready_nodes(task: dict[str, Any]) -> bool:
    changed = False
    payload = task["payload"]
    nodes_by_code = _node_map(task)
    definitions = get_pipeline_definition(task["task_type"])
    with _connect() as conn:
        for node_def in sorted(definitions, key=lambda item: item.priority):
            node = nodes_by_code.get(node_def.node_code)
            if not node or node["node_status"] not in {NODE_PENDING, NODE_BLOCKED}:
                continue

            missing_fields = [
                field_name
                for field_name in node_def.required_task_fields
                if payload.get(field_name) in (None, "", [])
            ]
            if missing_fields:
                if node_def.skippable:
                    _set_node_status(conn, task["id"], node_def.node_code, NODE_SKIPPED, "缺少可选输入，节点跳过")
                else:
                    _set_node_status(
                        conn,
                        task["id"],
                        node_def.node_code,
                        NODE_BLOCKED,
                        f"缺少任务输入字段: {', '.join(missing_fields)}",
                    )
                changed = True
                continue

            dependencies_ready = True
            for dep_code in node_def.depends_on:
                dep_node = nodes_by_code.get(dep_code)
                if not dep_node or dep_node["node_status"] not in {NODE_SUCCESS, NODE_SKIPPED}:
                    dependencies_ready = False
                    break
            if not dependencies_ready:
                continue

            _set_node_status(conn, task["id"], node_def.node_code, NODE_READY)
            changed = True
        conn.commit()
    return changed


def _call_node(task: dict[str, Any], node_def: NodeDefinition) -> dict[str, Any]:
    if not node_def.callable_path:
        raise ValueError(f"节点未配置 callable_path: {node_def.node_code}")
    payload = build_node_input(task, node_def)
    func = _load_callable(node_def.callable_path)
    if node_def.node_code in {"formula_input_build", "ingredient_extract"}:
        result = func(formula_id=int(payload.get("formula_id")), apply=True)
    else:
        result = func(payload)
    if not isinstance(result, dict):
        return {"ok": True, "result": result}
    return result


def _execute_ready_node(task: dict[str, Any], node_def: NodeDefinition) -> None:
    token = "manual:" + uuid.uuid4().hex
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT task_status FROM pipeline_task WHERE id=%s FOR UPDATE", (task["id"],))
            row = cursor.fetchone()
            if not row or row["task_status"] in {TASK_CANCELLED, TASK_DONE, TASK_FAILED, TASK_NEED_REVIEW}:
                return
            cursor.execute("UPDATE pipeline_task_node SET node_status=%s,claim_token=%s,"
                           "attempt_count=attempt_count+1,started_at=%s,updated_at=%s "
                           "WHERE task_id=%s AND node_code=%s AND node_status=%s",
                           (NODE_RUNNING, token, utc_now(), utc_now(), task["id"], node_def.node_code, NODE_READY))
            if cursor.rowcount != 1:
                return
        _set_task_status(conn, task["id"], TASK_PROCESSING)
        conn.commit()
    try:
        output = _call_node(task, node_def)
    except Exception as exc:
        apply_node_result(task["id"], node_def.node_code, call_status="failed",
                          error_message=str(exc), claim_token=token)
        return
    apply_node_result(task["id"], node_def.node_code,
                      call_status="success" if output.get("ok", True) else "failed",
                      output=output, claim_token=token)


def _finalize_task_if_possible(task_id: str) -> None:
    task = get_task(task_id)
    if not task:
        return
    statuses = [node["node_status"] for node in task["nodes"]]
    if any(status == NODE_FAILED for status in statuses):
        return
    if any(status == NODE_NEED_REVIEW for status in statuses):
        with _connect() as conn:
            _set_task_status(conn, task_id, TASK_NEED_REVIEW, "存在需要人工复核的节点")
            conn.commit()
        return
    with _connect() as conn:
        if all(status in {NODE_SUCCESS, NODE_SKIPPED} for status in statuses):
            _set_task_status(conn, task_id, TASK_DONE)
        elif any(status == NODE_BLOCKED for status in statuses):
            _set_task_status(conn, task_id, TASK_WAITING_INPUT)
        conn.commit()


def _complete_exact_formula_reuse(task_id: str, output: dict[str, Any]) -> bool:
    """Finish a submission from a current, already-materialized exact formula.

    Product standardization has already established the strict identity boundary:
    one same-brand product, an exact ingredient fingerprint, a strong name/alias
    match and no nutrition conflict.  We only bypass calculation when the current
    portrait loader also considers the stored result fresh and valid.
    """
    from services.formula_calculation_service import enabled
    if enabled():
        return False  # Formula input includes all rule/knowledge versions; reuse there.
    if not output.get("exact_formula_reuse"):
        return False
    product_id = output.get("product_id")
    formula_id = output.get("formula_id")
    if not product_id or not formula_id:
        return False

    from services.guardian_product_portrait_service import load_product_portraits

    if int(formula_id) not in load_product_portraits([int(formula_id)]):
        return False

    reused_output = {
        "ok": True,
        "source_id": output.get("source_id"),
        "brand_id": output.get("brand_id"),
        "product_id": int(product_id),
        "formula_id": int(formula_id),
        "formula_version": output.get("formula_version"),
        "formula_status": "matched",
        "overall_status": "matched",
        "reused_existing_result": True,
    }
    with _connect() as conn:
        _save_node_output(conn, task_id, "formula_standardize", reused_output)
        for node_def in get_pipeline_definition("catfood_image_analysis"):
            if node_def.node_code in {
                "formula_standardize",
                "formula_input_build",
                "ingredient_extract",
                "science_feature_materialize",
                "ingredient_standardize",
                "product_portrait_summary",
                "formula_profile",
                "market_profile_build",
            }:
                _set_node_status(
                    conn,
                    task_id,
                    node_def.node_code,
                    NODE_SKIPPED,
                    "精确匹配已有配方，复用有效画像",
                )
        _set_task_status(conn, task_id, TASK_DONE)
        conn.commit()
    return True


def run_task(task_id: str, *, max_steps: int = 100) -> dict[str, Any]:
    task = get_task(task_id)
    if not task:
        raise ValueError(f"task_id 不存在: {task_id}")
    if task["task_status"] in {TASK_DONE, TASK_FAILED, TASK_CANCELLED, TASK_NEED_REVIEW}:
        return task

    steps = 0
    while steps < max_steps:
        task = get_task(task_id)
        if not task or task["task_status"] in {TASK_DONE, TASK_FAILED, TASK_CANCELLED, TASK_NEED_REVIEW}:
            break
        _refresh_ready_nodes(task)
        task = get_task(task_id)
        if not task:
            break
        ready_nodes = [
            node
            for node in task["nodes"]
            if node["node_status"] == NODE_READY
        ]
        if not ready_nodes:
            break
        definitions = {node.node_code: node for node in get_pipeline_definition(task["task_type"])}
        ready_nodes.sort(key=lambda item: item["priority"])
        _execute_ready_node(task, definitions[ready_nodes[0]["node_code"]])
        steps += 1

    _finalize_task_if_possible(task_id)
    return get_task(task_id) or {"id": task_id}


def _set_if_missing(output: dict[str, Any], key: str, value: Any) -> None:
    if not _is_non_empty(output.get(key)) and _is_non_empty(value):
        output[key] = value


def _unwrap_node_output_envelope(output: dict[str, Any]) -> dict[str, Any]:
    """Flatten common API envelopes before saving and validating node output."""
    if not isinstance(output, dict):
        return {}

    for envelope_key in ("data", "result", "item"):
        nested = output.get(envelope_key)
        if not isinstance(nested, dict):
            continue
        if not nested:
            continue
        flattened = dict(nested)
        for key, value in output.items():
            if key == envelope_key:
                continue
            if key == "ok" or not _is_non_empty(flattened.get(key)):
                flattened[key] = value
        return flattened

    return dict(output)


def _repair_incomplete_standardization_output(
    task: dict[str, Any],
    node_code: str,
    output: dict[str, Any],
) -> dict[str, Any]:
    status_field = STANDARDIZATION_STATUS_FIELDS.get(node_code)
    if not status_field or str(output.get(status_field) or "").strip():
        return output

    definitions = {node.node_code: node for node in get_pipeline_definition(task["task_type"])}
    node_def = definitions.get(node_code)
    if not node_def or not node_def.callable_path:
        return output

    try:
        repaired = _call_node(task, node_def)
    except Exception:
        return output
    repaired = _unwrap_node_output_envelope(repaired)
    if not isinstance(repaired, dict) or not str(repaired.get(status_field) or "").strip():
        return output

    merged = dict(repaired)
    for key, value in output.items():
        if not _is_non_empty(merged.get(key)):
            merged[key] = value
    return _augment_node_output(task, node_code, merged)


def _repair_incomplete_formula_input_output(
    task: dict[str, Any],
    node_code: str,
    output: dict[str, Any],
) -> dict[str, Any]:
    if node_code != "formula_input_build" or str(output.get("build_status") or "").strip():
        return output

    formula_output = _output_for(task, "formula_standardize")
    formula_id = output.get("formula_id") or formula_output.get("formula_id")
    if not formula_id:
        return output

    definitions = {node.node_code: node for node in get_pipeline_definition(task["task_type"])}
    node_def = definitions.get(node_code)
    if not node_def or not node_def.callable_path:
        return output

    try:
        repaired = _call_node(task, node_def)
    except Exception:
        return output
    repaired = _unwrap_node_output_envelope(repaired)
    if not isinstance(repaired, dict) or not str(repaired.get("build_status") or "").strip():
        return output

    merged = dict(repaired)
    for key, value in output.items():
        if not _is_non_empty(merged.get(key)):
            merged[key] = value
    return _augment_node_output(task, node_code, merged)


def _repair_incomplete_ingredient_extract_output(
    task: dict[str, Any],
    node_code: str,
    output: dict[str, Any],
) -> dict[str, Any]:
    """Recover a generated Profile when an API response omitted its status fields."""
    if node_code != "ingredient_extract" or str(output.get("overall_status") or "").strip():
        return output

    formula_input = _output_for(task, "formula_input_build")
    formula_standardize = _output_for(task, "formula_standardize")
    formula_id = output.get("formula_id") or formula_input.get("formula_id") or formula_standardize.get("formula_id")
    if not formula_id:
        return output

    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM catfood_formula_feature_profile WHERE formula_id=%s",
                (int(formula_id),),
            )
            profile = cursor.fetchone()
    if not profile or not str(profile.get("overall_status") or "").strip():
        return output

    repaired = dict(output)
    repaired["formula_id"] = int(formula_id)
    repaired["overall_status"] = profile["overall_status"]
    repaired["profile"] = profile
    repaired["profile_recovered_from_database"] = True
    return _augment_node_output(task, node_code, repaired)


def _merge_identity_fields(output: dict[str, Any], *sources: dict[str, Any]) -> None:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in (
            "source_id",
            "parsed_row_id",
            "product_key",
            "brand_id",
            "product_id",
            "formula_id",
            "brand",
            "product_name",
            "ingredient_composition",
            "ingredients",
        ):
            _set_if_missing(output, key, source.get(key))
        parsed = source.get("parsed")
        if isinstance(parsed, dict):
            _set_if_missing(output, "parsed_row_id", parsed.get("id"))
            _set_if_missing(output, "source_id", parsed.get("source_id"))
            _set_if_missing(output, "brand", parsed.get("brand"))
            _set_if_missing(output, "product_name", parsed.get("product_name"))
            _set_if_missing(output, "ingredient_composition", parsed.get("ingredient_composition"))
            if not isinstance(output.get("parsed"), dict):
                output["parsed"] = parsed


def _augment_node_output(task: dict[str, Any], node_code: str, output: dict[str, Any]) -> dict[str, Any]:
    output = dict(output or {})
    if task.get("task_type") != "catfood_image_analysis":
        return output

    ocr_output = _output_for(task, "ocr_formula")
    extract_output = _output_for(task, "ingredient_extract")
    standardize_output = _output_for(task, "ingredient_standardize")

    if node_code == "ingredient_extract":
        _merge_identity_fields(output, ocr_output)
    elif node_code == "science_feature_materialize":
        _merge_identity_fields(output, extract_output, ocr_output)
    elif node_code == "ingredient_standardize":
        _merge_identity_fields(output, extract_output, ocr_output)
    elif node_code == "formula_profile":
        _merge_identity_fields(output, standardize_output, extract_output, ocr_output)
        nested = output.get("standardized_ingredients")
        if isinstance(nested, dict):
            _merge_identity_fields(output, nested)
    elif node_code == "market_profile_build":
        _merge_identity_fields(output, standardize_output, extract_output, ocr_output)

    return output


def apply_node_result(
    task_id: str,
    node_code: str,
    *,
    call_status: str,
    output: dict[str, Any] | None = None,
    error_message: str | None = None,
    claim_token: str | None = None,
) -> dict[str, Any]:
    task = get_task(task_id)
    if not task:
        raise ValueError(f"task_id 不存在: {task_id}")
    nodes_by_code = _node_map(task)
    if node_code not in nodes_by_code:
        raise ValueError(f"节点不存在: {task_id}/{node_code}")

    if task.get("task_status") == TASK_CANCELLED:
        return task
    active_token = nodes_by_code[node_code].get("claim_token")
    if active_token and claim_token != active_token:
        raise ValueError("节点已被其他执行轮次认领，请刷新任务")
    if claim_token and active_token != claim_token:
        return task
    output = _unwrap_node_output_envelope(dict(output or {}))
    output = _augment_node_output(task, node_code, output)
    normalized_status = str(call_status or "").strip().lower()
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT n.claim_token,t.task_status FROM pipeline_task_node n "
                           "JOIN pipeline_task t ON t.id=n.task_id "
                           "WHERE n.task_id=%s AND n.node_code=%s FOR UPDATE", (task_id, node_code))
            current = cursor.fetchone()
            if current and (current["task_status"] == TASK_CANCELLED or
                            (current.get("claim_token") and current.get("claim_token") != claim_token) or
                            (claim_token and current.get("claim_token") != claim_token)):
                conn.rollback()
                return get_task(task_id) or {"id": task_id}
        if normalized_status in SUCCESS_CALL_STATUSES:
            output = _repair_incomplete_standardization_output(task, node_code, output)
            output = _repair_incomplete_formula_input_output(task, node_code, output)
            output = _repair_incomplete_ingredient_extract_output(task, node_code, output)
        if output:
            _save_node_output(conn, task_id, node_code, output)

        if normalized_status in FAILURE_CALL_STATUSES:
            reason = (
                error_message
                or output.get("error_message")
                or output.get("error")
                or output.get("message")
                or "节点调用失败"
            )
            reason = str(reason)
            _set_node_status(conn, task_id, node_code, NODE_FAILED, reason)
            _set_task_status(conn, task_id, TASK_FAILED, reason)
            conn.commit()
            return get_task(task_id) or {"id": task_id}

        if normalized_status in WAITING_CALL_STATUSES:
            _set_node_status(conn, task_id, node_code, NODE_WAITING_RESULT, error_message or "等待节点结果")
            _set_task_status(conn, task_id, TASK_PROCESSING)
            conn.commit()
            return get_task(task_id) or {"id": task_id}

        if normalized_status not in SUCCESS_CALL_STATUSES:
            raise ValueError(f"unsupported call_status: {call_status}")

        check = output_check(node_code, output, task["payload"])
        _set_node_status(conn, task_id, node_code, check.status, None if check.passed else check.reason)
        if check.status == NODE_SUCCESS:
            _set_task_status(conn, task_id, TASK_PROCESSING)
        elif check.status == NODE_NEED_REVIEW:
            _set_task_status(conn, task_id, TASK_NEED_REVIEW, check.reason)
        elif check.status == NODE_WAITING_RESULT:
            _set_task_status(conn, task_id, TASK_PROCESSING)
        else:
            _set_task_status(conn, task_id, TASK_FAILED, check.reason)
        conn.commit()

    if (
        node_code == "product_standardize"
        and check.status == NODE_SUCCESS
        and _complete_exact_formula_reuse(task_id, output)
    ):
        wake_dispatcher()
        return get_task(task_id) or {"id": task_id}

    if node_code == 'formula_input_build' and check.passed and output.get('reused_calculation'):
        with _connect() as conn:
            for code in ('ingredient_extract', 'science_feature_materialize', 'ingredient_standardize',
                         'product_portrait_summary', 'formula_profile'):
                _set_node_status(conn, task_id, code, NODE_SKIPPED, '复用相同输入与规则版本的已发布结果')
            conn.commit()

    refreshed = get_task(task_id)
    if refreshed and refreshed["task_status"] not in {TASK_DONE, TASK_FAILED, TASK_CANCELLED, TASK_NEED_REVIEW}:
        _refresh_ready_nodes(refreshed)
    _finalize_task_if_possible(task_id)
    wake_dispatcher()
    return get_task(task_id) or {"id": task_id}


def cancel_task(task_id: str, reason: str | None = None) -> dict[str, Any]:
    task = get_task(task_id)
    if not task:
        raise ValueError(f"task_id 不存在: {task_id}")
    with _connect() as conn:
        _set_task_status(conn, task_id, TASK_CANCELLED, reason or "人工作废")
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE pipeline_task_node
                SET node_status = %s,
                    claim_token = NULL,
                    error_message = COALESCE(%s, error_message),
                    updated_at = %s
                WHERE task_id = %s
                  AND node_status NOT IN (%s, %s)
                """,
                (NODE_SKIPPED, reason or "人工作废", utc_now(), task_id, NODE_SUCCESS, NODE_FAILED),
            )
        conn.commit()
    return get_task(task_id) or {"id": task_id}


def apply_manual_ocr_text(task_id: str, ocr_text: str, reviewer: str | None = None) -> dict[str, Any]:
    text = str(ocr_text or "").strip()
    if not text:
        raise ValueError("OCR 文本不能为空")
    task = get_task(task_id)
    if not task:
        raise ValueError(f"task_id 不存在: {task_id}")
    # Manual review edits only the OCR text. Preserve structured nutrition,
    # source identifiers and other ingestion metadata from the original result.
    output = dict(_output_for(task, "ocr_formula"))
    output.update({
        "ocr_text": text,
        "manual_review": True,
        "reviewer": reviewer,
        "reviewed_at": utc_now(),
    })
    return apply_node_result(task_id, "ocr_formula", call_status="success", output=output)


def reset_node_for_reextract(task_id: str, node_code: str, reason: str | None = None) -> dict[str, Any]:
    task = get_task(task_id)
    if not task:
        raise ValueError(f"task_id 不存在: {task_id}")
    definitions = {node.node_code: node for node in get_pipeline_definition(task["task_type"])}
    if node_code not in definitions:
        raise ValueError(f"节点不存在: {task_id}/{node_code}")

    if task["task_type"] == "catfood_image_analysis" and node_code == "ingredient_extract":
        ocr_output = _output_for(task, "ocr_formula")
        extract_output = _output_for(task, "ingredient_extract")
        source_id = ocr_output.get("source_id") or extract_output.get("source_id")
        parsed_row_id = ocr_output.get("parsed_row_id") or extract_output.get("parsed_row_id")
        product_key = extract_output.get("product_key") or ocr_output.get("product_key")
        parsed_check = _check_parsed_ingredient_ready(
            source_id=source_id,
            parsed_row_id=parsed_row_id,
            product_key=product_key,
            output=ocr_output,
        )
        if parsed_check:
            raise ValueError(f"{parsed_check.reason}，请先重跑配料表 OCR 识别")

    with _connect() as conn:
        _reset_task_nodes(conn, task, node_code, reason)
        conn.commit()
    wake_dispatcher()
    return get_task(task_id) or {"id": task_id}


def _reset_task_nodes(conn, task, node_code, reason=None):
    """Reset within the caller's transaction, including queue acknowledgement."""
    task_id = task['id']
    definition = {node.node_code: node for node in get_pipeline_definition(task['task_type'])}
    nodes = _node_map(task)
    ready = all(nodes.get(dep, {}).get('node_status') in {NODE_SUCCESS, NODE_SKIPPED}
                for dep in definition[node_code].depends_on)
    reset_codes = {node_code, *_downstream_node_codes(task['task_type'], node_code)}
    for reset_code in reset_codes:
        _delete_node_output(conn, task_id, reset_code)
        _set_node_status(conn, task_id, reset_code,
                         NODE_READY if reset_code == node_code and ready else NODE_PENDING,
                         (reason or "人工触发重新抽取") if reset_code == node_code else None)
        with conn.cursor() as cursor:
            cursor.execute("UPDATE pipeline_task_node SET attempt_count=0 WHERE task_id=%s AND node_code=%s",
                           (task_id, reset_code))
    _set_task_status(conn, task_id, TASK_PROCESSING, None)


def complete_duplicate_formula_tasks(source_ids: list[int]) -> list[str]:
    """Resume confirmed duplicate identities; compute and validate results normally."""
    from services.formula_calculation_service import enabled, requeue_sources
    if enabled():
        return requeue_sources(source_ids)
    normalized = sorted({int(value) for value in source_ids})
    if not normalized:
        return []
    placeholders = ",".join(["%s"] * len(normalized))
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""SELECT DISTINCT o.task_id,m.source_id,m.brand_id,m.product_id,m.formula_id
                    FROM pipeline_node_output o
                    JOIN pipeline_task t ON t.id=o.task_id
                    JOIN pipeline_task_node n ON n.task_id=t.id AND n.node_code='product_standardize'
                    JOIN catfood_ocr_standard_mapping m ON m.source_id=
                        CAST(JSON_UNQUOTE(JSON_EXTRACT(o.output_json,'$.source_id')) AS UNSIGNED)
                    WHERE o.node_code='ocr_formula' AND m.source_id IN ({placeholders})
                      AND t.task_status=%s AND n.node_status=%s
                      AND m.product_status='matched' AND m.formula_status='matched'
                      AND m.product_id IS NOT NULL AND m.formula_id IS NOT NULL""",
                (*normalized, TASK_NEED_REVIEW, NODE_NEED_REVIEW),
            )
            rows = list(cursor.fetchall())
    resumed = []
    for row in rows:
        apply_node_result(row['task_id'], 'product_standardize', call_status='success',
                          output={'source_id': row['source_id'], 'brand_id': row['brand_id'],
                                  'product_id': row['product_id'], 'formula_id': row['formula_id'],
                                  'product_status': 'matched', 'duplicate_formula_confirmed': True})
        resumed.append(row['task_id'])
    return resumed


def resume_brand_tasks_for_source_ids(source_ids: list[int]) -> list[str]:
    """Reset brand-review nodes linked to approved OCR source records."""
    from services.formula_calculation_service import enabled, requeue_sources
    if enabled():
        return requeue_sources(source_ids)
    normalized_ids = sorted({int(item) for item in source_ids if item is not None})
    if not normalized_ids:
        return []
    placeholders = ", ".join(["%s"] * len(normalized_ids))
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT DISTINCT o.task_id
                FROM pipeline_node_output o
                JOIN pipeline_task_node n
                  ON n.task_id = o.task_id AND n.node_code = 'brand_standardize'
                WHERE o.node_code = 'brand_standardize'
                  AND n.node_status = %s
                  AND CAST(JSON_UNQUOTE(JSON_EXTRACT(o.output_json, '$.source_id')) AS UNSIGNED)
                      IN ({placeholders})
                """,
                (NODE_NEED_REVIEW, *normalized_ids),
            )
            task_ids = [str(row["task_id"]) for row in cursor.fetchall()]
    for task_id in task_ids:
        reset_node_for_reextract(task_id, "brand_standardize", "品牌人工确认后继续标准化")
    return task_ids


def resume_product_tasks_for_source_ids(source_ids: list[int]) -> list[str]:
    """Reset product-review nodes linked to approved OCR source records."""
    from services.formula_calculation_service import enabled, requeue_sources
    if enabled():
        return requeue_sources(source_ids)
    normalized_ids = sorted({int(item) for item in source_ids if item is not None})
    if not normalized_ids:
        return []
    placeholders = ", ".join(["%s"] * len(normalized_ids))
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT DISTINCT o.task_id
                FROM pipeline_node_output o
                JOIN pipeline_task_node n
                  ON n.task_id = o.task_id AND n.node_code = 'product_standardize'
                WHERE o.node_code = 'product_standardize'
                  AND n.node_status = %s
                  AND CAST(JSON_UNQUOTE(JSON_EXTRACT(o.output_json, '$.source_id')) AS UNSIGNED)
                      IN ({placeholders})
                """,
                (NODE_NEED_REVIEW, *normalized_ids),
            )
            task_ids = [str(row["task_id"]) for row in cursor.fetchall()]
    for task_id in task_ids:
        reset_node_for_reextract(task_id, "product_standardize", "产品人工确认后继续标准化")
    return task_ids


def resume_formula_tasks_for_source_ids(
    source_ids: list[int],
    resolved_output: dict[str, Any] | None = None,
) -> list[str]:
    """Apply a manual formula-resolution result to waiting formula nodes."""
    from services.formula_calculation_service import enabled, requeue_sources
    if enabled():
        return requeue_sources(source_ids)
    normalized_ids = sorted({int(item) for item in source_ids if item is not None})
    if not normalized_ids:
        return []
    placeholders = ", ".join(["%s"] * len(normalized_ids))
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT DISTINCT o.task_id
                FROM pipeline_node_output o
                JOIN pipeline_task_node n
                  ON n.task_id = o.task_id AND n.node_code = 'formula_standardize'
                WHERE o.node_code = 'formula_standardize'
                  AND n.node_status IN (%s, %s, %s, %s, %s)
                  AND CAST(JSON_UNQUOTE(JSON_EXTRACT(o.output_json, '$.source_id')) AS UNSIGNED)
                      IN ({placeholders})
                """,
                (NODE_NEED_REVIEW, NODE_FAILED, NODE_RUNNING, NODE_SUCCESS, NODE_SKIPPED, *normalized_ids),
            )
            task_ids = [str(row["task_id"]) for row in cursor.fetchall()]

    for task_id in task_ids:
        output = dict(resolved_output or {})
        if not output:
            task = get_task(task_id)
            output = dict(_output_for(task or {}, "formula_standardize"))
        output["formula_status"] = "matched"
        apply_node_result(
            task_id,
            "formula_standardize",
            call_status="success",
            output=output,
        )
        with _connect() as conn:
            _delete_node_output(conn, task_id, "formula_input_build")
            _set_node_status(conn, task_id, "formula_input_build", NODE_READY, None)
            for downstream_code in (
                "ingredient_extract",
                "science_feature_materialize",
                "ingredient_standardize",
                "product_portrait_summary",
                "formula_profile",
                "market_profile_build",
            ):
                _delete_node_output(conn, task_id, downstream_code)
                _set_node_status(conn, task_id, downstream_code, NODE_PENDING, None)
            _set_task_status(conn, task_id, TASK_PROCESSING, None)
            conn.commit()
    wake_dispatcher()
    return task_ids


def resume_ingredient_tasks_for_formula_ids(formula_ids: list[int]) -> list[str]:
    from services.formula_calculation_service import enabled, requeue_formulas
    if enabled():
        return requeue_formulas(formula_ids, invalidate=True)
    normalized_ids = sorted({int(item) for item in formula_ids if item is not None})
    if not normalized_ids:
        return []
    placeholders = ", ".join(["%s"] * len(normalized_ids))
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""SELECT DISTINCT o.task_id FROM pipeline_node_output o
                JOIN pipeline_task_node n ON n.task_id=o.task_id AND n.node_code='ingredient_extract'
                WHERE o.node_code IN ('formula_standardize','formula_input_build','ingredient_extract')
                  AND n.node_status IN (%s,%s)
                  AND CAST(JSON_UNQUOTE(JSON_EXTRACT(o.output_json,'$.formula_id')) AS UNSIGNED) IN ({placeholders})""",
                (NODE_NEED_REVIEW, NODE_FAILED, *normalized_ids),
            )
            task_ids = [str(row["task_id"]) for row in cursor.fetchall()]
    for task_id in task_ids:
        reset_node_for_reextract(task_id, "ingredient_extract", "原料人工确认后重新生成 Profile")
    return task_ids


def _api_route_from_override(value: Any) -> ApiRoute | None:
    if not isinstance(value, dict):
        return None
    url = str(value.get("url") or "").strip()
    if not url:
        return None
    return ApiRoute(
        method=str(value.get("method") or "POST").upper(),
        url=url,
        timeout_seconds=int(value.get("timeout_seconds") or 30),
    )


def claim_ready_dispatch_jobs(
    *,
    limit: int = 10,
    task_id: str | None = None,
    task_type: str | None = None,
    node_codes: list[str] | None = None,
    api_overrides: dict[str, Any] | None = None,
    claim: bool = True,
    claim_prefix: str = "dispatch:",
) -> dict[str, Any]:
    init_db()
    limit = max(1, min(int(limit or 10), 100))
    allowed_node_codes = {str(item).strip() for item in (node_codes or []) if str(item).strip()}
    api_overrides = dict(api_overrides or {})

    if task_id:
        rows = [{"id": task_id}]
    else:
        with _connect() as conn:
            with conn.cursor() as cursor:
                if task_type:
                    cursor.execute(
                        """
                        SELECT id FROM pipeline_task
                        WHERE task_status IN (%s, %s, %s)
                          AND task_type = %s
                        ORDER BY updated_at ASC
                        LIMIT %s
                        """,
                        (TASK_CREATED, TASK_PROCESSING, TASK_WAITING_INPUT, task_type, limit * 5),
                    )
                else:
                    cursor.execute(
                        """
                        SELECT id FROM pipeline_task
                        WHERE task_status IN (%s, %s, %s)
                        ORDER BY updated_at ASC
                        LIMIT %s
                        """,
                        (TASK_CREATED, TASK_PROCESSING, TASK_WAITING_INPUT, limit * 5),
                    )
                rows = cursor.fetchall()

    jobs: list[dict[str, Any]] = []
    for row in rows:
        if len(jobs) >= limit:
            break
        task = get_task(row["id"])
        if not task or task["task_status"] in {TASK_DONE, TASK_FAILED, TASK_CANCELLED, TASK_NEED_REVIEW}:
            continue
        if task.get("payload", {}).get("awaiting_submission_commit"):
            continue
        _refresh_ready_nodes(task)
        task = get_task(row["id"])
        if not task:
            continue

        definitions = {node.node_code: node for node in get_pipeline_definition(task["task_type"])}
        ready_nodes = [
            node
            for node in task["nodes"]
            if node["node_status"] == NODE_READY
            and (not allowed_node_codes or node["node_code"] in allowed_node_codes)
        ]
        ready_nodes.sort(key=lambda item: item["priority"])

        for node in ready_nodes:
            if len(jobs) >= limit:
                break
            node_def = definitions[node["node_code"]]
            override = api_overrides.get(node_def.node_code) or api_overrides.get(f"{task['task_type']}.{node_def.node_code}")
            api_route = _api_route_from_override(override) or node_def.api
            job = {
                "task_id": task["id"],
                "task_type": task["task_type"],
                "node_code": node_def.node_code,
                "node_name": node_def.node_name,
                "api": (
                    {
                        "method": api_route.method,
                        "url": api_route.url,
                        "timeout_seconds": api_route.timeout_seconds,
                    }
                    if api_route
                    else None
                ),
                "input": build_node_input(task, node_def),
            }
            # upload_check is executed in-process by the worker, but still
            # needs the same atomic claim and stale-result protection.
            if not api_route and node_def.node_code != "upload_check":
                job["dispatch_status"] = "api_not_configured"
                jobs.append(job)
                continue
            if claim:
                with _connect() as conn:
                    token = claim_prefix + uuid.uuid4().hex
                    with conn.cursor() as cursor:
                        cursor.execute("SELECT task_status FROM pipeline_task WHERE id=%s FOR UPDATE", (task["id"],))
                        current_task = cursor.fetchone()
                        if not current_task or current_task["task_status"] in {TASK_CANCELLED, TASK_DONE, TASK_FAILED, TASK_NEED_REVIEW}:
                            conn.rollback()
                            continue
                        cursor.execute("UPDATE pipeline_task_node SET node_status=%s,claim_token=%s,"
                                       "attempt_count=attempt_count+1,started_at=%s,updated_at=%s "
                                       "WHERE task_id=%s AND node_code=%s AND node_status=%s "
                                       "AND (next_attempt_at IS NULL OR next_attempt_at<=UTC_TIMESTAMP())",
                                       (NODE_RUNNING, token, utc_now(), utc_now(), task["id"], node_def.node_code, NODE_READY))
                        if cursor.rowcount != 1:
                            conn.rollback()
                            continue
                    _set_task_status(conn, task["id"], TASK_PROCESSING)
                    conn.commit()
                job["claim_token"] = token
                job["input"]["orchestrator_claim_token"] = token
            job["dispatch_status"] = "claimed" if claim else "ready"
            jobs.append(job)

    return {"ok": True, "jobs": jobs}


def dispatch_scan(limit: int = 20, task_type: str | None = None) -> dict[str, Any]:
    init_db()
    limit = max(1, min(int(limit or 20), 200))
    with _connect() as conn:
        with conn.cursor() as cursor:
            if task_type:
                cursor.execute(
                    """
                    SELECT id FROM pipeline_task
                    WHERE task_status IN (%s, %s, %s) AND task_type = %s
                    ORDER BY updated_at ASC
                    LIMIT %s
                    """,
                    (TASK_CREATED, TASK_PROCESSING, TASK_WAITING_INPUT, task_type, limit),
                )
            else:
                cursor.execute(
                    """
                    SELECT id FROM pipeline_task
                    WHERE task_status IN (%s, %s, %s)
                    ORDER BY updated_at ASC
                    LIMIT %s
                    """,
                    (TASK_CREATED, TASK_PROCESSING, TASK_WAITING_INPUT, limit),
                )
            rows = cursor.fetchall()

    results = []
    for row in rows:
        results.append(run_task(row["id"]))
    return {"ok": True, "scanned": len(rows), "tasks": results}
