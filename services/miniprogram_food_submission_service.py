"""Private mini-program food submissions backed by the cat-food OCR pipeline."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pymysql
from PIL import Image, ImageOps
from werkzeug.datastructures import FileStorage

from app_config import get_feature_mysql_config, get_mysql_config
from services import cat_food_task_service as task_store
from services.orchestrator_service import (
    apply_node_result,
    cancel_task,
    create_task as create_orchestrator_task,
    get_task as get_orchestrator_task,
    wake_dispatcher,
)


TABLE_NAME = "miniprogram_food_submission"
IMAGE_TABLE = "miniprogram_food_submission_image"
MAX_IMAGE_SIZE = 10 * 1024 * 1024
MAX_TOTAL_SIZE = 30 * 1024 * 1024


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _connect(autocommit: bool = False):
    return pymysql.connect(
        **get_mysql_config(), cursorclass=pymysql.cursors.DictCursor, autocommit=autocommit
    )


def _catalog_key_exists(catalog_key: str) -> bool:
    if not catalog_key:
        return False
    with pymysql.connect(
        **get_feature_mysql_config(), cursorclass=pymysql.cursors.DictCursor, autocommit=True
    ) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM catfood_product_catalog WHERE catalog_key=%s AND status='active' LIMIT 1",
                (catalog_key,),
            )
            return cursor.fetchone() is not None


def _formula_portrait_exists(formula_id: Any) -> bool:
    if not formula_id:
        return False
    # Use the same freshness and version validation as the chat health flow.
    # A historical portrait row is not enough: its feature scores may have
    # changed since materialization, in which case chat deliberately rejects it.
    from services.guardian_product_portrait_service import load_product_portraits

    return int(formula_id) in load_product_portraits([int(formula_id)])


def _clean(value: Any, max_length: int | None = None) -> str:
    text = str(value or "").strip()
    return text[:max_length] if max_length else text


def _json_loads(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except json.JSONDecodeError:
        return default


import threading
_submission_schema_lock = threading.Lock()
_submission_schema_ready = False


def init_food_submission_tables() -> None:
    global _submission_schema_ready
    if _submission_schema_ready:
        return
    with _submission_schema_lock:
        if not _submission_schema_ready:
            _initialize_food_submission_tables()
            _submission_schema_ready = True


def _initialize_food_submission_tables() -> None:
    from services.temp_product_service import init_temp_product_tables
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {TABLE_NAME} (
                    id CHAR(32) NOT NULL,
                    user_id VARCHAR(128) NOT NULL,
                    claimed_brand VARCHAR(255) NOT NULL,
                    claimed_product_name VARCHAR(512) NOT NULL,
                    remark VARCHAR(1000) NULL,
                    cat_food_task_id VARCHAR(64) NULL,
                    orchestrator_task_id VARCHAR(64) NULL,
                    source_id BIGINT NULL,
                    parsed_row_id BIGINT NULL,
                    formula_id BIGINT NULL,
                    standard_product_id BIGINT NULL,
                    catalog_key VARCHAR(128) NULL,
                    recognition_status VARCHAR(32) NOT NULL DEFAULT 'pending',
                    review_status VARCHAR(32) NOT NULL DEFAULT 'pending',
                    publish_status VARCHAR(32) NOT NULL DEFAULT 'unpublished',
                    recognized_brand VARCHAR(255) NULL,
                    recognized_product_name VARCHAR(512) NULL,
                    ingredient_composition LONGTEXT NULL,
                    guarantee_json LONGTEXT NULL,
                    recognition_result_json LONGTEXT NULL,
                    reviewer VARCHAR(128) NULL,
                    review_note VARCHAR(1000) NULL,
                    reject_reason VARCHAR(1000) NULL,
                    reviewed_at DATETIME NULL,
                    status VARCHAR(16) NOT NULL DEFAULT 'active',
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    PRIMARY KEY (id),
                    KEY idx_food_submission_user (user_id,status,created_at),
                    KEY idx_food_submission_review (review_status,created_at),
                    KEY idx_food_submission_task (orchestrator_task_id),
                    KEY idx_food_submission_catalog (catalog_key)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cursor.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {IMAGE_TABLE} (
                    id CHAR(32) NOT NULL,
                    submission_id CHAR(32) NOT NULL,
                    user_id VARCHAR(128) NOT NULL,
                    uploaded_image_id VARCHAR(64) NOT NULL,
                    image_type VARCHAR(32) NULL,
                    sort_order INT NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL,
                    PRIMARY KEY (id),
                    KEY idx_food_submission_image (submission_id,sort_order),
                    KEY idx_food_submission_image_user (user_id,submission_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
        conn.commit()
    init_temp_product_tables()


def _safe_stem(value: Any) -> str:
    text = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "_", _clean(value, 80))
    return re.sub(r"\s+", "_", text).strip("._ ") or "food"


def _save_upload(image_file: FileStorage, *, product_name: str, index: int) -> Path:
    if not image_file or not image_file.filename:
        raise ValueError("请上传有效图片")
    image_file.stream.seek(0)
    raw = image_file.read(MAX_IMAGE_SIZE + 1)
    image_file.stream.seek(0)
    if not raw:
        raise ValueError("图片文件为空")
    if len(raw) > MAX_IMAGE_SIZE:
        raise ValueError(f"图片 {image_file.filename} 超过 10MB")
    date_dir = task_store.UPLOAD_DIR / datetime.now().strftime("%Y%m%d")
    date_dir.mkdir(parents=True, exist_ok=True)
    path = date_dir / f"{_safe_stem(product_name)}_{uuid.uuid4().hex[:10]}_{index}.jpg"
    try:
        with Image.open(image_file.stream) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            if image.width > 1800:
                image.thumbnail((1800, 10000), Image.Resampling.LANCZOS)
            image.save(path, "JPEG", quality=92)
    except Exception as exc:
        path.unlink(missing_ok=True)
        raise ValueError(f"无法读取图片 {image_file.filename}") from exc
    return path


def _build_evidence(paths: list[Path], *, product_name: str) -> Path:
    images = [Image.open(path).convert("RGB") for path in paths]
    try:
        width, gap = max(image.width for image in images), 24
        height = sum(image.height for image in images) + gap * (len(images) - 1)
        canvas = Image.new("RGB", (width, height), "white")
        top = 0
        for image in images:
            canvas.paste(image, ((width - image.width) // 2, top))
            top += image.height + gap
        output = paths[0].parent / f"{_safe_stem(product_name)}_OCR_{uuid.uuid4().hex[:10]}.jpg"
        canvas.save(output, "JPEG", quality=92)
        return output
    finally:
        for image in images:
            image.close()


def _status_label(row: dict[str, Any]) -> str:
    if row.get("status") == "cancelled":
        return "已撤销"
    if row.get("review_status") == "rejected":
        return "未通过"
    if row.get("publish_status") == "published":
        return "已收录"
    if row.get("is_temporary") and row.get("result_available"):
        return "已完成（临时商品）"
    if row.get("review_status") == "approved":
        return "审核通过，正在生成产品数据"
    if row.get("recognition_status") == "failed":
        return "识别服务暂时失败"
    if row.get("recognition_status") == "unrecognized":
        return "未识别到配料表"
    if row.get("recognition_status") == "needs_review":
        return "识别结果待核对"
    if row.get("recognition_status") in {"pending", "processing"}:
        return "识别中"
    return "等待审核"


def _recognition_feedback(row: dict[str, Any]) -> dict[str, Any]:
    status = row.get("recognition_status")
    active = row.get("status") != "cancelled"
    has_ingredients = bool(_clean(row.get("ingredient_composition")))
    messages = {
        "pending": "照片已收到，正在排队识别配料表，请稍后刷新。",
        "processing": "正在识别配料表，请稍后刷新查看结果。",
        "unrecognized": "这次没有读到完整配料表。请拍包装背面的配料表近照，让文字完整、清晰、不反光；可另拍一张营养成分保证值。",
        "needs_review": "识别内容尚需核对，暂时不能用于分析。请重新拍摄清晰完整的配料表和营养成分保证值。",
        "failed": "识别服务暂时未能完成处理。请稍后重新上传；若照片不清晰，可先补拍配料表近照。",
        "success": (
            "已完成配料表分析，可直接与正式商品库产品对比。"
            if row.get("result_available")
            else "配料表已识别，可交给管家分析；产品收录还需审核。"
        ),
    }
    # Guard old records that were marked successful solely from a source ID.
    if status == "success" and not has_ingredients:
        status = "unrecognized"
    return {
        "recognition_status": status,
        "recognition_message": "已撤销此次投稿。" if not active else messages.get(status, "请刷新查看识别状态。"),
        "can_analyze": active and status == "success" and has_ingredients,
        "can_reupload": active and status in {"unrecognized", "needs_review", "failed"},
    }


def _recognition_status(task: dict[str, Any], output: dict[str, Any]) -> str:
    node = next((n for n in task.get("nodes", []) if n.get("node_code") == "ocr_formula"), {})
    node_status = node.get("node_status")
    if node_status == "failed":
        return "failed"
    if node_status == "need_review":
        return "needs_review" if _clean(output.get("ingredient_composition")) else "unrecognized"
    if node_status in {"pending", "ready", "running", "waiting_result", "blocked"}:
        if task.get("task_status") in {"failed", "cancelled"}:
            return "failed"
        if task.get("task_status") == "need_review":
            return "needs_review"
        return "processing"
    if _clean(output.get("ingredient_composition")):
        return "success"
    if output or node_status in {"success", "skipped"} or task.get("task_status") in {"done", "need_review"}:
        return "unrecognized"
    if task.get("task_status") in {"failed", "cancelled"}:
        return "failed"
    return "processing"


def _customer_processing_stage(task_status, nodes):
    remaining = [n for n in nodes if n['node_status'] not in {'success', 'skipped'}]
    active = next((n for n in remaining if n['node_status'] == 'running'), None)
    active = active or next((n for n in remaining if n['node_status'] == 'ready'), None) or next(iter(remaining), {})
    code = active.get('node_code')
    stage = ('正在接收照片' if code == 'upload_check' else '读取包装文字' if code == 'ocr_formula'
             else '生成分析结果' if code in {'temp_product_process', 'ingredient_standardize', 'product_portrait_summary', 'formula_profile', 'market_profile_build'}
             else '整理配料与营养')
    stage = {'done': '分析完成', 'cancelled': '已撤销', 'failed': '分析暂未完成',
             'need_review': '等待资料核对', 'waiting_input': '等待补充资料'}.get(task_status, stage)
    return stage


def _failure_node(task, recognition_status):
    stopped = task.get('task_status') in {'failed', 'need_review', 'waiting_input'}
    if task.get('task_status') == 'cancelled':
        return None
    nodes = task.get('nodes') or []
    statuses = ('failed', 'need_review', 'blocked') if stopped else ('failed', 'need_review')
    for status in statuses:
        failed = next((n for n in nodes if n.get('node_status') == status), None)
        if failed:
            return failed['node_code']
    if recognition_status == 'unrecognized':
        return 'ocr_formula'
    if stopped:
        return next((n['node_code'] for n in nodes if n.get('node_status') not in {'success', 'skipped'}), 'unknown')
    return None


def _sync_recognition(row: dict[str, Any], *, persist: bool = True) -> dict[str, Any]:
    if row.get("status") == "cancelled":
        return {**row, "processing_status": "cancelled", "processing_stage": "已撤销",
                "processing_message": "已撤销此次投稿。", "result_available": False}
    task_id = row.get("orchestrator_task_id")
    if not task_id or row.get("status") != "active":
        if not task_id and row.get("status") == "active" and row.get("recognition_status") == "failed":
            return {**row, "processing_status": "failed", "processing_stage": "处理失败", "result_available": False}
        return row
    task = get_orchestrator_task(str(task_id))
    if not task:
        return {**row, "recognition_status": "failed"} if row.get("recognition_status") in {"pending", "processing"} else row
    outputs = task.get("outputs") or {}
    output = outputs.get("ocr_formula") or {}
    node_statuses = {n.get("node_code"): n.get("node_status") for n in task.get("nodes", [])}

    # Isolated Requirement 74 temporary product flow (catfood_temp_analysis)
    if task.get("task_type") == "catfood_temp_analysis":
        return _sync_temp_recognition(row, task, output, outputs, persist=persist)

    brand = outputs.get("brand_standardize") or {}
    product = outputs.get("product_standardize") or {}
    formula = outputs.get("formula_standardize") or {}
    formula_input = outputs.get("formula_input_build") or {}
    product_id = product.get("product_id") or formula.get("product_id")
    formula_id = formula.get("formula_id") or formula_input.get("formula_id") or product.get("formula_id")
    recognition_status = _recognition_status(task, output)
    from services.formula_calculation_service import enabled, published
    versioned = enabled()
    portrait_ready = not versioned and bool(formula_id) and (
        node_statuses.get("product_portrait_summary") == "success"
        or _formula_portrait_exists(formula_id)
    )
    result_bundle = published([formula_id]).get(int(formula_id), {}) if versioned and formula_id else {}
    if row.get('review_status') == 'rejected':
        result_bundle = {}
    result_ready = bool(result_bundle.get('portrait')) and not result_bundle.get('invalidated')
    auto_completed = (result_ready and result_bundle.get('result_stage') == 'official' if versioned else portrait_ready) and row.get("review_status") != "rejected"
    values = {
        "recognition_status": recognition_status,
        "source_id": output.get("source_id"),
        "parsed_row_id": output.get("parsed_row_id"),
        "recognized_brand": (brand.get("standard_brand_name") if node_statuses.get("brand_standardize") == "success" else None) or output.get("brand"),
        "recognized_product_name": output.get("product_name"),
        "ingredient_composition": output.get("ingredient_composition"),
        "guarantee_json": json.dumps(output.get("guarantee") or {}, ensure_ascii=False),
        "recognition_result_json": json.dumps(output, ensure_ascii=False, default=str),
        "standard_product_id": product_id,
        "formula_id": formula_id,
        "catalog_key": f"formula:{int(formula_id)}" if formula_id else None,
        "review_status": "approved" if auto_completed else row.get("review_status"),
        "publish_status": "published" if auto_completed else row.get("publish_status"),
    }
    with _connect() as conn:
        with conn.cursor() as cursor:
            # OCR parsing persists nutrient rows separately; its task output
            # does not necessarily contain a guarantee object. Read the rows
            # for this upload so existing submissions also display nutrients.
            source_id = output.get("source_id") or row.get("source_id")
            if not output.get("guarantee") and source_id:
                cursor.execute(
                    """SELECT metric_name,operator_symbol,metric_value,metric_unit,basis
                    FROM product_guarantee WHERE source_id=%s ORDER BY id""",
                    (source_id,),
                )
                guarantee = {}
                for nutrient in cursor.fetchall():
                    if not nutrient.get("metric_name") or nutrient.get("metric_value") is None:
                        continue
                    operator = {">=": "≥", "<=": "≤"}.get(
                        nutrient.get("operator_symbol"), nutrient.get("operator_symbol") or ""
                    )
                    basis = f"（{nutrient['basis']}）" if nutrient.get("basis") else ""
                    guarantee[nutrient["metric_name"]] = (
                        f"{operator}{nutrient['metric_value']}{nutrient.get('metric_unit') or ''}{basis}"
                    )
                values["guarantee_json"] = json.dumps(guarantee, ensure_ascii=False)
            # OCR fallback names can come from the upload filename. Prefer
            # the product identity that passed standardization or review.
            if node_statuses.get("product_standardize") == "success" and product.get("product_id"):
                cursor.execute("SELECT standard_product_name FROM catfood_standard_product WHERE product_id=%s AND active=1",
                               (product["product_id"],))
                canonical = cursor.fetchone() or {}
                values["recognized_product_name"] = canonical.get("standard_product_name") or values["recognized_product_name"]
            if persist:
                cursor.execute(
                    f"""UPDATE {TABLE_NAME} SET recognition_status=%s,source_id=COALESCE(%s,source_id),
                    parsed_row_id=COALESCE(%s,parsed_row_id),recognized_brand=COALESCE(%s,recognized_brand),
                    recognized_product_name=COALESCE(%s,recognized_product_name),
                    ingredient_composition=COALESCE(%s,ingredient_composition),guarantee_json=%s,
                    recognition_result_json=%s,standard_product_id=COALESCE(%s,standard_product_id),
                    formula_id=COALESCE(%s,formula_id),catalog_key=COALESCE(%s,catalog_key),
                    review_status=CASE WHEN %s THEN 'approved' ELSE review_status END,
                    publish_status=CASE WHEN %s THEN 'published' ELSE publish_status END,
                    reviewed_at=CASE WHEN %s AND reviewed_at IS NULL THEN %s ELSE reviewed_at END,
                    reviewer=CASE WHEN %s AND reviewer IS NULL THEN 'pipeline:auto' ELSE reviewer END,
                    updated_at=%s WHERE id=%s""",
                    (
                        values["recognition_status"], values["source_id"], values["parsed_row_id"],
                        values["recognized_brand"], values["recognized_product_name"],
                        values["ingredient_composition"], values["guarantee_json"],
                        values["recognition_result_json"], values["standard_product_id"],
                        values["formula_id"], values["catalog_key"], auto_completed,
                        auto_completed, auto_completed, _now(), auto_completed, _now(), row["id"],
                    ),
                )
        if persist:
            conn.commit()
    failure_node = _failure_node(task, recognition_status)
    # Detailed node errors remain in the admin task, not in the customer page.
    message = {
        "failed": "本次处理暂时未能完成，请稍后重试。已上传的照片和已完成的结果会保留。",
        "need_review": "部分资料需要核对，已完成的结果会保留，请稍后查看。",
        "cancelled": "已撤销此次投稿。",
    }.get(task.get("task_status"), "")
    return {**row, **values, "processing_status": task.get("task_status"),
            "processing_stage": _customer_processing_stage(task.get("task_status"), task.get("nodes", [])),
            "processing_message": message, "failure_node": failure_node,
            "result_available": result_ready if versioned else task.get("task_status") == "done" and recognition_status == "success",
            "result_id": result_bundle.get('result_id'), "result_stage": result_bundle.get('result_stage'),
            "result_updating": result_bundle.get('updating', False), "calculation_result": result_bundle,
            "review_status": values['review_status'] if not versioned or auto_completed else ('rejected' if row.get('review_status') == 'rejected' else 'pending')}


def _sync_temp_recognition(
    row: dict[str, Any],
    task: dict[str, Any],
    ocr_output: dict[str, Any],
    outputs: dict[str, Any],
    *,
    persist: bool = True,
) -> dict[str, Any]:
    """Sync a Requirement 74 isolated temp-product submission without touching formal tables."""
    from services.formula_calculation_service import enabled, published
    from services.guardian_food_analysis_service import load_nutrition, load_risks
    from services.guardian_product_portrait_service import load_product_portraits
    from services.temp_product_service import DEFAULT_TEMP_NAME, get_temp_record_by_submission

    recognition_status = _recognition_status(task, ocr_output)
    temp_out = outputs.get("temp_product_process") or {}
    temp_rec = get_temp_record_by_submission(row["id"]) if row.get("id") else None

    source_type = (temp_rec or {}).get("source_type") or temp_out.get("source_type") or "temporary"
    is_formal_hit = source_type == "formal_matched"
    is_temporary = not is_formal_hit and bool(temp_rec or temp_out.get("temp_formula_id"))

    formal_formula_id = (temp_rec or {}).get("formal_formula_id") or temp_out.get("formula_id")
    formal_product_id = (temp_rec or {}).get("formal_product_id") or temp_out.get("standard_product_id")
    temp_formula_id = (temp_rec or {}).get("temp_formula_id") or temp_out.get("temp_formula_id")
    temp_fp_id = (temp_rec or {}).get("temp_fingerprint_id") or temp_out.get("temp_fingerprint_id")

    display_brand = (
        (temp_rec or {}).get("display_brand_name")
        or temp_out.get("display_brand")
        or _clean(row.get("claimed_brand"))
        or _clean(ocr_output.get("brand"))
    )
    display_product = (
        (temp_rec or {}).get("display_product_name")
        or temp_out.get("display_product_name")
        or _clean(row.get("claimed_product_name"))
        or _clean(ocr_output.get("product_name"))
    )
    ocr_brand = (temp_rec or {}).get("ocr_brand_name") or ocr_output.get("brand") or row.get("recognized_brand")
    ocr_product = (temp_rec or {}).get("ocr_product_name") or ocr_output.get("product_name") or row.get("recognized_product_name")
    catalog_key = (
        (temp_rec or {}).get("catalog_key")
        or temp_out.get("catalog_key")
        or (f"formula:{int(formal_formula_id)}" if is_formal_hit and formal_formula_id else None)
        or (f"temp_formula:{temp_fp_id}" if temp_fp_id else row.get("catalog_key"))
    )

    result_bundle: dict[str, Any] = {}
    result_ready = False
    result_stage = None
    if is_formal_hit and formal_formula_id:
        fid = int(formal_formula_id)
        if enabled():
            result_bundle = published([fid]).get(fid) or {}
        if not result_bundle.get("portrait"):
            portrait = load_product_portraits([fid]).get(fid)
            if portrait:
                result_bundle = {
                    "result_id": portrait.get("result_id") or f"formal:{fid}",
                    "result_stage": "official",
                    "portrait": portrait,
                    "nutrition": load_nutrition([fid]).get(fid) or {},
                    "risks": load_risks([fid]).get(fid) or [],
                    "quality_flags": portrait.get("quality_flags") or [],
                    "updating": False,
                    "invalidated": False,
                }
        result_ready = bool(result_bundle.get("portrait")) and not result_bundle.get("invalidated")
        result_stage = result_bundle.get("result_stage") or ("official" if result_ready else None)
    elif temp_rec and isinstance(temp_rec.get("calculation_result"), dict):
        result_bundle = dict(temp_rec["calculation_result"])
        result_ready = bool(result_bundle.get("portrait")) and not result_bundle.get("invalidated")
        result_stage = result_bundle.get("result_stage") or ("temporary" if result_ready else None)

    guarantee_json = json.dumps(ocr_output.get("guarantee") or {}, ensure_ascii=False)
    source_id = ocr_output.get("source_id") or row.get("source_id")
    with _connect() as conn:
        with conn.cursor() as cursor:
            if not ocr_output.get("guarantee") and source_id:
                cursor.execute(
                    """SELECT metric_name,operator_symbol,metric_value,metric_unit,basis
                    FROM product_guarantee WHERE source_id=%s ORDER BY id""",
                    (source_id,),
                )
                guarantee = {}
                for nutrient in cursor.fetchall():
                    if not nutrient.get("metric_name") or nutrient.get("metric_value") is None:
                        continue
                    operator = {">=": "≥", "<=": "≤"}.get(
                        nutrient.get("operator_symbol"), nutrient.get("operator_symbol") or ""
                    )
                    basis = f"（{nutrient['basis']}）" if nutrient.get("basis") else ""
                    guarantee[nutrient["metric_name"]] = (
                        f"{operator}{nutrient['metric_value']}{nutrient.get('metric_unit') or ''}{basis}"
                    )
                guarantee_json = json.dumps(guarantee, ensure_ascii=False)

            values = {
                "recognition_status": recognition_status,
                "source_id": ocr_output.get("source_id") or row.get("source_id"),
                "parsed_row_id": ocr_output.get("parsed_row_id") or row.get("parsed_row_id"),
                "claimed_brand": display_brand or row.get("claimed_brand") or "",
                "claimed_product_name": display_product or row.get("claimed_product_name") or "",
                "recognized_brand": (display_brand if is_formal_hit else ocr_brand) or row.get("recognized_brand"),
                "recognized_product_name": (display_product if is_formal_hit else ocr_product) or row.get("recognized_product_name"),
                "ingredient_composition": ocr_output.get("ingredient_composition") or row.get("ingredient_composition"),
                "guarantee_json": guarantee_json,
                "recognition_result_json": json.dumps(ocr_output, ensure_ascii=False, default=str),
                "standard_product_id": formal_product_id if is_formal_hit else None,
                "formula_id": formal_formula_id if is_formal_hit else None,
                "catalog_key": catalog_key,
                "review_status": "approved" if (is_formal_hit and result_ready) else row.get("review_status"),
                "publish_status": "published" if (is_formal_hit and result_ready) else row.get("publish_status"),
            }
            if persist:
                cursor.execute(
                    f"""UPDATE {TABLE_NAME} SET recognition_status=%s,
                    source_id=COALESCE(%s,source_id),parsed_row_id=COALESCE(%s,parsed_row_id),
                    claimed_brand=CASE WHEN %s<>'' THEN %s ELSE claimed_brand END,
                    claimed_product_name=CASE WHEN %s<>'' THEN %s ELSE claimed_product_name END,
                    recognized_brand=COALESCE(%s,recognized_brand),
                    recognized_product_name=COALESCE(%s,recognized_product_name),
                    ingredient_composition=COALESCE(%s,ingredient_composition),
                    guarantee_json=%s,recognition_result_json=%s,
                    standard_product_id=COALESCE(%s,standard_product_id),
                    formula_id=COALESCE(%s,formula_id),
                    catalog_key=COALESCE(%s,catalog_key),
                    review_status=%s,publish_status=%s,updated_at=%s
                    WHERE id=%s""",
                    (
                        values["recognition_status"],
                        values["source_id"], values["parsed_row_id"],
                        values["claimed_brand"], values["claimed_brand"],
                        values["claimed_product_name"], values["claimed_product_name"],
                        values["recognized_brand"], values["recognized_product_name"],
                        values["ingredient_composition"], values["guarantee_json"],
                        values["recognition_result_json"], values["standard_product_id"],
                        values["formula_id"], values["catalog_key"],
                        values["review_status"], values["publish_status"], _now(), row["id"],
                    ),
                )
        if persist:
            conn.commit()

    failure_node = _failure_node(task, recognition_status)
    message = {
        "failed": "本次处理暂时未能完成，请稍后重试。已上传的照片会保留。",
        "need_review": "未能识别清晰完整的配料表，请重新拍摄包装背面的配料表近照。",
        "cancelled": "已撤销此次投稿。",
    }.get(task.get("task_status"), "")
    ing_summary = result_bundle.get("ingredient_summary") or {}
    return {
        **row,
        **values,
        "processing_status": task.get("task_status"),
        "processing_stage": _customer_processing_stage(task.get("task_status"), task.get("nodes", [])),
        "processing_message": message,
        "failure_node": failure_node,
        "result_available": result_ready,
        "result_id": result_bundle.get("result_id"),
        "result_stage": result_stage,
        "result_updating": False,
        "calculation_result": result_bundle,
        "product_source_type": "formal_matched" if is_formal_hit else ("temporary" if is_temporary else "pending"),
        "is_temporary": is_temporary,
        "temp_formula_id": temp_formula_id,
        "temp_fingerprint_id": temp_fp_id,
        "display_brand": display_brand or DEFAULT_TEMP_NAME,
        "display_product_name": display_product or DEFAULT_TEMP_NAME,
        "reused_calculation": bool((temp_rec or {}).get("reused_calculation") or temp_out.get("reused_calculation")),
        "matched_standard_count": int(ing_summary.get("matched_standard") or temp_out.get("matched_standard_count") or 0),
        "virtual_ingredient_count": int(ing_summary.get("virtual") or temp_out.get("virtual_ingredient_count") or 0),
        "virtual_ingredients": (temp_rec or {}).get("virtual_ingredients") or [],
    }


def _serialize(row: dict[str, Any], images: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    from services.submission_notifications import public_config
    feedback = _recognition_feedback(row)
    row = {**row, "recognition_status": feedback["recognition_status"]}
    failure_node = row.get("failure_node") or {
        "unrecognized": "ocr_formula", "failed": "unknown", "needs_review": "unknown",
    }.get(feedback["recognition_status"])
    if (row.get("status") == "cancelled" or row.get("processing_status") == "cancelled"
            or row.get("review_status") == "rejected" or row.get("result_available")):
        failure_node = None
    item = {
        "id": row.get("id"),
        "claimed_brand": row.get("claimed_brand") or "",
        "claimed_product_name": row.get("claimed_product_name") or "",
        "remark": row.get("remark") or "",
        "recognized_brand": row.get("recognized_brand") or "",
        "recognized_product_name": row.get("recognized_product_name") or "",
        "ingredient_composition": row.get("ingredient_composition") or "",
        "guarantee": _json_loads(row.get("guarantee_json"), {}),
        "recognition_status": row.get("recognition_status"),
        "review_status": row.get("review_status"),
        "publish_status": row.get("publish_status"),
        "catalog_key": row.get("catalog_key") or "",
        "standard_product_id": row.get("standard_product_id"),
        "formula_id": row.get("formula_id"),
        "review_note": row.get("review_note") or "",
        "reject_reason": row.get("reject_reason") or "",
        "status": row.get("status"),
        "status_label": _status_label(row),
        "processing_status": row.get("processing_status") or "created",
        "processing_stage": row.get("processing_stage") or "排队中",
        "processing_message": row.get("processing_message") or "",
        "result_available": bool(row.get("result_available")),
        "result_id": row.get('result_id'), "result_stage": row.get('result_stage'),
        "result_updating": bool(row.get('result_updating')), "calculation_result": row.get('calculation_result') or {},
        "product_source_type": row.get("product_source_type") or ("formal_matched" if row.get("publish_status") == "published" else "legacy"),
        "is_temporary": bool(row.get("is_temporary")),
        "temp_formula_id": row.get("temp_formula_id"),
        "temp_fingerprint_id": row.get("temp_fingerprint_id") or "",
        "display_brand": row.get("display_brand") or row.get("recognized_brand") or row.get("claimed_brand") or "",
        "display_product_name": row.get("display_product_name") or row.get("recognized_product_name") or row.get("claimed_product_name") or "",
        "reused_calculation": bool(row.get("reused_calculation")),
        "matched_standard_count": int(row.get("matched_standard_count") or 0),
        "virtual_ingredient_count": int(row.get("virtual_ingredient_count") or 0),
        "virtual_ingredients": row.get("virtual_ingredients") or [],
        "result_notification": public_config(),
        "created_at": str(row.get("created_at") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        **feedback,
        "failure_node": failure_node,
    }
    if images is not None:
        item["images"] = [
            {"id": image["uploaded_image_id"], "image_type": image.get("image_type") or "other",
             "url": f"/api/miniprogram/food-submissions/{row['id']}/images/{image['uploaded_image_id']}"}
            for image in images
        ]
    return item


def create_food_submission(*, user_id: Any, brand_name: Any = "", product_name: Any = "",
                           remark: Any = "", image_files: list[FileStorage]) -> dict[str, Any]:
    user_id = _clean(user_id, 128)
    brand_name, product_name = _clean(brand_name, 255), _clean(product_name, 512)
    if not user_id:
        raise ValueError("user_id 不能为空")
    image_files = [item for item in image_files if item and item.filename]
    if not 1 <= len(image_files) <= 3:
        raise ValueError("请上传 1～3 张产品图片")
    sizes = []
    for item in image_files:
        item.stream.seek(0, 2)
        sizes.append(item.stream.tell())
        item.stream.seek(0)
    if sum(sizes) > MAX_TOTAL_SIZE:
        raise ValueError("全部图片总大小不能超过 30MB")

    init_food_submission_tables()
    submission_id, now = uuid.uuid4().hex, _now()
    upload_stem = product_name or brand_name or "temp_food"
    saved_paths: list[Path] = []
    committed = False
    pipeline_task = None
    try:
        cat_task = task_store.create_task("image_parse", {
            "source": "miniprogram_food_submission", "submission_id": submission_id,
            "submitted_by_user_id": user_id,
        })
        uploaded = []
        for index, image_file in enumerate(image_files, 1):
            path = _save_upload(image_file, product_name=upload_stem, index=index)
            saved_paths.append(path)
            uploaded.append(task_store.add_uploaded_image(
                cat_task["id"], product_name=product_name or "临时商品",
                original_filename=image_file.filename, storage_path=path,
                content_type="image/jpeg", file_size=path.stat().st_size,
            ))
        evidence = _build_evidence(saved_paths, product_name=upload_stem)
        saved_paths.append(evidence)
        payload = {
            "awaiting_submission_commit": True,
            "temp_product_flow": True,
            "source": "miniprogram_food_submission", "submission_id": submission_id,
            "submitted_by_user_id": user_id, "cat_food_task_id": cat_task["id"],
            "image_id": uploaded[0]["id"], "image_ids": [item["id"] for item in uploaded],
            "image_count": len(uploaded), "brand_name": brand_name, "product_name": product_name,
            "image_path": str(evidence), "original_filename": "、".join(item.filename for item in image_files),
            "content_type": "image/jpeg", "file_size": evidence.stat().st_size,
            "sha256": task_store.file_sha256(evidence),
        }
        pipeline_task = create_orchestrator_task("catfood_temp_analysis", payload)
        apply_node_result(pipeline_task["id"], "upload_check", call_status="success", output=payload)
        with _connect() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    f"""INSERT INTO {TABLE_NAME}
                    (id,user_id,claimed_brand,claimed_product_name,remark,cat_food_task_id,
                     orchestrator_task_id,recognition_status,review_status,publish_status,status,created_at,updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,'processing','pending','unpublished','active',%s,%s)""",
                    (submission_id, user_id, brand_name, product_name, _clean(remark, 1000) or None,
                     cat_task["id"], pipeline_task["id"], now, now),
                )
                for index, image in enumerate(uploaded):
                    cursor.execute(
                        f"INSERT INTO {IMAGE_TABLE} (id,submission_id,user_id,uploaded_image_id,sort_order,created_at) VALUES (%s,%s,%s,%s,%s,%s)",
                        (uuid.uuid4().hex, submission_id, user_id, image["id"], index, now),
                    )
                cursor.execute("UPDATE pipeline_task SET payload_json=JSON_REMOVE(payload_json,'$.awaiting_submission_commit') WHERE id=%s",
                               (pipeline_task["id"],))
            conn.commit()
        committed = True
        wake_dispatcher()
        return get_food_submission(user_id, submission_id)
    except Exception:
        if not committed:
            if pipeline_task:
                cancel_task(pipeline_task["id"], "投稿未成功保存")
            for path in saved_paths:
                path.unlink(missing_ok=True)
        raise


def list_food_submissions(user_id: Any, *, limit: Any = 50) -> dict[str, Any]:
    init_food_submission_tables()
    limit = max(1, min(int(limit or 50), 100))
    with _connect(autocommit=True) as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"SELECT * FROM {TABLE_NAME} WHERE user_id=%s ORDER BY created_at DESC LIMIT %s", (_clean(user_id, 128), limit))
            rows = list(cursor.fetchall() or [])
    return {"ok": True, "count": len(rows), "items": [_serialize(_sync_recognition(row, persist=False)) for row in rows]}


def get_food_submission(user_id: Any, submission_id: Any) -> dict[str, Any]:
    init_food_submission_tables()
    with _connect(autocommit=True) as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"SELECT * FROM {TABLE_NAME} WHERE id=%s AND user_id=%s LIMIT 1", (_clean(submission_id, 32), _clean(user_id, 128)))
            row = cursor.fetchone()
            if not row:
                raise LookupError("食品添加记录不存在")
            cursor.execute(f"SELECT * FROM {IMAGE_TABLE} WHERE submission_id=%s AND user_id=%s ORDER BY sort_order", (row["id"], row["user_id"]))
            images = list(cursor.fetchall() or [])
    return {"ok": True, "item": _serialize(_sync_recognition(row, persist=False), images)}


def get_food_submission_status(user_id: Any, submission_id: Any) -> dict[str, Any]:
    """Two read-only queries; never load task outputs or published result JSON."""
    from services.formula_calculation_service import enabled, digest
    init_food_submission_tables()
    versioned = enabled()
    columns, joins = "", ""
    if versioned:
        columns = """, c.requested_run_id,c.published_run_id,c.invalidated,
            pub.result_stage,pub.updated_at AS result_updated_at,
            (pub.status='published' AND pub.result_json IS NOT NULL) AS has_result"""
        joins = """LEFT JOIN formula_calculation_task binding ON binding.task_id=BINARY s.orchestrator_task_id
            LEFT JOIN formula_calculation_run target ON target.id=binding.run_id
            LEFT JOIN formula_calculation_current c ON c.formula_id=COALESCE(target.formula_id,s.formula_id)
            LEFT JOIN formula_calculation_run pub ON pub.id=c.published_run_id"""
    with _connect(autocommit=True) as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"""SELECT s.id,s.status,s.review_status,s.publish_status,s.recognition_status,
                s.updated_at,s.orchestrator_task_id,t.task_type,t.task_status,t.updated_at AS task_updated_at,
                utp.source_type AS temp_source_type,utp.temp_fingerprint_id,utp.temp_formula_id,
                utp.formal_formula_id AS temp_formal_formula_id,
                utp.display_brand_name AS temp_display_brand,
                utp.display_product_name AS temp_display_product,
                tcr.id AS temp_calc_id,tcr.status AS temp_calc_status
                {columns} FROM {TABLE_NAME} s
                LEFT JOIN pipeline_task t ON t.id=BINARY s.orchestrator_task_id
                LEFT JOIN miniprogram_user_temp_product utp ON utp.submission_id=s.id AND utp.status='active'
                LEFT JOIN temp_formula_calculation_result tcr ON tcr.temp_formula_id=utp.temp_formula_id
                {joins} WHERE s.id=%s AND s.user_id=%s LIMIT 1""",
                (_clean(submission_id, 32), _clean(user_id, 128)))
            row = cursor.fetchone()
            if not row:
                raise LookupError("食品添加记录不存在")
            nodes = []
            if row.get('orchestrator_task_id'):
                cursor.execute("""SELECT node_code,node_status,updated_at FROM pipeline_task_node
                    WHERE task_id=%s ORDER BY priority,created_at,node_code""", (row['orchestrator_task_id'],))
                nodes = list(cursor.fetchall())
    cancelled = row['status'] == 'cancelled' or row.get('task_status') == 'cancelled'
    rejected = row['review_status'] == 'rejected'
    task_status = ('cancelled' if cancelled else row.get('task_status') or
                   ('failed' if row.get('orchestrator_task_id') or row['recognition_status'] == 'failed' else
                    'done' if row['recognition_status'] == 'success' else 'created'))
    if row.get('task_type') == 'catfood_temp_analysis':
        temp_source = row.get('temp_source_type')
        is_formal_hit = temp_source == 'formal_matched' and bool(row.get('temp_formal_formula_id'))
        is_temp_ready = temp_source == 'temporary' and row.get('temp_calc_status') == 'ready'
        result_ready = not cancelled and not rejected and task_status == 'done' and (is_formal_hit or is_temp_ready)
        is_processing = not cancelled and not rejected and task_status in {'created', 'processing'}
        needs_refresh = not cancelled and not rejected and (is_processing or task_status == 'need_review')
        stage = _customer_processing_stage(task_status, nodes)
        return {
            'ok': True,
            'item': {
                'id': row['id'],
                'revision': digest([row, nodes]),
                'processing_status': task_status,
                'processing_stage': stage,
                'result_available': result_ready,
                'result_id': (
                    f"temp:{row['temp_calc_id']}"
                    if result_ready and is_temp_ready and row.get('temp_calc_id')
                    else (f"formal:{row['temp_formal_formula_id']}" if result_ready and is_formal_hit else None)
                ),
                'result_stage': ('official' if is_formal_hit else 'temporary') if result_ready else None,
                'result_updating': False,
                'is_processing': is_processing,
                'needs_refresh': needs_refresh,
                'is_temporary': bool(temp_source == 'temporary'),
                'product_source_type': temp_source or 'pending',
                'temp_fingerprint_id': row.get('temp_fingerprint_id') or '',
                'display_brand': row.get('temp_display_brand') or '',
                'display_product_name': row.get('temp_display_product') or '',
            },
        }
    result_ready = (bool(row.get('has_result')) and not row.get('invalidated') if versioned else
                    task_status == 'done' and row['recognition_status'] == 'success')
    result_ready = result_ready and not cancelled and not rejected
    updating = bool(versioned and row.get('requested_run_id') and
                    (row.get('invalidated') or row['requested_run_id'] != row.get('published_run_id')))
    is_processing = not cancelled and not rejected and (task_status in {'created', 'processing'} or
                      updating and task_status not in {'failed', 'need_review', 'waiting_input'})
    provisional = result_ready and row.get('result_stage') == 'provisional'
    needs_refresh = not cancelled and not rejected and (is_processing or provisional or task_status == 'need_review')
    stage = _customer_processing_stage(task_status, nodes)
    return {'ok': True, 'item': {'id': row['id'], 'revision': digest([row, nodes]),
            'processing_status': task_status, 'processing_stage': stage,
            'result_available': result_ready, 'result_id': str(row['published_run_id']) if result_ready and versioned else None,
            'result_stage': row.get('result_stage') if result_ready else None,
            'result_updating': updating, 'is_processing': is_processing, 'needs_refresh': needs_refresh}}


def get_submission_image(user_id: Any, submission_id: Any, image_id: Any) -> dict[str, Any]:
    init_food_submission_tables()
    with _connect(autocommit=True) as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"SELECT uploaded_image_id FROM {IMAGE_TABLE} WHERE submission_id=%s AND user_id=%s AND uploaded_image_id=%s LIMIT 1", (_clean(submission_id, 32), _clean(user_id, 128), _clean(image_id, 64)))
            if not cursor.fetchone():
                raise LookupError("食品图片不存在")
    image = task_store.get_image(_clean(image_id, 64))
    if not image:
        raise LookupError("食品图片不存在")
    path = Path(str(image["storage_path"])).resolve()
    try:
        path.relative_to(task_store.UPLOAD_DIR.resolve())
    except ValueError as exc:
        raise LookupError("食品图片不存在") from exc
    if not path.is_file():
        raise LookupError("食品图片不存在")
    return {"storage_path": path, "content_type": image.get("content_type") or "image/jpeg", "sha256": image.get("sha256")}


def update_food_submission_names(user_id: Any, submission_id: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Allow the user to fill, modify, or skip brand/product names on a submission."""
    from services.temp_product_service import update_user_temp_product_names

    payload = payload if isinstance(payload, dict) else {}
    brand_supplied = "brand_name" in payload or "brand" in payload
    product_supplied = "product_name" in payload or "product" in payload
    brand_val = payload.get("brand_name") if "brand_name" in payload else payload.get("brand")
    product_val = payload.get("product_name") if "product_name" in payload else payload.get("product")
    skip = bool(payload.get("skip"))

    update_user_temp_product_names(
        user_id,
        submission_id,
        brand_name=brand_val,
        product_name=product_val,
        brand_supplied=brand_supplied,
        product_supplied=product_supplied,
        skip=skip,
    )
    return get_food_submission(user_id, submission_id)


