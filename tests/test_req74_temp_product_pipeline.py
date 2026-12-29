"""Comprehensive tests for Requirement 74: Isolated Temporary Product Library workflow.

Covers:
1. Virtual standard ingredient coarse matching (VSTD_* IDs linked to real major categories).
2. Brand & product name completion with independent '临时商品' fallback rules.
3. Flowchart routing: formal unique hit vs formal miss/ambiguity -> temp fingerprint library.
4. Temp calculation cache validity check: reuse valid result vs recompute on stale dependency.
5. Unified in-memory calculation engine producing formal-compatible portraits & wide scores.
6. Unified comparison: Guardian Chat portrait comparison & /api/cat-food-compare/compare.
7. Existing API reuse (optional brand/product upload, PATCH name completion, GET temp-products,
   status polling, orchestrator catfood_temp_analysis definition & partial nutrition check).
"""

from __future__ import annotations

import io
import json
from unittest.mock import MagicMock, patch

import pytest

from services import virtual_ingredient_mapping_service as vmap
from services import temp_calculation_engine_service as tcalc
from services import temp_product_service as tsvc


# ---------------------------------------------------------------------------
# 1. Virtual standard ingredient coarse matching
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw_name, expected_family, expected_role, expected_cat",
    [
        ("冷鲜土鸡胸肉冻干碎", "鸡肉类", "蛋白质供给", "protein"),
        ("樱桃谷鸭肝粉", "鸭肉类", "蛋白质供给", "protein"),
        ("深海大西洋鲑鱼腩", "鱼类/海洋蛋白类", "蛋白质供给", "protein"),
        ("南极磷虾肉粉", "甲壳/贝类", "蛋白质供给", "protein"),
        ("新西兰草饲羔羊肉", "羊肉类", "蛋白质供给", "protein"),
        ("浓缩豌豆分离蛋白", "豆类/植物蛋白类", "蛋白质供给", "protein"),
        ("秘鲁深海凤尾鱼油", "动物油脂类", "脂肪酸支持", "fat"),
        ("冷榨有机亚麻籽油", "植物油脂类", "脂肪酸支持", "fat"),
        ("冻干紫薯颗粒", "根茎/淀粉类", "碳水供给", "carbohydrate"),
        ("脱壳红扁豆仁", "豆类/淀粉类", "碳水供给", "carbohydrate"),
        ("有机全谷燕麦粒", "谷物/淀粉类", "碳水供给", "carbohydrate"),
        ("天然菊苣根菊粉", "益生元/可发酵纤维类", "益生元支持", "prebiotic"),
        ("进口洋车前子壳粉", "纤维来源类", "膳食纤维支持", "fiber"),
        ("冻干野生蓝莓果粉", "果蔬类", "抗氧化支持", "antioxidant"),
        ("凝结芽孢杆菌发酵粉", "益生菌类", "益生菌支持", "probiotic"),
        ("蛋氨酸螯合锌复合矿物质", "矿物质/电解质类", "矿物质补充", "mineral"),
        ("天然迷迭香抗氧化提取物", "草本/植物功能原料类", "抗氧化支持", "antioxidant"),
        ("神秘太空未知配方粉X99", "复合添加剂类", "复合功能", "other"),
    ],
)
def test_coarse_match_virtual_ingredient_links_to_real_major_category(
    raw_name, expected_family, expected_role, expected_cat
):
    result = vmap.coarse_match_virtual_ingredient(raw_name)
    assert result["is_virtual"] is True
    assert result["standard_ingredient_id"].startswith("VSTD_")
    assert result["ingredient_family"] == expected_family
    assert result["primary_nutrition_role"] == expected_role
    assert result["science_profile"]["science_status"] == "active"
    assert result["science_profile"]["nutrition_category"] == expected_cat
    # Deterministic virtual ID
    again = vmap.coarse_match_virtual_ingredient(raw_name)
    assert again["standard_ingredient_id"] == result["standard_ingredient_id"]


