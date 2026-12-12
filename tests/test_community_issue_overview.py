"""Unit tests for Requirement 69 community issue-factor pipeline & overview service."""
from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.community_issue_factor_service import (
    DEFAULT_SAFE_SOLUTIONS,
    SCHEMA_VERSION,
    aggregate_issue_overview,
    classify_comment_rule_based,
    deduplicate_comment_rows,
    extract_issue_factors_from_knowledge,
    get_issue_community_overview,
    is_comment_relevant_to_issue,
    plain_text_overview,
    validate_llm_batch_mappings,
)
from scripts.run_community_issue_overview_schedule import process_issue


SAMPLE_KNOWLEDGE_ROWS = [
    {
        "id": 1,
        "species_code": "cat",
        "issue_code": "STOOL_ODOR",
        "cause_type": "diet",
        "cause": "• 日粮蛋白质量偏低或蛋白摄入过高\n• 高蛋白低消化率饮食\n• 过量不可发酵纤维摄入",
    },
    {
        "id": 2,
        "species_code": "cat",
        "issue_code": "STOOL_ODOR",
        "cause_type": "disease",
        "cause": "• 肠道感染或寄生虫感染\n• 小肠消化吸收不良\n• 肠道菌群紊乱",
    },
    {
        "id": 3,
        "species_code": "cat",
        "issue_code": "STOOL_ODOR",
        "cause_type": "environment",
        "cause": "• 应激（环境变化）",
    },
    {
        "id": 4,
        "species_code": "cat",
        "issue_code": "STOOL_ODOR",
        "cause_type": "feeding_behavior",
        "cause": "• 突然换粮\n• 喂食过量",
    },
]


class FakeCursor:
    def __init__(self, rows):
        self._rows = rows
        self.last_sql = None
        self.last_params = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        self.last_sql = sql
        self.last_params = params

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    def __init__(self, rows):
        self._rows = rows

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def cursor(self):
        return FakeCursor(self._rows)