def cancel_food_submission(user_id: Any, submission_id: Any) -> dict[str, Any]:
    init_food_submission_tables()
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"SELECT * FROM {TABLE_NAME} WHERE id=%s AND user_id=%s FOR UPDATE", (_clean(submission_id, 32), _clean(user_id, 128)))
            row = cursor.fetchone()
            if not row:
                raise LookupError("食品添加记录不存在")
            if row["review_status"] == "approved" or row["publish_status"] == "published":
                raise ValueError("已审核或已收录的食品不能撤销")
            cursor.execute(f"UPDATE {TABLE_NAME} SET status='cancelled',updated_at=%s WHERE id=%s", (_now(), row["id"]))
        conn.commit()
    if row.get("orchestrator_task_id"):
        cancel_task(row["orchestrator_task_id"], reason="用户撤销食品提交")
    return {"ok": True, "id": row["id"], "status": "cancelled"}


def review_food_submission(submission_id: Any, payload: dict[str, Any], *, action: str) -> dict[str, Any]:
    action = _clean(action).lower()
    if action not in {"approve", "reject"}:
        raise ValueError("action 仅支持 approve/reject")
    init_food_submission_tables()
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"SELECT * FROM {TABLE_NAME} WHERE id=%s AND status='active' FOR UPDATE", (_clean(submission_id, 32),))
            row = cursor.fetchone()
            if not row:
                raise LookupError("食品添加记录不存在")
            if action == "reject":
                reason = _clean(payload.get("reject_reason"), 1000)
                if not reason:
                    raise ValueError("驳回时必须填写原因")
                cursor.execute(f"UPDATE {TABLE_NAME} SET review_status='rejected',publish_status='unpublished',reviewer=%s,review_note=%s,reject_reason=%s,reviewed_at=%s,updated_at=%s WHERE id=%s", (_clean(payload.get("reviewer"),128) or None,_clean(payload.get("review_note"),1000) or None,reason,_now(),_now(),row["id"]))
            else:
                catalog_key = _clean(payload.get("catalog_key"), 128)
                if not _recognition_feedback(row)["can_analyze"]:
                    raise ValueError("配料表识别尚未成功，不能审核通过")
                if catalog_key and not _catalog_key_exists(catalog_key):
                    raise ValueError("catalog_key 不存在或尚未发布")
                cursor.execute(f"UPDATE {TABLE_NAME} SET review_status='approved',publish_status=%s,catalog_key=COALESCE(%s,catalog_key),reviewer=%s,review_note=%s,reject_reason=NULL,reviewed_at=%s,updated_at=%s WHERE id=%s", ("published" if catalog_key else "processing",catalog_key or None,_clean(payload.get("reviewer"),128) or None,_clean(payload.get("review_note"),1000) or None,_now(),_now(),row["id"]))
        conn.commit()
    return {"ok": True, "id": row["id"], "review_status": "approved" if action == "approve" else "rejected", "publish_status": "published" if action == "approve" and _clean(payload.get("catalog_key")) else ("processing" if action == "approve" else "unpublished")}


def list_food_submissions_admin(*, review_status: Any = "pending", limit: Any = 100) -> dict[str, Any]:
    init_food_submission_tables()
    status = _clean(review_status, 32)
    limit = max(1, min(int(limit or 100), 200))
    where, params = ["status='active'"], []
    if status:
        where.append("review_status=%s")
        params.append(status)
    params.append(limit)
    with _connect(autocommit=True) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT * FROM {TABLE_NAME} WHERE {' AND '.join(where)} ORDER BY created_at ASC LIMIT %s",
                params,
            )
            rows = list(cursor.fetchall() or [])
    items = []
    for row in rows:
        row = _sync_recognition(row)
        item = _serialize(row)
        item["user_id"] = row.get("user_id")
        item["orchestrator_task_id"] = row.get("orchestrator_task_id")
        item["source_id"] = row.get("source_id")
        item["parsed_row_id"] = row.get("parsed_row_id")
        items.append(item)
    return {"ok": True, "count": len(items), "items": items}