def test_map_ingredients_for_temp_formula_mixes_standard_virtual_and_noise():
    formal_lookup = {
        "鲜鸡肉": {
            "standard_ingredient_id": "STD00002",
            "standard_name": "鲜鸡肉",
            "ingredient_family": "鸡肉类",
            "source_type": "animal",
            "animal_source": "鸡",
            "primary_nutrition_role": "蛋白质供给",
            "_match_method": "exact_standard",
            "_confidence": 1.0,
        },
        "三文鱼油": {
            "standard_ingredient_id": "STD00050",
            "standard_name": "三文鱼油",
            "ingredient_family": "动物油脂类",
            "source_type": "animal",
            "animal_source": None,
            "primary_nutrition_role": "脂肪酸支持",
            "_match_method": "alias_standard",
            "_confidence": 0.96,
        },
    }
    formal_profiles = {
        "STD00002": {
            "standard_ingredient_id": "STD00002",
            "science_status": "active",
            "profile_version": "science-v1",
            "nutrition_category": "protein",
            "domain_attributes_json": json.dumps({"protein_form": "fresh"}),
            "function_attributes_json": json.dumps({}),
        },
        "STD00050": {
            "standard_ingredient_id": "STD00050",
            "science_status": "active",
            "profile_version": "science-v1",
            "nutrition_category": "fat",
            "domain_attributes_json": json.dumps({"fat_source": "marine", "fat_functions": ["omega3"]}),
            "function_attributes_json": json.dumps({}),
        },
    }
    noise = {"水"}
    raw = "原料组成：鲜鸡肉45%、秘制散养乳鸽肉15%、三文鱼油3%、进口洋车前子壳、天然菊苣菊粉、水。添加剂组成：牛磺酸"
    mapped = vmap.map_ingredients_for_temp_formula(
        raw,
        reference_bundle=(formal_lookup, formal_profiles, noise),
    )
    assert mapped["matched_standard_count"] == 2
    assert mapped["virtual_ingredient_count"] == 3
    assert mapped["ignored_ingredient_count"] == 1
    assert len(mapped["effective_items"]) == 5
    # Every effective item has a non-empty standard_ingredient_id & active science profile
    for item in mapped["effective_items"]:
        sid = item["standard_ingredient_id"]
        assert sid
        assert mapped["science_profiles"][sid]["science_status"] == "active"
    virtual_families = {v["raw_name"]: v["mapped_family"] for v in mapped["virtual_ingredients"]}
    assert virtual_families["秘制散养乳鸽肉15%"] == "其他动物蛋白类"
    assert virtual_families["进口洋车前子壳"] == "纤维来源类"
    assert virtual_families["天然菊苣菊粉"] == "益生元/可发酵纤维类"


# ---------------------------------------------------------------------------
# 2. Brand & Product name resolution (Flowchart Boxes 5 & 6)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "user_brand, user_product, ocr_brand, ocr_product, expected",
    [
        ("", "", "", "", ("临时商品", "临时商品")),
        ("百利", "", "", "", ("百利", "临时商品")),
        ("", "高蛋白鸡肉粮", "", "", ("临时商品", "高蛋白鸡肉粮")),
        ("", "", "渴望", "六种鱼", ("渴望", "六种鱼")),
        ("", "", "渴望", "", ("渴望", "临时商品")),
        ("", "", "", "六种鱼", ("临时商品", "六种鱼")),
        ("自定义品牌", "", "渴望", "六种鱼", ("自定义品牌", "六种鱼")),
        ("", "自定义产品", "渴望", "六种鱼", ("渴望", "自定义产品")),
        ("手动品牌", "手动产品", "渴望", "六种鱼", ("手动品牌", "手动产品")),
    ],
)
def test_resolve_display_names_flowchart_rules(user_brand, user_product, ocr_brand, ocr_product, expected):
    assert tsvc.resolve_display_names(
        user_brand=user_brand,
        user_product=user_product,
        ocr_brand=ocr_brand,
        ocr_product=ocr_product,
    ) == expected


# ---------------------------------------------------------------------------
# 3. Formal recipe fingerprint matching (Flowchart Box 4: unique hit vs miss)
# ---------------------------------------------------------------------------