class CommunityIssueOverviewTests(unittest.TestCase):
    def test_extract_issue_factors_from_knowledge_preserves_kp_ids(self):
        factors = extract_issue_factors_from_knowledge(
            "cat", "STOOL_ODOR", "便便臭", SAMPLE_KNOWLEDGE_ROWS
        )
        codes = [f["factor_code"] for f in factors]
        self.assertIn("RECENT_FOOD_SWITCH", codes)
        self.assertIn("FORMULA_INTOLERANCE", codes)
        self.assertIn("OVERFEEDING_TREATS", codes)
        self.assertIn("DIGESTIVE_ABSORPTION", codes)
        self.assertIn("PARASITE_INFECTION", codes)
        by_code = {f["factor_code"]: f for f in factors}
        self.assertEqual(by_code["RECENT_FOOD_SWITCH"]["knowledge_point_ids"], [4])
        self.assertEqual(by_code["PARASITE_INFECTION"]["knowledge_point_ids"], [2])

    def test_relevance_blocks_halitosis_and_dog_bleed(self):
        halitosis_row = {
            "comment_type": "用户经验",
            "comment_snapshot": "我家猫嘴巴好臭，是不是口臭呀，刷牙后好了",
            "phenomenon": json.dumps([{"text": "口臭", "quote": "嘴巴好臭"}], ensure_ascii=False),
            "object": json.dumps({"species": "猫"}, ensure_ascii=False),
        }
        self.assertFalse(is_comment_relevant_to_issue(halitosis_row, "cat", "STOOL_ODOR", "便便臭"))

        dog_row = {
            "comment_type": "用户经验",
            "comment_snapshot": "我家小狗拉屎巨臭，换了狗粮好多了",
            "phenomenon": json.dumps([{"text": "便便臭", "quote": "拉屎巨臭"}], ensure_ascii=False),
            "object": json.dumps({"species": "狗"}, ensure_ascii=False),
        }
        self.assertFalse(is_comment_relevant_to_issue(dog_row, "cat", "STOOL_ODOR", "便便臭"))

        valid_cat_row = {
            "comment_type": "用户经验",
            "comment_snapshot": "我家猫刚换了高蛋白猫粮后便便特别臭，换回原猫粮三天就不臭了",
            "phenomenon": json.dumps([{"text": "便便特别臭", "quote": "便便特别臭"}], ensure_ascii=False),
            "object": json.dumps({"species": "猫"}, ensure_ascii=False),
        }
        self.assertTrue(is_comment_relevant_to_issue(valid_cat_row, "cat", "STOOL_ODOR", "便便臭"))

    def test_rule_attribution_and_unsafe_drug_filtering(self):
        factors = extract_issue_factors_from_knowledge("cat", "STOOL_ODOR", "便便臭", SAMPLE_KNOWLEDGE_ROWS)
        row = {
            "comment_external_id": "a" * 32,
            "search_keyword": "猫便便臭",
            "comment_type": "用户经验",
            "comment_date": "2026-11-15",
            "comment_snapshot": "刚换了高蛋白猫粮便便巨臭，后来换回原猫粮并喂益生菌，第三天不臭了，也别乱吃阿莫西林50mg",
            "object": json.dumps({"species": "猫"}, ensure_ascii=False),
            "phenomenon": json.dumps([{"text": "便便巨臭", "quote": "便便巨臭"}], ensure_ascii=False),
            "scenario": json.dumps([{"text": "刚换了高蛋白猫粮", "quote": "刚换了高蛋白猫粮", "nature": "self_report"}], ensure_ascii=False),
            "cause": json.dumps([{"text": "高蛋白猫粮不耐受", "quote": "刚换了高蛋白猫粮", "nature": "speculation"}], ensure_ascii=False),
            "action": json.dumps(
                [
                    {"action_id": "A1", "name": "换回原猫粮", "status": "performed", "quote": "换回原猫粮"},
                    {"action_id": "A2", "name": "喂益生菌", "status": "performed", "quote": "喂益生菌"},
                    {"action_id": "A3", "name": "喂阿莫西林50mg", "status": "performed", "quote": "阿莫西林50mg"},
                ],
                ensure_ascii=False,
            ),
            "outcome": json.dumps(
                [
                    {"action_id": "A1", "direction": "improved", "result": "不臭了", "quote": "第三天不臭了"},
                    {"action_id": "A2", "direction": "improved", "result": "不臭了", "quote": "第三天不臭了"},
                    {"action_id": "A3", "direction": "improved", "result": "不臭了", "quote": "第三天不臭了"},
                ],
                ensure_ascii=False,
            ),
        }
        mapped = classify_comment_rule_based(row, "cat", "STOOL_ODOR", "便便臭", factors)
        self.assertEqual(mapped["is_relevant"], 1)
        self.assertIn("RECENT_FOOD_SWITCH", mapped["factor_codes"])
        self.assertIn("FORMULA_INTOLERANCE", mapped["factor_codes"])
        sol_codes = {x["solution_code"] for x in mapped["action_outcomes"]}
        self.assertEqual(sol_codes, {"SWITCH_OR_REVERT_FOOD", "SUPPLEMENT_PROBIOTICS"})

    def test_validate_llm_batch_rejects_ungrounded_quote_and_invalid_codes(self):
        factors = extract_issue_factors_from_knowledge("cat", "STOOL_ODOR", "便便臭", SAMPLE_KNOWLEDGE_ROWS)
        batch = [
            {
                "comment_external_id": "1" * 32,
                "search_keyword": "猫便便臭",
                "comment_type": "用户经验",
                "comment_date": "2026-11-20",
                "comment_snapshot": "刚换粮后便便臭，补充益生菌一周后好多了",
                "phenomenon": json.dumps([{"text": "便便臭", "quote": "便便臭"}], ensure_ascii=False),
                "scenario": json.dumps([{"text": "刚换粮", "quote": "刚换粮"}], ensure_ascii=False),
                "action": json.dumps([{"action_id": "A1", "name": "补充益生菌", "status": "performed", "quote": "补充益生菌"}], ensure_ascii=False),
                "outcome": json.dumps([{"action_id": "A1", "direction": "improved", "quote": "好多了"}], ensure_ascii=False),
            },
            {
                "comment_external_id": "2" * 32,
                "search_keyword": "猫便便臭",
                "comment_type": "用户经验",
                "comment_date": "2026-11-21",
                "comment_snapshot": "我家猫换了粮之后大便超级臭",
                "phenomenon": json.dumps([{"text": "大便超级臭", "quote": "大便超级臭"}], ensure_ascii=False),
                "scenario": json.dumps([{"text": "换了粮", "quote": "换了粮"}], ensure_ascii=False),
            },
        ]
        raw_llm = {
            "items": [
                {
                    "comment_external_id": "1" * 32,
                    "is_relevant": True,
                    "factor_codes": ["RECENT_FOOD_SWITCH", "FAKE_CODE"],
                    "action_outcomes": [
                        {"solution_code": "SUPPLEMENT_PROBIOTICS", "direction": "improved"},
                        {"solution_code": "FAKE_SOL", "direction": "improved"},
                    ],
                    "quote": "刚换粮后便便臭",
                },
                {
                    "comment_external_id": "2" * 32,
                    "is_relevant": True,
                    "factor_codes": ["PARASITE_INFECTION"],
                    "action_outcomes": [],
                    "quote": "编造的不存在引文",
                },
            ]
        }
        out = validate_llm_batch_mappings(
            raw_llm, batch, "cat", "STOOL_ODOR", factors, DEFAULT_SAFE_SOLUTIONS, "deepseek-chat"
        )
        by_id = {x["comment_external_id"]: x for x in out}
        self.assertEqual(by_id["1" * 32]["factor_codes"], ["RECENT_FOOD_SWITCH"])
        self.assertEqual(len(by_id["1" * 32]["action_outcomes"]), 1)
        self.assertEqual(by_id["1" * 32]["model_name"], "deepseek-chat")
        # Second item had fabricated quote -> safely fell back to rule-v1 (RECENT_FOOD_SWITCH, not PARASITE_INFECTION)
        self.assertEqual(by_id["2" * 32]["model_name"], "rule-v1")
        self.assertEqual(by_id["2" * 32]["factor_codes"], ["RECENT_FOOD_SWITCH"])

    def test_aggregation_math_multilabel_and_window_filtering(self):
        factors = extract_issue_factors_from_knowledge("cat", "STOOL_ODOR", "便便臭", SAMPLE_KNOWLEDGE_ROWS)
        mappings = []
        # 12 recent relevant comments (within 180d of 2026-12-12)
        for i in range(12):
            fcodes = []
            if i < 8:
                fcodes.append("RECENT_FOOD_SWITCH")
            if i < 4:
                fcodes.append("FORMULA_INTOLERANCE")
            aoutcomes = []
            if i < 6:
                aoutcomes.append(
                    {
                        "solution_code": "SWITCH_OR_REVERT_FOOD",
                        "direction": "improved" if i < 5 else "unchanged",
                    }
                )
            mappings.append(
                {
                    "comment_external_id": f"{i:032d}",
                    "comment_date": "2026-11-01",
                    "is_relevant": 1,
                    "factor_codes": fcodes,
                    "action_outcomes": aoutcomes,
                }
            )
        # 1 older comment (> 180 days ago) should be excluded from 180d window, included in all-time
        mappings.append(
            {
                "comment_external_id": "f" * 32,
                "comment_date": "2025-01-01",
                "is_relevant": 1,
                "factor_codes": ["PARASITE_INFECTION"],
                "action_outcomes": [],
            }
        )
        # 1 irrelevant comment must be excluded completely
        mappings.append(
            {
                "comment_external_id": "e" * 32,
                "comment_date": "2026-11-10",
                "is_relevant": 0,
                "factor_codes": ["RECENT_FOOD_SWITCH"],
                "action_outcomes": [],
            }
        )

        ov180 = aggregate_issue_overview(
            "cat",
            "STOOL_ODOR",
            "便便臭",
            factors,
            mappings,
            window_days=180,
            reference_date=date(2026, 12, 12),
            min_valid_experience=10,
            min_solution_samples=5,
        )
        self.assertEqual(ov180["status"], "ready")
        self.assertEqual(ov180["valid_experience_count"], 12)
        self.assertEqual(ov180["factor_explicit_count"], 8)
        self.assertEqual(ov180["action_feedback_count"], 6)
        # Multi-label rates: 8/8=100%, 4/8=50% -> sum > 100%
        self.assertEqual(ov180["factors"][0]["factor_code"], "RECENT_FOOD_SWITCH")
        self.assertEqual(ov180["factors"][0]["rate"], 100)
        self.assertEqual(ov180["factors"][1]["factor_code"], "FORMULA_INTOLERANCE")
        self.assertEqual(ov180["factors"][1]["rate"], 50)
        self.assertIn("以8条因素明确的记录为分母", ov180["factor_note"])
        # Solution improvement rate: 5/6 = 83%
        self.assertEqual(ov180["solutions"][0]["solution_code"], "SWITCH_OR_REVERT_FOOD")
        self.assertEqual(ov180["solutions"][0]["improvement_rate"], 83)

        ov_all = aggregate_issue_overview(
            "cat",
            "STOOL_ODOR",
            "便便臭",
            factors,
            mappings,
            window_days=0,
            reference_date=date(2026, 12, 12),
            min_valid_experience=10,
            min_solution_samples=5,
        )
        self.assertEqual(ov_all["valid_experience_count"], 13)
        self.assertEqual(ov_all["factor_explicit_count"], 9)

    def test_online_reader_falls_back_to_all_time_when_window_small(self):
        rows = [
            {
                "species_code": "cat",
                "issue_code": "STOOL_ODOR",
                "window_days": 180,
                "issue_name": "便便臭",
                "window_label": "近6个月相关讨论分析",
                "valid_experience_count": 5,
                "factor_explicit_count": 3,
                "action_feedback_count": 2,
                "factors_json": json.dumps([{"factor_code": "RECENT_FOOD_SWITCH", "label": "近期换粮", "rate": 67}]),
                "factor_note": "以3条因素明确的记录为分母，允许一个案例关联多个因素。",
                "solutions_json": "[]",
                "updated_at": "2026-12-12T23:50:00",
            },
            {
                "species_code": "cat",
                "issue_code": "STOOL_ODOR",
                "window_days": 0,
                "issue_name": "便便臭",
                "window_label": "历史相关讨论分析",
                "valid_experience_count": 80,
                "factor_explicit_count": 50,
                "action_feedback_count": 30,
                "factors_json": json.dumps([{"factor_code": "RECENT_FOOD_SWITCH", "label": "近期换粮", "rate": 72}]),
                "factor_note": "以50条因素明确的记录为分母，允许一个案例关联多个因素。",
                "solutions_json": "[]",
                "updated_at": "2026-12-12T23:50:00",
            },
        ]
        ov = get_issue_community_overview(
            "cat", "STOOL_ODOR", conn_factory=lambda: FakeConn(rows)
        )
        self.assertIsNotNone(ov)
        self.assertEqual(ov["window_days"], 0)
        self.assertEqual(ov["valid_experience_count"], 80)
        self.assertIn("社区数据概览", plain_text_overview(ov))

    def test_incremental_process_issue_skips_unchanged_comments(self):
        comments = [
            {
                "run_id": "r1",
                "comment_external_id": f"{i:032x}",
                "record_no": 1,
                "search_keyword": "猫便便臭",
                "comment_type": "用户经验",
                "comment_date": "2026-11-15",
                "comment_snapshot": "刚换粮猫便便特别臭，换回原猫粮不臭了",
                "phenomenon": json.dumps([{"text": "便便特别臭", "quote": "便便特别臭"}], ensure_ascii=False),
                "scenario": json.dumps([{"text": "刚换粮", "quote": "刚换粮"}], ensure_ascii=False),
                "action": json.dumps([{"action_id": "A1", "name": "换回原猫粮", "status": "performed", "quote": "换回原猫粮"}], ensure_ascii=False),
                "outcome": json.dumps([{"action_id": "A1", "direction": "improved", "quote": "不臭了"}], ensure_ascii=False),
                "source_hash": f"h{i}",
                "created_at": "2026-12-10 10:00:00",
            }
            for i in range(12)
        ]
        # First run classifies all 12
        first = process_issue(
            "cat", "STOOL_ODOR", "便便臭", SAMPLE_KNOWLEDGE_ROWS, comments,
            reference_date=date(2026, 12, 12),
        )
        self.assertEqual(len(first["newly_mapped"]), 12)
        self.assertEqual(first["reused_count"], 0)

        # Second run with identical hashes skips all 12
        existing = {m["comment_external_id"]: m for m in first["newly_mapped"]}
        second = process_issue(
            "cat", "STOOL_ODOR", "便便臭", SAMPLE_KNOWLEDGE_ROWS, comments,
            existing_mappings=existing,
            reference_date=date(2026, 12, 12),
        )
        self.assertEqual(len(second["newly_mapped"]), 0)
        self.assertEqual(second["reused_count"], 12)
        self.assertEqual(
            second["overview_window"]["valid_experience_count"],
            first["overview_window"]["valid_experience_count"],
        )


if __name__ == "__main__":
    unittest.main()
