"""Isolated Temporary Product Library workflow (Requirement 74).

Implements every step of the Requirement 74 flowchart:
1. Receive OCR ingredients & nutrition values.
2. Clean data & compute recipe/ingredient fingerprint (consistent with formal lib).
3. Match formal recipe fingerprint library (read-only):
   - Unique hit -> return standardized formal product & reuse formal result.
   - Miss (or ambiguous) -> enter isolated temporary recipe fingerprint library.
4. Match temporary recipe fingerprint library:
   - Hit -> reuse existing temp_fingerprint_id.
   - Miss -> create new temp_fingerprint_id and persist cleaned ingredients/nutrition.
5. Resolve brand & product names (both optional):
   - Prefer OCR-recognized names; user may fill, modify, or skip.
   - Independently fill each missing item with "临时商品" while preserving any
     existing name; if both are blank, fill both with "临时商品".
6. Persist into user product record (``miniprogram_user_temp_product``) linked
   to ``temp_fingerprint_id`` (or formal product if uniquely matched).
7. For existing temp fingerprint, check whether the saved temporary calculation
   result is still valid (matching input & dependency fingerprints):
   - Valid -> reuse cached temporary calculation result.
   - Missing/stale (or new fingerprint) -> run standard + virtual ingredient
     mapping (linked to real major categories) -> unified calculation engine
     (in memory, zero formal table writes) -> save temporary calculation result.
8. Expose unified comparison payloads for both Guardian Chat and
   ``POST /api/cat-food-compare/compare`` against formal products.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

import pymysql

from app_config import get_mysql_config
from services.formula_calculation_service import (
    algorithm_fingerprint,
    dependency_components,
    dependency_fingerprint,
    digest as calc_digest,
    published as published_formal_calculations,
    snapshot_nutrition,
)
from services.temp_calculation_engine_service import (
    ENGINE_VERSION,
    compute_temp_formula_bundle,
)
from services.virtual_ingredient_mapping_service import (
    VIRTUAL_MAPPING_VERSION,
    map_ingredients_for_temp_formula,
)


TEMP_FINGERPRINT_TABLE = "temp_formula_fingerprint"
TEMP_INGREDIENT_TABLE = "temp_formula_ingredient_mapping"
TEMP_CALC_RESULT_TABLE = "temp_formula_calculation_result"
USER_TEMP_PRODUCT_TABLE = "miniprogram_user_temp_product"

DEFAULT_TEMP_NAME = "临时商品"
TEMP_FORMULA_ID_START = 900000001
TEMP_CATALOG_PREFIX = "temp_formula:"

_schema_lock = threading.Lock()
_schema_ready = False


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _clean(value: Any, max_length: int | None = None) -> str:
    text = str(value or "").strip()
    return text[:max_length] if max_length else text


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _json_loads(value: Any, default: Any = None) -> Any:
    if value in (None, ""):
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError):
        return default


def _connect(autocommit: bool = False):
    return pymysql.connect(
        **get_mysql_config(),
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=autocommit,
    )


def init_temp_product_tables() -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS `{TEMP_FINGERPRINT_TABLE}` (
                        temp_formula_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                        temp_fingerprint_id VARCHAR(64) NOT NULL,
                        ingredient_fingerprint CHAR(64) NOT NULL,
                        nutrition_fingerprint CHAR(64) NOT NULL,
                        recipe_fingerprint CHAR(64) NOT NULL,
                        raw_ingredient_composition LONGTEXT NULL,
                        normalized_ingredient_composition LONGTEXT NOT NULL,
                        normalized_ingredients_json JSON NOT NULL,
                        nutrition_json JSON NULL,
                        nutrition_completeness DECIMAL(6,5) NOT NULL DEFAULT 0.00000,
                        source_ocr_id BIGINT NULL,
                        status VARCHAR(24) NOT NULL DEFAULT 'active',
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        PRIMARY KEY (temp_formula_id),
                        UNIQUE KEY uk_temp_fp_id (temp_fingerprint_id),
                        UNIQUE KEY uk_temp_recipe_fp (recipe_fingerprint),
                        KEY idx_temp_ingredient_fp (ingredient_fingerprint)
                    ) ENGINE=InnoDB AUTO_INCREMENT={TEMP_FORMULA_ID_START}
                      DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                    """
                )
                cur.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS `{TEMP_INGREDIENT_TABLE}` (
                        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                        temp_formula_id BIGINT UNSIGNED NOT NULL,
                        position INT NOT NULL,
                        raw_name VARCHAR(255) NOT NULL,
                        normalized_name VARCHAR(255) NOT NULL,
                        standard_ingredient_id VARCHAR(64) NULL,
                        is_virtual TINYINT NOT NULL DEFAULT 0,
                        is_ignored TINYINT NOT NULL DEFAULT 0,
                        standard_name VARCHAR(255) NULL,
                        ingredient_family VARCHAR(128) NULL,
                        source_type VARCHAR(32) NULL,
                        animal_source VARCHAR(64) NULL,
                        primary_nutrition_role VARCHAR(64) NULL,
                        protein_form VARCHAR(64) NULL,
                        match_method VARCHAR(64) NOT NULL,
                        confidence DECIMAL(6,5) NOT NULL DEFAULT 0.50000,
                        is_protein TINYINT NOT NULL DEFAULT 0,
                        is_plant_protein TINYINT NOT NULL DEFAULT 0,
                        science_profile_json JSON NULL,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        PRIMARY KEY (id),
                        UNIQUE KEY uk_temp_ing_pos (temp_formula_id, position),
                        KEY idx_temp_ing_std (standard_ingredient_id),
                        KEY idx_temp_ing_virtual (temp_formula_id, is_virtual)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                    """
                )
                cur.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS `{TEMP_CALC_RESULT_TABLE}` (
                        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                        temp_formula_id BIGINT UNSIGNED NOT NULL,
                        temp_fingerprint_id VARCHAR(64) NOT NULL,
                        input_fingerprint CHAR(64) NOT NULL,
                        dependency_fingerprint CHAR(64) NOT NULL,
                        engine_version VARCHAR(64) NOT NULL,
                        status VARCHAR(24) NOT NULL DEFAULT 'ready',
                        result_stage VARCHAR(24) NOT NULL DEFAULT 'temporary',
                        total_ingredient_count INT NOT NULL DEFAULT 0,
                        matched_standard_count INT NOT NULL DEFAULT 0,
                        virtual_ingredient_count INT NOT NULL DEFAULT 0,
                        ignored_ingredient_count INT NOT NULL DEFAULT 0,
                        features_json JSON NOT NULL,
                        portrait_json JSON NOT NULL,
                        risks_json JSON NOT NULL,
                        nutrition_json JSON NOT NULL,
                        quality_flags_json JSON NOT NULL,
                        error_message TEXT NULL,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        PRIMARY KEY (id),
                        UNIQUE KEY uk_temp_calc_formula (temp_formula_id),
                        KEY idx_temp_calc_fp (temp_fingerprint_id)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                    """
                )
                cur.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS `{USER_TEMP_PRODUCT_TABLE}` (
                        id CHAR(32) NOT NULL,
                        user_id VARCHAR(128) NOT NULL,
                        submission_id CHAR(32) NULL,
                        source_type VARCHAR(24) NOT NULL,
                        temp_formula_id BIGINT UNSIGNED NULL,
                        temp_fingerprint_id VARCHAR(64) NULL,
                        formal_formula_id BIGINT UNSIGNED NULL,
                        formal_product_id BIGINT UNSIGNED NULL,
                        formal_brand_id BIGINT NULL,
                        ocr_brand_name VARCHAR(255) NULL,
                        ocr_product_name VARCHAR(512) NULL,
                        user_brand_name VARCHAR(255) NULL,
                        user_product_name VARCHAR(512) NULL,
                        display_brand_name VARCHAR(255) NOT NULL,
                        display_product_name VARCHAR(512) NOT NULL,
                        catalog_key VARCHAR(128) NOT NULL,
                        reused_calculation TINYINT NOT NULL DEFAULT 0,
                        status VARCHAR(16) NOT NULL DEFAULT 'active',
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        PRIMARY KEY (id),
                        UNIQUE KEY uk_user_temp_submission (submission_id),
                        KEY idx_user_temp_user (user_id, status, created_at),
                        KEY idx_user_temp_formula (temp_formula_id),
                        KEY idx_user_temp_fp (temp_fingerprint_id)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                    """
                )
            conn.commit()
        _schema_ready = True


def resolve_display_names(
    *,
    user_brand: Any = None,
    user_product: Any = None,
    ocr_brand: Any = None,
    ocr_product: Any = None,
    fallback: str = DEFAULT_TEMP_NAME,
) -> tuple[str, str]:
    """Flowchart Boxes 5 & 6:
    - Both brand and product name are optional.
    - Prefer OCR-recognized names when user leaves them blank; user-supplied
      values override OCR values.
    - Independently fill each missing item with ``临时商品`` while preserving
      any non-empty name; when both are blank, fill both with ``临时商品``.
    """
    brand = _clean(user_brand, 255) or _clean(ocr_brand, 255) or fallback
    product = _clean(user_product, 512) or _clean(ocr_product, 512) or fallback
    return brand, product


def _canonical_nutrition_dict(nutrition: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Build a deterministic canonical nutrition mapping for fingerprinting."""
    if not isinstance(nutrition, dict):
        return {}
    canonical: dict[str, dict[str, Any]] = {}
    for key, val in nutrition.items():
        if isinstance(val, dict) and val.get("metric_name"):
            metric = _clean(val.get("metric_name"))
            if not metric:
                continue
            canonical[metric] = {
                "metric_name": metric,
                "operator": {"≥": ">=", "≤": "<="}.get(_clean(val.get("operator") or val.get("operator_symbol")), _clean(val.get("operator") or val.get("operator_symbol"))),
                "value": val.get("value") if val.get("value") is not None else val.get("metric_value"),
                "unit": _clean(val.get("unit") or val.get("metric_unit")).replace("％", "%"),
                "basis": _clean(val.get("basis")),
            }
        elif isinstance(val, str) and key:
            canonical[_clean(key)] = {"metric_name": _clean(key), "raw": _clean(val)}
    return canonical


def clean_and_fingerprint(
    raw_ingredient_composition: Any,
    nutrition: dict[str, Any] | None = None,
    *,
    cursor=None,
) -> dict[str, Any]:
    """Flowchart Box 3: Clean ingredients & compute fingerprints using formal normalization."""
    from services import catfood_standardization_service as standard

    raw_text = _clean(raw_ingredient_composition)
    if cursor is not None:
        normalized, ingredients, ingredient_fp = standard._normalize_ingredients_with_noise(cursor, raw_text)
    else:
        normalized, ingredients, ingredient_fp = standard.normalize_ingredients(raw_text)

    canonical_nutrition = _canonical_nutrition_dict(nutrition)
    nutrition_fp = hashlib.sha256(_json_dumps(canonical_nutrition).encode("utf-8")).hexdigest()
    recipe_fp = hashlib.sha256(_json_dumps([ingredient_fp, nutrition_fp]).encode("utf-8")).hexdigest()
    completeness = standard._nutrition_completeness(canonical_nutrition)
    return {
        "raw_ingredient_composition": raw_text,
        "normalized_ingredient_composition": normalized,
        "normalized_ingredients": ingredients,
        "ingredient_fingerprint": ingredient_fp,
        "nutrition": canonical_nutrition,
        "nutrition_fingerprint": nutrition_fp,
        "recipe_fingerprint": recipe_fp,
        "nutrition_completeness": completeness,
    }


def _temp_input_fingerprint(cleaned: dict[str, Any]) -> str:
    return calc_digest(
        {
            "ingredient_fingerprint": cleaned["ingredient_fingerprint"],
            "normalized_ingredients": cleaned["normalized_ingredients"],
            "nutrition": cleaned["nutrition"],
            "engine_version": ENGINE_VERSION,
            "virtual_mapping_version": VIRTUAL_MAPPING_VERSION,
        }
    )


def _current_dependency_fingerprint() -> str:
    try:
        return dependency_fingerprint()
    except Exception:
        return ENGINE_VERSION


def _compatible_dependency_fingerprints(current_dep: str) -> set[str]:
    valid = {current_dep}
    try:
        prev_algo = algorithm_fingerprint(compatible=True)
        if prev_algo:
            valid.add(calc_digest(dependency_components(algorithm_override=prev_algo)))
    except Exception:
        pass
    return valid


def match_formal_formula_fingerprint(
    ingredient_fingerprint: str,
    nutrition: dict[str, Any] | None = None,
    *,
    brand_hint: str | None = None,
    cursor=None,
) -> dict[str, Any]:
    """Flowchart Box 4: Match formal recipe fingerprint library (read-only).

    Only a **unique hit** returns ``{"matched": True, ...}``. Zero hits or
    ambiguous multi-product hits return ``{"matched": False, ...}`` so the flow
    proceeds smoothly into the isolated temporary recipe fingerprint library
    without blocking on manual conflict resolution.
    """
    if not ingredient_fingerprint:
        return {"matched": False, "reason": "empty_fingerprint", "candidate_count": 0}

    from services import catfood_standardization_service as standard

    owns_conn = cursor is None
    conn = None if cursor is not None else _connect(autocommit=True)
    try:
        cur = cursor if cursor is not None else conn.cursor()
        cur.execute(
            """
            SELECT f.formula_id, f.product_id, f.formula_version, f.nutrition_json,
                   f.raw_ingredient_example, f.normalized_ingredient_composition,
                   p.brand_id, p.standard_product_name, p.display_name,
                   b.standard_brand_name
            FROM catfood_standard_formula f
            JOIN catfood_standard_product p ON p.product_id = f.product_id AND p.active = 1
            JOIN catfood_standard_brand b ON b.brand_id = p.brand_id AND b.active = 1
            WHERE f.ingredient_fingerprint = %s
              AND f.status = 'active'
              AND f.is_current = 1
              AND f.confirmation_status = 'confirmed'
            ORDER BY f.formula_id ASC
            """,
            (ingredient_fingerprint,),
        )
        rows = list(cur.fetchall() or [])
        if not rows:
            return {"matched": False, "reason": "no_formal_fingerprint_hit", "candidate_count": 0}

        compatible: list[dict[str, Any]] = []
        for row in rows:
            if nutrition:
                formula_nut = standard._formula_nutrition_signature(cur, row)
                evidence = standard.nutrition_similarity(nutrition, formula_nut)
                if int(evidence.get("comparable_count") or 0) >= 4 and float(evidence.get("score") or 0.0) < 0.95:
                    continue
            compatible.append(row)

        if len(compatible) > 1 and _clean(brand_hint):
            norm_hint = standard.normalize_name(brand_hint)
            narrowed = [
                row
                for row in compatible
                if norm_hint
                and (
                    norm_hint in standard.normalize_name(row.get("standard_brand_name"))
                    or standard.normalize_name(row.get("standard_brand_name")) in norm_hint
                )
            ]
            if len(narrowed) == 1:
                compatible = narrowed

        unique_products = {int(row["product_id"]) for row in compatible}
        if len(unique_products) == 1:
            chosen = max(compatible, key=lambda item: int(item.get("formula_version") or 0))
            formula_id = int(chosen["formula_id"])
            return {
                "matched": True,
                "formula_id": formula_id,
                "product_id": int(chosen["product_id"]),
                "brand_id": int(chosen["brand_id"]),
                "brand": chosen.get("standard_brand_name") or "",
                "product_name": chosen.get("display_name") or chosen.get("standard_product_name") or "",
                "catalog_key": f"formula:{formula_id}",
                "candidate_count": len(compatible),
            }

        return {
            "matched": False,
            "reason": "ambiguous_formal_fingerprint" if len(unique_products) > 1 else "nutrition_mismatch",
            "candidate_count": len(compatible),
        }
    finally:
        if owns_conn and conn is not None:
            conn.close()


def _match_or_create_temp_fingerprint(
    cursor,
    cleaned: dict[str, Any],
    *,
    source_ocr_id: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """Flowchart Box 4b: Match temporary recipe fingerprint library or create a new one."""
    recipe_fp = cleaned["recipe_fingerprint"]
    cursor.execute(
        f"SELECT * FROM `{TEMP_FINGERPRINT_TABLE}` WHERE recipe_fingerprint=%s AND status='active' LIMIT 1",
        (recipe_fp,),
    )
    existing = cursor.fetchone()
    if existing:
        return dict(existing), False

    # Also check ingredient_fingerprint when nutrition is empty on either side or compatible
    cursor.execute(
        f"SELECT * FROM `{TEMP_FINGERPRINT_TABLE}` WHERE ingredient_fingerprint=%s AND status='active' ORDER BY temp_formula_id ASC",
        (cleaned["ingredient_fingerprint"],),
    )
    candidates = list(cursor.fetchall() or [])
    if candidates:
        from services import catfood_standardization_service as standard

        for cand in candidates:
            cand_nut = _json_loads(cand.get("nutrition_json"), {}) or {}
            if not cleaned["nutrition"] or not cand_nut:
                # If new upload has richer nutrition, update the temp record so validity check triggers recompute
                if cleaned["nutrition"] and not cand_nut:
                    cursor.execute(
                        f"""
                        UPDATE `{TEMP_FINGERPRINT_TABLE}`
                        SET nutrition_json=%s, nutrition_fingerprint=%s,
                            nutrition_completeness=%s, updated_at=%s
                        WHERE temp_formula_id=%s
                        """,
                        (
                            _json_dumps(cleaned["nutrition"]),
                            cleaned["nutrition_fingerprint"],
                            cleaned["nutrition_completeness"],
                            _now(),
                            cand["temp_formula_id"],
                        ),
                    )
                    cand["nutrition_json"] = cleaned["nutrition"]
                    cand["nutrition_fingerprint"] = cleaned["nutrition_fingerprint"]
                    cand["nutrition_completeness"] = cleaned["nutrition_completeness"]
                return dict(cand), False
            ev = standard.nutrition_similarity(cleaned["nutrition"], cand_nut)
            if int(ev.get("comparable_count") or 0) < 4 or float(ev.get("score") or 0.0) >= 0.95:
                return dict(cand), False

    temp_fp_id = f"TF_{recipe_fp[:16].upper()}"
    now = _now()
    cursor.execute(
        f"""
        INSERT INTO `{TEMP_FINGERPRINT_TABLE}` (
            temp_fingerprint_id, ingredient_fingerprint, nutrition_fingerprint,
            recipe_fingerprint, raw_ingredient_composition,
            normalized_ingredient_composition, normalized_ingredients_json,
            nutrition_json, nutrition_completeness, source_ocr_id,
            status, created_at, updated_at
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'active',%s,%s)
        ON DUPLICATE KEY UPDATE
            updated_at=VALUES(updated_at),
            temp_formula_id=LAST_INSERT_ID(temp_formula_id)
        """,
        (
            temp_fp_id,
            cleaned["ingredient_fingerprint"],
            cleaned["nutrition_fingerprint"],
            recipe_fp,
            cleaned["raw_ingredient_composition"],
            cleaned["normalized_ingredient_composition"],
            _json_dumps(cleaned["normalized_ingredients"]),
            _json_dumps(cleaned["nutrition"]),
            cleaned["nutrition_completeness"],
            source_ocr_id,
            now,
            now,
        ),
    )
    temp_formula_id = int(cursor.lastrowid)
    cursor.execute(
        f"SELECT * FROM `{TEMP_FINGERPRINT_TABLE}` WHERE temp_formula_id=%s",
        (temp_formula_id,),
    )
    created_row = dict(cursor.fetchone())
    return created_row, True


def _serialize_calc_row(row: dict[str, Any]) -> dict[str, Any]:
    features = _json_loads(row.get("features_json"), {}) or {}
    portrait = _json_loads(row.get("portrait_json"), {}) or {}
    risks = _json_loads(row.get("risks_json"), []) or []
    nutrition = _json_loads(row.get("nutrition_json"), {}) or {}
    quality_flags = _json_loads(row.get("quality_flags_json"), []) or []
    return {
        "result_id": f"temp:{row['id']}",
        "result_stage": row.get("result_stage") or "temporary",
        "is_temporary": True,
        "temp_formula_id": int(row["temp_formula_id"]),
        "temp_fingerprint_id": row["temp_fingerprint_id"],
        "engine_version": row.get("engine_version") or ENGINE_VERSION,
        "input_fingerprint": row.get("input_fingerprint"),
        "calculation_version": row.get("dependency_fingerprint"),
        "features": features,
        "wide_score_row": features.get("wide_score_row") or features,
        "material_role_evidence": features.get("material_role_evidence") or {},
        "portrait": portrait,
        "risks": risks,
        "nutrition": nutrition,
        "quality_flags": quality_flags,
        "updating": False,
        "invalidated": row.get("status") != "ready",
        "generated_at": str(row.get("updated_at") or ""),
        "ingredient_summary": {
            "total": int(row.get("total_ingredient_count") or 0),
            "matched_standard": int(row.get("matched_standard_count") or 0),
            "virtual": int(row.get("virtual_ingredient_count") or 0),
            "ignored": int(row.get("ignored_ingredient_count") or 0),
        },
    }


def _get_valid_temp_calculation(
    cursor,
    temp_formula_id: int,
    *,
    current_input_fp: str,
    current_dep_fp: str,
) -> dict[str, Any] | None:
    """Flowchart Box: 计算结果是否有效 -> 是: 复用临时计算结果."""
    cursor.execute(
        f"SELECT * FROM `{TEMP_CALC_RESULT_TABLE}` WHERE temp_formula_id=%s LIMIT 1",
        (int(temp_formula_id),),
    )
    row = cursor.fetchone()
    if not row:
        return None
    if row.get("status") != "ready":
        return None
    if row.get("input_fingerprint") != current_input_fp:
        return None
    if row.get("dependency_fingerprint") not in _compatible_dependency_fingerprints(current_dep_fp):
        return None
    portrait = _json_loads(row.get("portrait_json"), {})
    if not isinstance(portrait, dict) or not portrait.get("dimensions"):
        return None
    return _serialize_calc_row(row)


def _save_temp_mapping_and_calc(
    cursor,
    *,
    temp_formula_id: int,
    temp_fingerprint_id: str,
    mapping_result: dict[str, Any],
    bundle: dict[str, Any],
) -> dict[str, Any]:
    """Persist mapped ingredients & calculation result into isolated temp tables."""
    now = _now()
    cursor.execute(
        f"DELETE FROM `{TEMP_INGREDIENT_TABLE}` WHERE temp_formula_id=%s",
        (int(temp_formula_id),),
    )
    for item in mapping_result.get("items") or []:
        cursor.execute(
            f"""
            INSERT INTO `{TEMP_INGREDIENT_TABLE}` (
                temp_formula_id, position, raw_name, normalized_name,
                standard_ingredient_id, is_virtual, is_ignored, standard_name,
                ingredient_family, source_type, animal_source,
                primary_nutrition_role, protein_form, match_method, confidence,
                is_protein, is_plant_protein, science_profile_json,
                created_at, updated_at
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                int(temp_formula_id),
                int(item["position"]),
                _clean(item.get("raw_name"), 255),
                _clean(item.get("normalized_name") or item.get("raw_name"), 255),
                item.get("standard_ingredient_id"),
                1 if item.get("is_virtual") else 0,
                1 if item.get("is_ignored") else 0,
                _clean(item.get("standard_name"), 255) or None,
                _clean(item.get("ingredient_family"), 128) or None,
                _clean(item.get("source_type"), 32) or None,
                _clean(item.get("animal_source"), 64) or None,
                _clean(item.get("primary_nutrition_role"), 64) or None,
                _clean(item.get("protein_form"), 64) or None,
                _clean(item.get("match_method"), 64) or "virtual_coarse_match",
                float(item.get("confidence") or 0.5),
                1 if item.get("is_protein") else 0,
                1 if item.get("is_plant_protein") else 0,
                _json_dumps(item.get("science_profile")) if item.get("science_profile") else None,
                now,
                now,
            ),
        )

    summary = bundle.get("ingredient_summary") or {}
    features_payload = dict(bundle.get("features") or {})
    if bundle.get("risk_rows"):
        features_payload["risk_rows"] = bundle["risk_rows"]
    if bundle.get("virtual_ingredients") is not None:
        features_payload["virtual_ingredients"] = bundle["virtual_ingredients"]

    cursor.execute(
        f"""
        INSERT INTO `{TEMP_CALC_RESULT_TABLE}` (
            temp_formula_id, temp_fingerprint_id, input_fingerprint,
            dependency_fingerprint, engine_version, status, result_stage,
            total_ingredient_count, matched_standard_count,
            virtual_ingredient_count, ignored_ingredient_count,
            features_json, portrait_json, risks_json, nutrition_json,
            quality_flags_json, error_message, created_at, updated_at
        ) VALUES (%s,%s,%s,%s,%s,'ready','temporary',%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,%s,%s)
        ON DUPLICATE KEY UPDATE
            input_fingerprint=VALUES(input_fingerprint),
            dependency_fingerprint=VALUES(dependency_fingerprint),
            engine_version=VALUES(engine_version),
            status='ready',
            result_stage='temporary',
            total_ingredient_count=VALUES(total_ingredient_count),
            matched_standard_count=VALUES(matched_standard_count),
            virtual_ingredient_count=VALUES(virtual_ingredient_count),
            ignored_ingredient_count=VALUES(ignored_ingredient_count),
            features_json=VALUES(features_json),
            portrait_json=VALUES(portrait_json),
            risks_json=VALUES(risks_json),
            nutrition_json=VALUES(nutrition_json),
            quality_flags_json=VALUES(quality_flags_json),
            error_message=NULL,
            updated_at=VALUES(updated_at)
        """,
        (
            int(temp_formula_id),
            temp_fingerprint_id,
            bundle["input_fingerprint"],
            bundle["dependency_fingerprint"],
            bundle.get("engine_version") or ENGINE_VERSION,
            int(summary.get("total") or 0),
            int(summary.get("matched_standard") or 0),
            int(summary.get("virtual") or 0),
            int(summary.get("ignored") or 0),
            _json_dumps(features_payload),
            _json_dumps(bundle["portrait"]),
            _json_dumps(bundle.get("risks") or []),
            _json_dumps(bundle.get("nutrition") or {}),
            _json_dumps(bundle.get("quality_flags") or []),
            now,
            now,
        ),
    )
    cursor.execute(
        f"SELECT * FROM `{TEMP_CALC_RESULT_TABLE}` WHERE temp_formula_id=%s",
        (int(temp_formula_id),),
    )
    return _serialize_calc_row(cursor.fetchone())


def _upsert_user_temp_product(
    cursor,
    *,
    user_id: str,
    submission_id: str | None,
    source_type: str,
    temp_formula_id: int | None,
    temp_fingerprint_id: str | None,
    formal_formula_id: int | None,
    formal_product_id: int | None,
    formal_brand_id: int | None,
    ocr_brand_name: str,
    ocr_product_name: str,
    user_brand_name: str,
    user_product_name: str,
    display_brand_name: str,
    display_product_name: str,
    catalog_key: str,
    reused_calculation: bool,
) -> dict[str, Any]:
    now = _now()
    record_id = uuid.uuid4().hex
    if submission_id:
        cursor.execute(
            f"SELECT id FROM `{USER_TEMP_PRODUCT_TABLE}` WHERE submission_id=%s LIMIT 1",
            (submission_id,),
        )
        existing = cursor.fetchone()
        if existing:
            record_id = existing["id"]
            cursor.execute(
                f"""
                UPDATE `{USER_TEMP_PRODUCT_TABLE}`
                SET source_type=%s, temp_formula_id=%s, temp_fingerprint_id=%s,
                    formal_formula_id=%s, formal_product_id=%s, formal_brand_id=%s,
                    ocr_brand_name=%s, ocr_product_name=%s,
                    user_brand_name=%s, user_product_name=%s,
                    display_brand_name=%s, display_product_name=%s,
                    catalog_key=%s, reused_calculation=%s, updated_at=%s
                WHERE id=%s
                """,
                (
                    source_type, temp_formula_id, temp_fingerprint_id,
                    formal_formula_id, formal_product_id, formal_brand_id,
                    ocr_brand_name or None, ocr_product_name or None,
                    user_brand_name or None, user_product_name or None,
                    display_brand_name, display_product_name,
                    catalog_key, 1 if reused_calculation else 0, now, record_id,
                ),
            )
            cursor.execute(f"SELECT * FROM `{USER_TEMP_PRODUCT_TABLE}` WHERE id=%s", (record_id,))
            return dict(cursor.fetchone())

    cursor.execute(
        f"""
        INSERT INTO `{USER_TEMP_PRODUCT_TABLE}` (
            id, user_id, submission_id, source_type,
            temp_formula_id, temp_fingerprint_id,
            formal_formula_id, formal_product_id, formal_brand_id,
            ocr_brand_name, ocr_product_name,
            user_brand_name, user_product_name,
            display_brand_name, display_product_name,
            catalog_key, reused_calculation, status, created_at, updated_at
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'active',%s,%s)
        """,
        (
            record_id, user_id, submission_id, source_type,
            temp_formula_id, temp_fingerprint_id,
            formal_formula_id, formal_product_id, formal_brand_id,
            ocr_brand_name or None, ocr_product_name or None,
            user_brand_name or None, user_product_name or None,
            display_brand_name, display_product_name,
            catalog_key, 1 if reused_calculation else 0, now, now,
        ),
    )
    cursor.execute(f"SELECT * FROM `{USER_TEMP_PRODUCT_TABLE}` WHERE id=%s", (record_id,))
    return dict(cursor.fetchone())


def _load_ocr_nutrition_for_source(cursor, source_id: int | None, ocr_output: dict[str, Any]) -> dict[str, Any]:
    from services import catfood_standardization_service as standard

    if source_id:
        loaded = standard._load_nutrition_signature(cursor, int(source_id))
        if loaded:
            return loaded
    return _canonical_nutrition_dict(ocr_output.get("guarantee") or ocr_output.get("nutrition_values") or {})


def process_temp_product_from_ocr(
    *,
    user_id: str,
    ocr_output: dict[str, Any],
    submission_id: str | None = None,
    user_brand: Any = None,
    user_product: Any = None,
    use_feature_db: bool = True,
) -> dict[str, Any]:
    """Run the full Requirement 74 flowchart from OCR output to comparison-ready result."""
    init_temp_product_tables()
    user_id = _clean(user_id, 128) or "anonymous"
    source_id = ocr_output.get("source_id")
    raw_ingredients = _clean(ocr_output.get("ingredient_composition"))
    ocr_brand = _clean(ocr_output.get("brand"), 255)
    ocr_product = _clean(ocr_output.get("product_name"), 512)

    with _connect() as conn:
        with conn.cursor() as cur:
            if not raw_ingredients and source_id:
                cur.execute(
                    "SELECT brand, product_name, ingredient_composition FROM catfood_ingredient_ocr_parsed WHERE source_id=%s ORDER BY id DESC LIMIT 1",
                    (int(source_id),),
                )
                parsed = cur.fetchone() or {}
                raw_ingredients = _clean(parsed.get("ingredient_composition"))
                ocr_brand = ocr_brand or _clean(parsed.get("brand"), 255)
                ocr_product = ocr_product or _clean(parsed.get("product_name"), 512)

            if not raw_ingredients:
                raise ValueError("未识别到可清洗的配料表内容")

            nutrition = _load_ocr_nutrition_for_source(cur, int(source_id) if source_id else None, ocr_output)
            cleaned = clean_and_fingerprint(raw_ingredients, nutrition, cursor=cur)
            if not cleaned["normalized_ingredients"]:
                raise ValueError("清洗后配料表为空，无法生成配方指纹")

            # Step 4: Match formal recipe fingerprint library first (read-only)
            formal_match = match_formal_formula_fingerprint(
                cleaned["ingredient_fingerprint"],
                cleaned["nutrition"],
                brand_hint=_clean(user_brand) or ocr_brand,
                cursor=cur,
            )

            if formal_match.get("matched"):
                formula_id = int(formal_match["formula_id"])
                product_id = int(formal_match["product_id"])
                brand_id = int(formal_match["brand_id"])
                display_brand = formal_match["brand"] or _clean(user_brand) or ocr_brand or DEFAULT_TEMP_NAME
                display_product = formal_match["product_name"] or _clean(user_product) or ocr_product or DEFAULT_TEMP_NAME
                catalog_key = formal_match["catalog_key"]

                user_record = _upsert_user_temp_product(
                    cur,
                    user_id=user_id,
                    submission_id=submission_id,
                    source_type="formal_matched",
                    temp_formula_id=None,
                    temp_fingerprint_id=None,
                    formal_formula_id=formula_id,
                    formal_product_id=product_id,
                    formal_brand_id=brand_id,
                    ocr_brand_name=ocr_brand,
                    ocr_product_name=ocr_product,
                    user_brand_name=_clean(user_brand, 255),
                    user_product_name=_clean(user_product, 512),
                    display_brand_name=display_brand,
                    display_product_name=display_product,
                    catalog_key=catalog_key,
                    reused_calculation=True,
                )
                conn.commit()
                return {
                    "ok": True,
                    "source_type": "formal_matched",
                    "is_temporary": False,
                    "matched_formal": True,
                    "reused_calculation": True,
                    "user_product_id": user_record["id"],
                    "formula_id": formula_id,
                    "standard_product_id": product_id,
                    "brand_id": brand_id,
                    "catalog_key": catalog_key,
                    "display_brand": display_brand,
                    "display_product_name": display_product,
                    "recognized_brand": display_brand,
                    "recognized_product_name": display_product,
                    "ingredient_fingerprint": cleaned["ingredient_fingerprint"],
                    "recipe_fingerprint": cleaned["recipe_fingerprint"],
                    "result_stage": "official",
                }

            # Step 4b: Miss in formal library -> match or create temporary fingerprint
            temp_row, is_new_fp = _match_or_create_temp_fingerprint(
                cur,
                cleaned,
                source_ocr_id=int(source_id) if source_id else None,
            )
            temp_formula_id = int(temp_row["temp_formula_id"])
            temp_fp_id = str(temp_row["temp_fingerprint_id"])
            catalog_key = f"{TEMP_CATALOG_PREFIX}{temp_fp_id}"

            # Step 5 & 6: Brand & product name completion with independent '临时商品' fallback
            display_brand, display_product = resolve_display_names(
                user_brand=user_brand,
                user_product=user_product,
                ocr_brand=ocr_brand,
                ocr_product=ocr_product,
            )

            # Step 8: Check whether existing temporary calculation result is valid
            input_fp = _temp_input_fingerprint(cleaned)
            dep_fp = _current_dependency_fingerprint()
            cached_calc = None if is_new_fp else _get_valid_temp_calculation(
                cur,
                temp_formula_id,
                current_input_fp=input_fp,
                current_dep_fp=dep_fp,
            )
            reused_calc = cached_calc is not None

            if cached_calc is not None:
                calc_bundle = cached_calc
            else:
                # Standard + Virtual Ingredient Mapping -> Unified Calculation Engine -> Save
                mapping_result = map_ingredients_for_temp_formula(
                    cleaned["raw_ingredient_composition"],
                    conn=conn,
                )
                computed = compute_temp_formula_bundle(
                    temp_formula_id=temp_formula_id,
                    temp_fingerprint_id=temp_fp_id,
                    brand_name=display_brand,
                    product_name=display_product,
                    raw_ingredient_composition=cleaned["raw_ingredient_composition"],
                    mapping_result=mapping_result,
                    nutrition=cleaned["nutrition"],
                    input_fingerprint=input_fp,
                    dep_fingerprint=dep_fp,
                    use_feature_db=use_feature_db,
                )
                calc_bundle = _save_temp_mapping_and_calc(
                    cur,
                    temp_formula_id=temp_formula_id,
                    temp_fingerprint_id=temp_fp_id,
                    mapping_result=mapping_result,
                    bundle=computed,
                )

            # Step 7: Save user product record linked to temp_fingerprint_id
            user_record = _upsert_user_temp_product(
                cur,
                user_id=user_id,
                submission_id=submission_id,
                source_type="temporary",
                temp_formula_id=temp_formula_id,
                temp_fingerprint_id=temp_fp_id,
                formal_formula_id=None,
                formal_product_id=None,
                formal_brand_id=None,
                ocr_brand_name=ocr_brand,
                ocr_product_name=ocr_product,
                user_brand_name=_clean(user_brand, 255),
                user_product_name=_clean(user_product, 512),
                display_brand_name=display_brand,
                display_product_name=display_product,
                catalog_key=catalog_key,
                reused_calculation=reused_calc,
            )
        conn.commit()

    ing_summary = calc_bundle.get("ingredient_summary") or {}
    return {
        "ok": True,
        "source_type": "temporary",
        "is_temporary": True,
        "matched_formal": False,
        "is_new_temp_fingerprint": is_new_fp,
        "reused_calculation": reused_calc,
        "user_product_id": user_record["id"],
        "temp_formula_id": temp_formula_id,
        "temp_fingerprint_id": temp_fp_id,
        "catalog_key": catalog_key,
        "display_brand": display_brand,
        "display_product_name": display_product,
        "ocr_brand_name": ocr_brand,
        "ocr_product_name": ocr_product,
        "ingredient_fingerprint": cleaned["ingredient_fingerprint"],
        "recipe_fingerprint": cleaned["recipe_fingerprint"],
        "result_id": calc_bundle.get("result_id"),
        "result_stage": "temporary",
        "matched_standard_count": int(ing_summary.get("matched_standard") or 0),
        "virtual_ingredient_count": int(ing_summary.get("virtual") or 0),
        "total_ingredient_count": int(ing_summary.get("total") or 0),
        "quality_flags": calc_bundle.get("quality_flags") or [],
    }


def run_temp_product_node(payload: dict[str, Any]) -> dict[str, Any]:
    """Orchestrator node entrypoint for ``catfood_temp_analysis / temp_product_process``."""
    return process_temp_product_from_ocr(
        user_id=str(payload.get("submitted_by_user_id") or payload.get("user_id") or "anonymous"),
        ocr_output=dict(payload.get("ocr_output") or payload),
        submission_id=_clean(payload.get("submission_id"), 32) or None,
        user_brand=payload.get("brand_name"),
        user_product=payload.get("product_name"),
    )


def get_temp_record_by_submission(submission_id: str) -> dict[str, Any] | None:
    """Return user temp product record + latest temporary calculation bundle (if temporary)."""
    if not submission_id:
        return None
    init_temp_product_tables()
    with _connect(autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT * FROM `{USER_TEMP_PRODUCT_TABLE}` WHERE submission_id=%s AND status='active' LIMIT 1",
                (_clean(submission_id, 32),),
            )
            record = cur.fetchone()
            if not record:
                return None
            record = dict(record)
            calc_bundle = None
            virtual_items: list[dict[str, Any]] = []
            if record.get("source_type") == "temporary" and record.get("temp_formula_id"):
                cur.execute(
                    f"SELECT * FROM `{TEMP_CALC_RESULT_TABLE}` WHERE temp_formula_id=%s LIMIT 1",
                    (int(record["temp_formula_id"]),),
                )
                calc_row = cur.fetchone()
                if calc_row:
                    calc_bundle = _serialize_calc_row(calc_row)
                    # Reflect user's latest display name on the portrait view
                    if isinstance(calc_bundle.get("portrait"), dict):
                        calc_bundle["portrait"] = {
                            **calc_bundle["portrait"],
                            "brand": record["display_brand_name"],
                            "product_name": record["display_product_name"],
                        }
                cur.execute(
                    f"""
                    SELECT position, raw_name, standard_ingredient_id, standard_name,
                           ingredient_family, source_type, animal_source,
                           primary_nutrition_role, match_method, confidence
                    FROM `{TEMP_INGREDIENT_TABLE}`
                    WHERE temp_formula_id=%s AND is_virtual=1
                    ORDER BY position ASC
                    """,
                    (int(record["temp_formula_id"]),),
                )
                virtual_items = list(cur.fetchall() or [])
            record["calculation_result"] = calc_bundle
            record["virtual_ingredients"] = virtual_items
            return record


def update_user_temp_product_names(
    user_id: Any,
    submission_id: Any,
    *,
    brand_name: Any = None,
    product_name: Any = None,
    brand_supplied: bool = False,
    product_supplied: bool = False,
    skip: bool = False,
) -> dict[str, Any]:
    """Flowchart Boxes 5 & 6: Allow user to fill, modify, or skip brand & product name.

    - Preserves existing non-empty names when a field is omitted or skipped.
    - When a field is explicitly cleared or still empty, fills only that
      missing field with ``临时商品``.
    """
    init_temp_product_tables()
    uid = _clean(user_id, 128)
    sid = _clean(submission_id, 32)
    if not uid or not sid:
        raise ValueError("user_id 与 submission_id 不能为空")

    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM miniprogram_food_submission WHERE id=%s AND user_id=%s AND status='active' FOR UPDATE",
                (sid, uid),
            )
            sub = cur.fetchone()
            if not sub:
                raise LookupError("食品添加记录不存在")

            cur.execute(
                f"SELECT * FROM `{USER_TEMP_PRODUCT_TABLE}` WHERE submission_id=%s AND user_id=%s AND status='active' FOR UPDATE",
                (sid, uid),
            )
            rec = cur.fetchone()

            ocr_brand = _clean((rec or {}).get("ocr_brand_name") or sub.get("recognized_brand"), 255)
            ocr_product = _clean((rec or {}).get("ocr_product_name") or sub.get("recognized_product_name"), 512)
            prev_user_brand = _clean((rec or {}).get("user_brand_name") or sub.get("claimed_brand"), 255)
            prev_user_product = _clean((rec or {}).get("user_product_name") or sub.get("claimed_product_name"), 512)

            if prev_user_brand == DEFAULT_TEMP_NAME:
                prev_user_brand = ""
            if prev_user_product == DEFAULT_TEMP_NAME:
                prev_user_product = ""

            if skip:
                next_user_brand = prev_user_brand
                next_user_product = prev_user_product
                display_brand, display_product = resolve_display_names(
                    user_brand=next_user_brand,
                    user_product=next_user_product,
                    ocr_brand=ocr_brand,
                    ocr_product=ocr_product,
                )
            else:
                next_user_brand = _clean(brand_name, 255) if brand_supplied else prev_user_brand
                next_user_product = _clean(product_name, 512) if product_supplied else prev_user_product
                # If the user explicitly cleared a field to empty string, do not force OCR back
                # unless it was never supplied; fill empty with 临时商品!
                eff_ocr_brand = "" if (brand_supplied and not next_user_brand) else ocr_brand
                eff_ocr_product = "" if (product_supplied and not next_user_product) else ocr_product
                display_brand, display_product = resolve_display_names(
                    user_brand=next_user_brand,
                    user_product=next_user_product,
                    ocr_brand=eff_ocr_brand,
                    ocr_product=eff_ocr_product,
                )

            now = _now()
            cur.execute(
                """
                UPDATE miniprogram_food_submission
                SET claimed_brand=%s, claimed_product_name=%s, updated_at=%s
                WHERE id=%s AND user_id=%s
                """,
                (display_brand, display_product, now, sid, uid),
            )
            if rec:
                cur.execute(
                    f"""
                    UPDATE `{USER_TEMP_PRODUCT_TABLE}`
                    SET user_brand_name=%s, user_product_name=%s,
                        display_brand_name=%s, display_product_name=%s,
                        updated_at=%s
                    WHERE id=%s
                    """,
                    (
                        next_user_brand or None,
                        next_user_product or None,
                        display_brand,
                        display_product,
                        now,
                        rec["id"],
                    ),
                )
        conn.commit()
    return {
        "ok": True,
        "submission_id": sid,
        "display_brand": display_brand,
        "display_product_name": display_product,
        "user_brand_name": next_user_brand,
        "user_product_name": next_user_product,
        "ocr_brand_name": ocr_brand,
        "ocr_product_name": ocr_product,
    }


def list_user_temp_products(user_id: Any, *, limit: Any = 50) -> dict[str, Any]:
    """List current user's temporary & matched product records for unified comparison selection."""
    init_temp_product_tables()
    uid = _clean(user_id, 128)
    if not uid:
        raise ValueError("user_id 不能为空")
    limit = max(1, min(int(limit or 50), 100))
    with _connect(autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT r.*, c.status AS calc_status, c.result_stage,
                       c.total_ingredient_count, c.matched_standard_count,
                       c.virtual_ingredient_count, c.quality_flags_json,
                       c.portrait_json, f.raw_ingredient_composition
                FROM `{USER_TEMP_PRODUCT_TABLE}` r
                LEFT JOIN `{TEMP_CALC_RESULT_TABLE}` c ON c.temp_formula_id = r.temp_formula_id
                LEFT JOIN `{TEMP_FINGERPRINT_TABLE}` f ON f.temp_formula_id = r.temp_formula_id
                WHERE r.user_id=%s AND r.status='active'
                ORDER BY r.updated_at DESC, r.created_at DESC
                LIMIT %s
                """,
                (uid, limit),
            )
            rows = list(cur.fetchall() or [])

    items = []
    for row in rows:
        is_temp = row.get("source_type") == "temporary"
        portrait = _json_loads(row.get("portrait_json"), None) if is_temp else None
        items.append(
            {
                "id": row["id"],
                "submission_id": row.get("submission_id"),
                "source_type": row.get("source_type"),
                "is_temporary": is_temp,
                "temp_formula_id": row.get("temp_formula_id"),
                "temp_fingerprint_id": row.get("temp_fingerprint_id"),
                "formal_formula_id": row.get("formal_formula_id"),
                "formal_product_id": row.get("formal_product_id"),
                "catalog_key": row.get("catalog_key"),
                "brand": row.get("display_brand_name") or DEFAULT_TEMP_NAME,
                "product_name": row.get("display_product_name") or DEFAULT_TEMP_NAME,
                "label": f"{row.get('display_brand_name') or DEFAULT_TEMP_NAME} {row.get('display_product_name') or DEFAULT_TEMP_NAME}".strip(),
                "ocr_brand_name": row.get("ocr_brand_name") or "",
                "ocr_product_name": row.get("ocr_product_name") or "",
                "user_brand_name": row.get("user_brand_name") or "",
                "user_product_name": row.get("user_product_name") or "",
                "ingredient_composition": row.get("raw_ingredient_composition") or "",
                "reused_calculation": bool(row.get("reused_calculation")),
                "compare_available": (row.get("calc_status") == "ready") if is_temp else bool(row.get("formal_formula_id")),
                "result_stage": row.get("result_stage") if is_temp else "official",
                "matched_standard_count": int(row.get("matched_standard_count") or 0),
                "virtual_ingredient_count": int(row.get("virtual_ingredient_count") or 0),
                "quality_flags": _json_loads(row.get("quality_flags_json"), []) or [],
                "portrait_headline": (portrait or {}).get("headline") or "",
                "created_at": str(row.get("created_at") or ""),
                "updated_at": str(row.get("updated_at") or ""),
            }
        )
    return {"ok": True, "count": len(items), "items": items}


def load_temp_product_for_compare(
    *,
    temp_fingerprint_id: Any = None,
    temp_formula_id: Any = None,
    submission_id: Any = None,
    catalog_key: Any = None,
    user_id: Any = None,
) -> dict[str, Any] | None:
    """Resolve a temporary product record + calculation bundle for unified comparison."""
    init_temp_product_tables()
    fp_id = _clean(temp_fingerprint_id)
    ck = _clean(catalog_key)
    if not fp_id and ck.startswith(TEMP_CATALOG_PREFIX):
        fp_id = ck[len(TEMP_CATALOG_PREFIX):].strip()
    sid = _clean(submission_id, 32)
    tfid = int(temp_formula_id) if str(temp_formula_id or "").isdigit() else None

    if not any((fp_id, tfid, sid)):
        return None

    with _connect(autocommit=True) as conn:
        with conn.cursor() as cur:
            user_rec = None
            if sid:
                if _clean(user_id):
                    cur.execute(
                        f"SELECT * FROM `{USER_TEMP_PRODUCT_TABLE}` WHERE submission_id=%s AND user_id=%s AND status='active' LIMIT 1",
                        (sid, _clean(user_id, 128)),
                    )
                else:
                    cur.execute(
                        f"SELECT * FROM `{USER_TEMP_PRODUCT_TABLE}` WHERE submission_id=%s AND status='active' LIMIT 1",
                        (sid,),
                    )
                user_rec = cur.fetchone()
                if user_rec:
                    if user_rec.get("source_type") == "formal_matched" and user_rec.get("formal_formula_id"):
                        return {
                            "source_type": "formal_matched",
                            "formal_formula_id": int(user_rec["formal_formula_id"]),
                            "display_brand_name": user_rec.get("display_brand_name"),
                            "display_product_name": user_rec.get("display_product_name"),
                        }
                    tfid = tfid or user_rec.get("temp_formula_id")
                    fp_id = fp_id or _clean(user_rec.get("temp_fingerprint_id"))

            if tfid:
                cur.execute(
                    f"SELECT * FROM `{TEMP_FINGERPRINT_TABLE}` WHERE temp_formula_id=%s LIMIT 1",
                    (int(tfid),),
                )
            elif fp_id:
                cur.execute(
                    f"SELECT * FROM `{TEMP_FINGERPRINT_TABLE}` WHERE temp_fingerprint_id=%s LIMIT 1",
                    (fp_id,),
                )
            else:
                return None
            fp_row = cur.fetchone()
            if not fp_row:
                return None

            cur.execute(
                f"SELECT * FROM `{TEMP_CALC_RESULT_TABLE}` WHERE temp_formula_id=%s AND status='ready' LIMIT 1",
                (int(fp_row["temp_formula_id"]),),
            )
            calc_row = cur.fetchone()
            if not calc_row:
                return None

            if not user_rec and _clean(user_id):
                cur.execute(
                    f"""
                    SELECT * FROM `{USER_TEMP_PRODUCT_TABLE}`
                    WHERE temp_formula_id=%s AND user_id=%s AND status='active'
                    ORDER BY updated_at DESC LIMIT 1
                    """,
                    (int(fp_row["temp_formula_id"]), _clean(user_id, 128)),
                )
                user_rec = cur.fetchone()

    bundle = _serialize_calc_row(calc_row)
    brand_name = (user_rec or {}).get("display_brand_name") or DEFAULT_TEMP_NAME
    product_name = (user_rec or {}).get("display_product_name") or DEFAULT_TEMP_NAME
    return {
        "source_type": "temporary",
        "temp_formula_id": int(fp_row["temp_formula_id"]),
        "temp_fingerprint_id": str(fp_row["temp_fingerprint_id"]),
        "catalog_key": f"{TEMP_CATALOG_PREFIX}{fp_row['temp_fingerprint_id']}",
        "display_brand_name": brand_name,
        "display_product_name": product_name,
        "ingredient_composition": fp_row.get("raw_ingredient_composition") or "",
        "nutrition": _json_loads(fp_row.get("nutrition_json"), {}) or {},
        "bundle": bundle,
    }


def build_compare_product_context_for_temp(temp_loaded: dict[str, Any], compare_app, *, query_name: str = "") -> dict[str, Any]:
    """Build a ``product_compare_qwen.build_product_context``-compatible dict
    for a temporary product so it compares 1:1 with any formal catalog product.
    """
    import pandas as pd

    bundle = temp_loaded["bundle"]
    features = bundle.get("features") or {}
    wide_row = dict(bundle.get("wide_score_row") or features.get("wide_score_row") or features)
    risk_rows = bundle.get("risk_rows") or features.get("risk_rows") or {}
    black_chin_raw = risk_rows.get("black_chin")
    soft_stool_raw = risk_rows.get("soft_stool")

    brand_name = temp_loaded.get("display_brand_name") or DEFAULT_TEMP_NAME
    product_name = temp_loaded.get("display_product_name") or DEFAULT_TEMP_NAME
    wide_row["brand"] = brand_name
    wide_row["brand_name"] = brand_name
    wide_row["product_name"] = product_name

    score_series = pd.Series(wide_row)
    black_chin_row = pd.Series(black_chin_raw) if isinstance(black_chin_raw, dict) else None
    soft_stool_row = pd.Series(soft_stool_raw) if isinstance(soft_stool_raw, dict) else None

    # Fetch formal pool baseline summary (read-only) so baseline radar stays consistent
    pool_summary: dict[str, Any] = {}
    try:
        engine = compare_app.get_engine()
        pool_summary = compare_app.get_pool_score_summary(engine)
    except Exception:
        pool_summary = {}

    score_df = compare_app.build_score_profile(score_series)
    profile_df = compare_app.build_compare_profile(score_df)
    baseline_df = compare_app.build_baseline_profile(pool_summary)

    tag_cols = compare_app.TABLE_CONFIG["tag_cols"]
    black_tags = compare_app.merge_tag_cols(black_chin_row, tag_cols) if black_chin_row is not None else []
    stool_tags = compare_app.merge_tag_cols(soft_stool_row, tag_cols) if soft_stool_row is not None else []

    nutrition_values = [
        {
            "metric_name": item.get("metric_name") or name,
            "operator_symbol": item.get("operator") or "",
            "metric_value": item.get("value"),
            "metric_unit": item.get("unit") or "",
            "basis": item.get("basis") or "",
        }
        for name, item in (temp_loaded.get("nutrition") or {}).items()
        if isinstance(item, dict)
    ]

    return {
        "query_name": query_name or temp_loaded["catalog_key"],
        "name": product_name,
        "brand_name": brand_name,
        "ingredient_composition": str(temp_loaded.get("ingredient_composition") or ""),
        "formula_id": temp_loaded["temp_formula_id"],
        "temp_formula_id": temp_loaded["temp_formula_id"],
        "temp_fingerprint_id": temp_loaded["temp_fingerprint_id"],
        "catalog_key": temp_loaded["catalog_key"],
        "is_temporary": True,
        "source_id": None,
        "product_key": f"temp://{temp_loaded['temp_fingerprint_id']}",
        "guarantee_values": nutrition_values,
        "material_role_evidence": bundle.get("material_role_evidence") or {},
        "data": {
            "score": score_series,
            "black_chin": black_chin_row,
            "soft_stool": soft_stool_row,
            "pool_summary": pool_summary,
            "is_temporary": True,
            "temp_fingerprint_id": temp_loaded["temp_fingerprint_id"],
        },
        "score_df": score_df,
        "profile_df": profile_df,
        "baseline_df": baseline_df,
        "black_chin_row": black_chin_row,
        "soft_stool_row": soft_stool_row,
        "black_chin_tags": black_tags,
        "soft_stool_tags": stool_tags,
        "black_chin_risk": {
            "risk_level": compare_app.safe_get(black_chin_row, compare_app.TABLE_CONFIG["risk_level_col"], "暂无") if black_chin_row is not None else "暂无",
            "rank": compare_app.safe_get(black_chin_row, compare_app.TABLE_CONFIG["rank_col"], "暂无") if black_chin_row is not None else "暂无",
            "percentile": compare_app.safe_get(black_chin_row, compare_app.TABLE_CONFIG["percentile_col"], "暂无") if black_chin_row is not None else "暂无",
            "relative_position": compare_app.build_risk_relative_position(black_chin_row) if black_chin_row is not None else "相对位置：暂无",
            "tags": black_tags,
        },
        "soft_stool_risk": {
            "risk_level": compare_app.safe_get(soft_stool_row, compare_app.TABLE_CONFIG["risk_level_col"], "暂无") if soft_stool_row is not None else "暂无",
            "rank": compare_app.safe_get(soft_stool_row, compare_app.TABLE_CONFIG["rank_col"], "暂无") if soft_stool_row is not None else "暂无",
            "percentile": compare_app.safe_get(soft_stool_row, compare_app.TABLE_CONFIG["percentile_col"], "暂无") if soft_stool_row is not None else "暂无",
            "relative_position": compare_app.build_risk_relative_position(soft_stool_row) if soft_stool_row is not None else "相对位置：暂无",
            "tags": stool_tags,
        },
    }


def build_temp_submission_reply(submission: dict[str, Any], current_formula_id: int | None = None) -> dict[str, Any]:
    """Build Guardian Chat result card for a temporary product submission,
    including 1:1 portrait comparison against a formal catalog current food.
    """
    from services.guardian_product_portrait_service import (
        compare_portraits,
        load_product_portraits,
        portrait_comparison_text,
    )

    bundle = submission.get("calculation_result") or {}
    target = dict(bundle.get("portrait") or {})
    brand = submission.get("display_brand") or submission.get("recognized_brand") or submission.get("claimed_brand") or DEFAULT_TEMP_NAME
    product = submission.get("display_product_name") or submission.get("recognized_product_name") or submission.get("claimed_product_name") or DEFAULT_TEMP_NAME
    name = f"{brand} {product}".strip() if brand != product else brand

    lines = [
        f"{name}：临时商品分析结果",
        target.get("summary") or "已完成配料表分析，可用于与正式商品库产品对比。",
    ]
    flags = list(bundle.get("quality_flags") or [])
    if "virtual_ingredient_proxy" in flags:
        vcount = int(submission.get("virtual_ingredient_count") or (bundle.get("ingredient_summary") or {}).get("virtual") or 0)
        lines.append(
            f"原料映射提示：含 {vcount} 项按真实原料大类粗匹配的虚拟标准原料，仅保存在你的临时商品库中，不影响正式商品库。"
            if vcount
            else "原料映射提示：部分原料已按真实原料大类完成粗匹配，仅保存在你的临时商品库中，不影响正式商品库。"
        )
    if "estimated_compound_fraction" in flags:
        lines.append("配方画像：含估算。部分原料组未注明比例，相关结果可能随实际比例变化。")

    current = load_product_portraits([current_formula_id]).get(int(current_formula_id)) if current_formula_id else None
    comparison = None
    if current_formula_id:
        if current and target:
            # Align calculation_version if formal product is still on compatible rollout version
            target_for_compare = dict(target)
            cur_ver = current.get("calculation_version")
            tgt_ver = target_for_compare.get("calculation_version")
            if cur_ver and tgt_ver and cur_ver != tgt_ver:
                if cur_ver in _compatible_dependency_fingerprints(tgt_ver):
                    target_for_compare["calculation_version"] = cur_ver
            comparison = compare_portraits(current, target_for_compare)
        else:
            comparison = compare_portraits(current, target)
        lines.append(portrait_comparison_text(comparison))

    return {
        "response_type": "result_card",
        "reply": "\n\n".join(lines),
        "result": {
            "intent": "food_analysis",
            "status": "ready",
            "is_temporary": True,
            "temp_fingerprint_id": submission.get("temp_fingerprint_id"),
            "temp_formula_id": submission.get("temp_formula_id"),
            "catalog_key": submission.get("catalog_key"),
            "result_id": bundle.get("result_id"),
            "result_stage": "temporary",
            "portrait_comparison": comparison,
            "product_portrait": target,
            "comparison_current_portrait": current,
            "quality_flags": flags,
            "food_candidates": [],
        },
    }