def test_match_formal_formula_fingerprint_unique_hit_vs_ambiguous():
    cur = MagicMock()
    # Unique hit -> returns standardized product
    cur.fetchall.return_value = [
        {
            "formula_id": 101,
            "product_id": 55,
            "formula_version": 2,
            "brand_id": 12,
            "standard_brand_name": "蓝氏",
            "standard_product_name": "猎鸟乳鸽",
            "display_name": "猎鸟乳鸽",
            "nutrition_json": "{}",
        }
    ]
    res = tsvc.match_formal_formula_fingerprint("fp123", {}, cursor=cur)
    assert res["matched"] is True
    assert res["formula_id"] == 101
    assert res["catalog_key"] == "formula:101"

    # Ambiguous (2 different formal products share same fingerprint, no brand disambiguator) -> miss -> temp flow
    cur.fetchall.return_value = [
        {
            "formula_id": 101, "product_id": 55, "formula_version": 1, "brand_id": 12,
            "standard_brand_name": "蓝氏", "standard_product_name": "A款", "display_name": "A款", "nutrition_json": "{}",
        },
        {
            "formula_id": 102, "product_id": 56, "formula_version": 1, "brand_id": 13,
            "standard_brand_name": "鲜朗", "standard_product_name": "B款", "display_name": "B款", "nutrition_json": "{}",
        },
    ]
    res_amb = tsvc.match_formal_formula_fingerprint("fp123", {}, cursor=cur)
    assert res_amb["matched"] is False
    assert res_amb["reason"] == "ambiguous_formal_fingerprint"


# ---------------------------------------------------------------------------
# 4. Temp calculation cache validity check (Flowchart Box: 计算结果是否有效)
# ---------------------------------------------------------------------------

def test_temp_calculation_validity_check():
    cur = MagicMock()
    valid_portrait = json.dumps({"formula_id": 900000001, "dimensions": {"protein": {"score": 0.4}}})
    cur.fetchone.return_value = {
        "id": 7,
        "temp_formula_id": 900000001,
        "temp_fingerprint_id": "TF_ABC123",
        "input_fingerprint": "in_fp",
        "dependency_fingerprint": "dep_v1",
        "engine_version": tcalc.ENGINE_VERSION,
        "status": "ready",
        "result_stage": "temporary",
        "total_ingredient_count": 5,
        "matched_standard_count": 3,
        "virtual_ingredient_count": 2,
        "ignored_ingredient_count": 0,
        "features_json": json.dumps({"protein_score": 0.4}),
        "portrait_json": valid_portrait,
        "risks_json": "[]",
        "nutrition_json": "{}",
        "quality_flags_json": json.dumps(["temporary_product", "virtual_ingredient_proxy"]),
        "updated_at": "2026-12-29 17:00:00",
    }
    with patch.object(tsvc, "_compatible_dependency_fingerprints", side_effect=lambda dep: {dep}):
        hit = tsvc._get_valid_temp_calculation(cur, 900000001, current_input_fp="in_fp", current_dep_fp="dep_v1")
        assert hit is not None
        assert hit["result_id"] == "temp:7"
        assert hit["is_temporary"] is True

        # Stale dependency -> invalid (must recompute)
        stale_dep = tsvc._get_valid_temp_calculation(cur, 900000001, current_input_fp="in_fp", current_dep_fp="dep_v2")
        assert stale_dep is None

        # Changed input -> invalid (must recompute)
        stale_in = tsvc._get_valid_temp_calculation(cur, 900000001, current_input_fp="in_fp_new", current_dep_fp="dep_v1")
        assert stale_in is None


# ---------------------------------------------------------------------------
# 5. Unified in-memory calculation engine (zero DB writes)
# ---------------------------------------------------------------------------

def test_unified_in_memory_calculation_engine_produces_formal_compatible_portrait():
    raw = "鲜鸡肉45%、鸡肉粉20%、秘制散养乳鸽肉10%、鸡油5%、深海鱼油2%、紫薯粉8%、洋车前子壳、菊粉"
    mapped = vmap.map_ingredients_for_temp_formula(raw, reference_bundle=({}, {}, set()))
    nutrition = {
        "粗蛋白": {"metric_name": "粗蛋白", "operator": ">=", "value": 42.0, "unit": "%", "basis": "干物质"},
        "粗脂肪": {"metric_name": "粗脂肪", "operator": ">=", "value": 18.0, "unit": "%", "basis": "干物质"},
        "粗纤维": {"metric_name": "粗纤维", "operator": "<=", "value": 4.0, "unit": "%", "basis": "干物质"},
        "水分": {"metric_name": "水分", "operator": "<=", "value": 10.0, "unit": "%", "basis": "原物质"},
    }
    with patch.object(tcalc, "_load_scoring_configs", return_value=(tcalc.DEFAULT_POSITION_WEIGHTS, 0.5, tcalc.DEFAULT_FAT_SCORE_RANGES)):
        bundle = tcalc.compute_temp_formula_bundle(
            temp_formula_id=900000001,
            temp_fingerprint_id="TF_UNITTEST0001",
            brand_name="临时商品",
            product_name="高肉配方",
            raw_ingredient_composition=raw,
            mapping_result=mapped,
            nutrition=nutrition,
            input_fingerprint="input_fp_1",
            dep_fingerprint="dep_fp_1",
            use_feature_db=False,
        )
    portrait = bundle["portrait"]
    assert portrait["formula_id"] == 900000001
    assert portrait["is_temporary"] is True
    assert portrait["calculation_version"] == "dep_fp_1"
    assert set(portrait["dimensions"].keys()) == {
        "protein_quality", "protein", "fat", "fiber", "carbohydrate", "prebiotic"
    }
    assert portrait["dimensions"]["protein_quality"]["score"] is not None
    assert portrait["dimensions"]["protein"]["score"] is not None
    assert portrait["dimensions"]["fat"]["score"] is not None
    assert "temporary_product" in bundle["quality_flags"]
    assert "virtual_ingredient_proxy" in bundle["quality_flags"]
    assert bundle["nutrition"]["粗蛋白"]["value"] == 42.0

    # Verify Guardian Chat portrait comparison against a formal product works seamlessly!
    formal_portrait = {
        **portrait,
        "formula_id": 101,
        "is_temporary": False,
        "quality_flags": [],
    }
    sub = {
        "display_brand": "临时商品",
        "display_product_name": "高肉配方",
        "temp_fingerprint_id": "TF_UNITTEST0001",
        "temp_formula_id": 900000001,
        "catalog_key": "temp_formula:TF_UNITTEST0001",
        "virtual_ingredient_count": len(mapped["virtual_ingredients"]),
        "calculation_result": bundle,
    }
    with patch("services.guardian_product_portrait_service.load_product_portraits", return_value={101: formal_portrait}):
        reply = tsvc.build_temp_submission_reply(sub, current_formula_id=101)
    assert reply["response_type"] == "result_card"
    assert reply["result"]["is_temporary"] is True
    assert reply["result"]["portrait_comparison"]["status"] == "ready"
    assert "临时商品分析结果" in reply["reply"]


# ---------------------------------------------------------------------------
# 6. Orchestrator pipeline definition & partial nutrition relaxation
# ---------------------------------------------------------------------------

def test_orchestrator_temp_pipeline_definition_and_partial_nutrition_ocr():
    from services import orchestrator_service as orch

    defs = {n.node_code: n for n in orch.get_pipeline_definition("catfood_temp_analysis")}
    assert list(defs.keys()) == ["upload_check", "ocr_formula", "temp_product_process"]
    assert defs["temp_product_process"].depends_on == ("ocr_formula",)

    # Formal pipeline rejects OCR output missing >=2 nutrition metrics
    ocr_only_ingredients = {
        "ocr_text": "配料表：鲜鸡肉45%、鸡肉粉20%、鱼油3%、木薯淀粉10%、甜菜粕2%",
        "ingredient_composition": "鲜鸡肉45%、鸡肉粉20%、鱼油3%、木薯淀粉10%、甜菜粕2%",
    }
    formal_chk = orch.output_check("ocr_formula", ocr_only_ingredients, {"temp_product_flow": False})
    assert not formal_chk.passed and formal_chk.status == orch.NODE_NEED_REVIEW

    # Temp flow allows ingredient-only photo to proceed without blocking!
    temp_chk = orch.output_check("ocr_formula", ocr_only_ingredients, {"temp_product_flow": True})
    assert temp_chk.passed and temp_chk.status == orch.NODE_SUCCESS


# ---------------------------------------------------------------------------
# 7. Reused & new HTTP endpoints + status polling
# ---------------------------------------------------------------------------

def test_food_submission_status_for_temp_flow():
    from services import miniprogram_food_submission_service as sub_svc

    conn = MagicMock()
    conn.__enter__.return_value = conn
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = {
        "id": "sub1",
        "status": "active",
        "review_status": "pending",
        "publish_status": "unpublished",
        "recognition_status": "success",
        "updated_at": "2026-12-29 17:30:00",
        "orchestrator_task_id": "task1",
        "task_type": "catfood_temp_analysis",
        "task_status": "done",
        "task_updated_at": "2026-12-29 17:30:00",
        "temp_source_type": "temporary",
        "temp_fingerprint_id": "TF_1234567890ABCDEF",
        "temp_formula_id": 900000001,
        "temp_formal_formula_id": None,
        "temp_display_brand": "临时商品",
        "temp_display_product": "高肉配方",
        "temp_calc_id": 88,
        "temp_calc_status": "ready",
    }
    cur.fetchall.return_value = [
        {"node_code": "upload_check", "node_status": "success", "updated_at": "2026-12-29 17:29:50"},
        {"node_code": "ocr_formula", "node_status": "success", "updated_at": "2026-12-29 17:29:55"},
        {"node_code": "temp_product_process", "node_status": "success", "updated_at": "2026-12-29 17:30:00"},
    ]
    with patch.object(sub_svc, "_connect", return_value=conn), \
         patch.object(sub_svc, "init_food_submission_tables"), \
         patch("services.formula_calculation_service.enabled", return_value=True):
        res = sub_svc.get_food_submission_status("u1", "sub1")["item"]
    assert res["result_available"] is True
    assert res["result_stage"] == "temporary"
    assert res["result_id"] == "temp:88"
    assert res["is_temporary"] is True
    assert res["is_processing"] is False
    assert res["needs_refresh"] is False
    assert res["temp_fingerprint_id"] == "TF_1234567890ABCDEF"
    assert cur.execute.call_count == 2


def test_miniprogram_routes_for_req74(monkeypatch):
    monkeypatch.setenv("CHONGXI_SESSION_SECRET", "test-secret")
    from main import create_app

    client = create_app().test_client()

    # Auth guard on new endpoints
    assert client.patch("/api/miniprogram/food-submissions/sub1", json={"brand_name": "蓝氏"}).status_code == 401
    assert client.get("/api/miniprogram/temp-products").status_code == 401

    # Optional brand/product on reused POST /api/miniprogram/food-submissions
    with patch("api.miniprogram_api._user_id_from_request", return_value="u1"), \
         patch("api.miniprogram_api.create_food_submission", return_value={"ok": True, "item": {"id": "sub1", "display_brand": "", "display_product_name": ""}}) as mock_create:
        resp = client.post(
            "/api/miniprogram/food-submissions",
            data={"images": (io.BytesIO(b"fakejpg"), "label.jpg")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 202
        assert mock_create.call_args.kwargs["brand_name"] is None
        assert mock_create.call_args.kwargs["product_name"] is None

    # PATCH name completion
    with patch("api.miniprogram_api._user_id_from_request", return_value="u1"), \
         patch("api.miniprogram_api.update_food_submission_names", return_value={"ok": True, "item": {"id": "sub1", "display_brand": "百利", "display_product_name": "临时商品"}}):
        resp = client.patch("/api/miniprogram/food-submissions/sub1", json={"brand_name": "百利"})
        assert resp.status_code == 200
        assert resp.get_json()["item"]["display_brand"] == "百利"

    # GET temp-products list
    with patch("api.miniprogram_api._user_id_from_request", return_value="u1"), \
         patch("api.miniprogram_api.list_user_temp_products", return_value={"ok": True, "count": 1, "items": [{"temp_fingerprint_id": "TF_1"}]}):
        resp = client.get("/api/miniprogram/temp-products")
        assert resp.status_code == 200
        assert resp.get_json()["count"] == 1

    # Internal node endpoint POST /api/catfood/temp-products/process
    with patch("api.temp_product_api.run_temp_product_node", return_value={"ok": True, "source_type": "temporary", "temp_formula_id": 900000001}):
        resp = client.post("/api/catfood/temp-products/process", json={"submission_id": "sub1"})
        assert resp.status_code == 200
        assert resp.get_json()["temp_formula_id"] == 900000001


def test_compare_endpoint_supports_temp_vs_formal(monkeypatch):
    monkeypatch.setenv("CHONGXI_SESSION_SECRET", "test-secret")
    import main as main_mod
    from consumer_apps import product_compare_qwen as compare_app

    raw = "鲜鸡肉45%、鸡肉粉20%、秘制散养乳鸽肉10%、鸡油5%、深海鱼油2%、紫薯粉8%、洋车前子壳、菊粉"
    mapped = vmap.map_ingredients_for_temp_formula(raw, reference_bundle=({}, {}, set()))
    nutrition = {
        "粗蛋白": {"metric_name": "粗蛋白", "operator": ">=", "value": 42.0, "unit": "%", "basis": "干物质"},
        "粗脂肪": {"metric_name": "粗脂肪", "operator": ">=", "value": 18.0, "unit": "%", "basis": "干物质"},
    }
    with patch.object(tcalc, "_load_scoring_configs", return_value=(tcalc.DEFAULT_POSITION_WEIGHTS, 0.5, tcalc.DEFAULT_FAT_SCORE_RANGES)):
        bundle = tcalc.compute_temp_formula_bundle(
            temp_formula_id=900000002,
            temp_fingerprint_id="TF_COMPARE0002",
            brand_name="临时商品",
            product_name="用户上传粮",
            raw_ingredient_composition=raw,
            mapping_result=mapped,
            nutrition=nutrition,
            input_fingerprint="in2",
            dep_fingerprint="dep2",
            use_feature_db=False,
        )
    temp_loaded = {
        "source_type": "temporary",
        "temp_formula_id": 900000002,
        "temp_fingerprint_id": "TF_COMPARE0002",
        "catalog_key": "temp_formula:TF_COMPARE0002",
        "display_brand_name": "临时商品",
        "display_product_name": "用户上传粮",
        "ingredient_composition": raw,
        "nutrition": nutrition,
        "bundle": bundle,
    }
    formal_wide = dict(bundle["wide_score_row"])
    formal_wide.update(
        formula_id=101,
        brand="蓝氏",
        brand_name="蓝氏",
        product_name="猎鸟乳鸽",
        protein_quality_score=0.82,
        fat_score=0.45,
        starch_burden_score=0.8,
        p_total_score=3.1,
    )
    import pandas as pd
    formal_score_df = compare_app.build_score_profile(pd.Series(formal_wide))
    formal_ctx = {
        "query_name": "蓝氏 猎鸟乳鸽",
        "name": "猎鸟乳鸽",
        "brand_name": "蓝氏",
        "ingredient_composition": "鲜乳鸽、鲜鸡肉",
        "formula_id": 101,
        "source_id": 10,
        "product_key": "蓝氏||猎鸟乳鸽",
        "guarantee_values": [],
        "material_role_evidence": {},
        "data": {"score": formal_wide, "black_chin": None, "soft_stool": None, "pool_summary": {}},
        "score_df": formal_score_df,
        "profile_df": compare_app.build_compare_profile(formal_score_df),
        "baseline_df": compare_app.build_baseline_profile({}),
        "black_chin_row": None,
        "soft_stool_row": None,
        "black_chin_tags": [],
        "soft_stool_tags": [],
        "black_chin_risk": {"risk_level": "低风险", "rank": 10, "percentile": 0.2, "relative_position": "前20%", "tags": []},
        "soft_stool_risk": {"risk_level": "低风险", "rank": 12, "percentile": 0.25, "relative_position": "前25%", "tags": []},
    }

    with patch.object(main_mod, "_load_compare_app", return_value=compare_app), \
         patch.object(compare_app, "build_product_context", return_value=formal_ctx), \
         patch.object(compare_app, "get_engine", side_effect=RuntimeError("offline unit test")), \
         patch("services.temp_product_service.load_temp_product_for_compare", return_value=temp_loaded):
        resp = main_mod._build_cat_food_compare_response({
            "current_food": "蓝氏 猎鸟乳鸽",
            "current_formula_id": "101",
            "target_temp_fingerprint_id": "TF_COMPARE0002",
        })

    assert resp["current_food"]["is_temporary"] is False
    assert resp["current_food"]["brand_name"] == "蓝氏"
    assert resp["target_food"]["is_temporary"] is True
    assert resp["target_food"]["temp_fingerprint_id"] == "TF_COMPARE0002"
    assert resp["target_food"]["catalog_key"] == "temp_formula:TF_COMPARE0002"
    assert resp["target_food"]["name"] == "用户上传粮"
    assert len(resp["profile_diff"]) == 7
    assert len(resp["friendly_rows"]) > 0
    assert resp["llm_context"]["product_b"]["name"] == "用户上传粮"
