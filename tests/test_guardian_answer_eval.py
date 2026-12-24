"""Unit & route tests for Pet Guardian sidecar quality evaluation & monitoring."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from typing import Any
import unittest

from services import guardian_answer_eval_service as svc

try:
    from flask import Flask
    from api import guardian_eval_api as eval_api

    HAS_APP_DEPS = True
except ImportError:
    HAS_APP_DEPS = False


class _FakeCursor:
    def __init__(self, store: dict[str, Any]):
        self.store = store
        self._one: Any = None
        self._many: list[Any] = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        norm = " ".join(sql.split())
        self._one = None
        self._many = []
        self.rowcount = 0

        if norm.startswith("CREATE TABLE IF NOT EXISTS"):
            return

        if norm.startswith(f"SELECT * FROM {svc.CONVERSATION_TABLE} WHERE id=%s"):
            row = self.store["conversations"].get(str(params[0]))
            self._one = dict(row) if row else None
            return

        if norm.startswith(f"SELECT * FROM {svc.MESSAGE_TABLE} WHERE conversation_id=%s"):
            cid = str(params[0])
            msgs = [dict(m) for m in self.store["messages"] if m["conversation_id"] == cid and m.get("status", "active") == "active"]
            msgs.sort(key=lambda m: (m["created_at"], m["id"]))
            self._many = msgs
            return

        if norm.startswith(f"SELECT * FROM {svc.STATE_TABLE} WHERE conversation_id=%s"):
            row = self.store["states"].get(str(params[0]))
            self._one = dict(row) if row else None
            return

        if norm.startswith(f"SELECT * FROM {svc.PET_TABLE} WHERE id=%s"):
            row = self.store["pets"].get(str(params[0]))
            self._one = dict(row) if row else None
            return

        if norm.startswith(f"SELECT * FROM {svc.GAP_TABLE} WHERE user_message_id IN"):
            ids = {str(x) for x in params}
            self._many = [dict(g) for g in self.store["gaps"].values() if str(g["user_message_id"]) in ids]
            return

        if norm.startswith(f"SELECT assistant_message_id FROM {svc.EVAL_TABLE} WHERE conversation_id=%s"):
            cid = str(params[0])
            self._many = [
                {"assistant_message_id": e["assistant_message_id"]}
                for e in self.store["evals"].values()
                if e["conversation_id"] == cid
            ]
            return

        if norm.startswith(f"SELECT * FROM {svc.EVAL_TABLE} WHERE conversation_id=%s"):
            cid = str(params[0])
            self._many = [dict(e) for e in self.store["evals"].values() if e["conversation_id"] == cid]
            return

        if norm.startswith(f"SELECT id, conversation_id FROM {svc.MESSAGE_TABLE}"):
            since, limit = params[0], int(params[1])
            rows = [
                {"id": m["id"], "conversation_id": m["conversation_id"], "_ts": m["created_at"]}
                for m in self.store["messages"]
                if m["role"] == "assistant" and m.get("status", "active") == "active" and m["created_at"] >= since
            ]
            rows.sort(key=lambda r: r["_ts"], reverse=True)
            self._many = [{"id": r["id"], "conversation_id": r["conversation_id"]} for r in rows[:limit]]
            return

        if norm.startswith(f"SELECT m.id, m.conversation_id FROM {svc.MESSAGE_TABLE} m LEFT JOIN {svc.EVAL_TABLE}"):
            since, limit = params[0], int(params[1])
            done = set(self.store["evals"].keys())
            rows = [
                {"id": m["id"], "conversation_id": m["conversation_id"], "_ts": m["created_at"]}
                for m in self.store["messages"]
                if m["role"] == "assistant"
                and m.get("status", "active") == "active"
                and m["created_at"] >= since
                and m["id"] not in done
            ]
            rows.sort(key=lambda r: r["_ts"], reverse=True)
            self._many = [{"id": r["id"], "conversation_id": r["conversation_id"]} for r in rows[:limit]]
            return

        if norm.startswith(f"INSERT INTO {svc.EVAL_TABLE}"):
            (
                eid, aid, uid_msg, cid, user_id, pet_id, rtype, intent, step, gap_reason,
                overall, k_sc, f_sc, a_sc, primary, tags_json, flags_json, diag, sugg,
                mode, model, pver, msg_ts, eval_ts,
            ) = params
            self.store["evals"][aid] = {
                "id": eid,
                "assistant_message_id": aid,
                "user_message_id": uid_msg,
                "conversation_id": cid,
                "user_id": user_id,
                "pet_id": pet_id,
                "response_type": rtype,
                "intent": intent,
                "current_step": step,
                "knowledge_gap_reason": gap_reason,
                "overall_score": overall,
                "knowledge_score": k_sc,
                "flow_score": f_sc,
                "assembly_score": a_sc,
                "primary_issue_type": primary,
                "issue_tags_json": tags_json,
                "rule_flags_json": flags_json,
                "diagnosis": diag,
                "optimization_suggestion": sugg,
                "eval_mode": mode,
                "eval_model": model,
                "prompt_version": pver,
                "message_created_at": msg_ts,
                "evaluated_at": eval_ts,
            }
            self.rowcount = 1
            return

        if norm.startswith(f"SELECT e.*, c.title AS conv_title"):
            since = params[0] if params else None
            out = []
            for e in self.store["evals"].values():
                if since is not None and e["message_created_at"] < since:
                    continue
                conv = self.store["conversations"].get(e["conversation_id"], {})
                out.append({
                    **e,
                    "conv_title": conv.get("title"),
                    "conv_intent": conv.get("primary_intent"),
                    "conv_last_message_at": conv.get("last_message_at"),
                })
            out.sort(key=lambda r: r["message_created_at"], reverse=True)
            self._many = out
            return

        raise AssertionError(f"Unhandled SQL in fake cursor: {norm}")

    def fetchone(self):
        return self._one

    def fetchall(self):
        return list(self._many)


class _FakeConn:
    def __init__(self, store: dict[str, Any]):
        self.store = store
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return _FakeCursor(self.store)

    def commit(self):
        self.committed = True


def _sample_store():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cid1 = "a" * 32
    cid2 = "b" * 32
    pid1 = "1" * 32
    store = {
        "conversations": {
            cid1: {
                "id": cid1,
                "user_id": "u_1",
                "pet_id": pid1,
                "title": "试吃粮对比咨询",
                "primary_intent": "food_analysis",
                "last_message_at": now,
                "created_at": now,
            },
            cid2: {
                "id": cid2,
                "user_id": "u_2",
                "pet_id": None,
                "title": "日常喂养问答",
                "primary_intent": "knowledge_qa",
                "last_message_at": now,
                "created_at": now,
            },
        },
        "pets": {
            pid1: {
                "id": pid1,
                "name": "奶糖",
                "animal_type": "cat",
                "breed": "布偶猫",
                "age_text": "2岁",
                "food_brand": "卫仕",
                "food_product": "LA40",
            }
        },
        "states": {
            cid1: {
                "conversation_id": cid1,
                "primary_intent": "food_analysis",
                "secondary_intent": "",
                "current_step": "completed",
                "missing_slots_json": "[]",
                "turn_count": 1,
                "followup_count": 0,
            },
            cid2: {
                "conversation_id": cid2,
                "primary_intent": "knowledge_qa",
                "secondary_intent": "",
                "current_step": "knowledge_qa",
                "missing_slots_json": "[]",
                "turn_count": 1,
                "followup_count": 0,
            },
        },
        "messages": [
            {
                "id": "u1" + "0" * 30,
                "conversation_id": cid1,
                "user_id": "u_1",
                "role": "user",
                "content": "密特思鳕鱼猫粮适合我家布偶吗？",
                "response_type": "text",
                "result_json": None,
                "status": "active",
                "created_at": now - timedelta(seconds=2),
            },
            {
                "id": "a1" + "0" * 30,
                "conversation_id": cid1,
                "user_id": "u_1",
                "role": "assistant",
                "content": "这款粮高蛋白低碳水，适合成猫日常喂养，建议按7天过渡法试吃观察便便。",
                "response_type": "result_card",
                "result_json": json.dumps({"intent": "food_analysis", "health_analysis": {"subjects": [{"label": "密特思 鳕鱼猫粮", "formula_id": 10}]}}, ensure_ascii=False),
                "status": "active",
                "created_at": now,
            },
            {
                "id": "u2" + "0" * 30,
                "conversation_id": cid2,
                "user_id": "u_2",
                "role": "user",
                "content": "猫吃了百合花叶子怎么办？",
                "response_type": "text",
                "result_json": None,
                "status": "active",
                "created_at": now - timedelta(seconds=2),
            },
            {
                "id": "a2" + "0" * 30,
                "conversation_id": cid2,
                "user_id": "u_2",
                "role": "assistant",
                "content": "暂无相关资料，建议咨询兽医。",
                "response_type": "text",
                "result_json": json.dumps({"intent": "knowledge_qa", "knowledge_qa": {"status": "no_match", "generation_source": "model_general_advice"}}, ensure_ascii=False),
                "status": "active",
                "created_at": now,
            },
        ],
        "gaps": {
            "u2" + "0" * 30: {
                "user_message_id": "u2" + "0" * 30,
                "reason": "no_match",
                "species": "cat",
                "topics_json": '["中毒"]',
                "outcome": "model_general_advice",
            }
        },
        "evals": {},
    }
    return store, (lambda: _FakeConn(store)), cid1, cid2


class TestGuardianAnswerEvalRules(unittest.TestCase):
    def test_healthy_turn_scores_five(self):
        ev = svc.evaluate_turn_rules(
            user_message={"role": "user", "content": "这款粮怎么样？"},
            assistant_message={
                "role": "assistant",
                "response_type": "result_card",
                "content": "蛋白来源清晰、脂肪适中，适合成猫日常食用。",
                "result_json": json.dumps({"intent": "food_analysis", "health_analysis": {"subjects": [{"label": "某款粮"}]}}),
            },
            history=[],
            state={"primary_intent": "food_analysis", "current_step": "done", "followup_count": 0},
        )
        self.assertEqual(ev["overall_score"], 5)
        self.assertEqual(ev["primary_issue_type"], "none")
        self.assertEqual(ev["rule_flags"], [])

    def test_knowledge_gap_detected(self):
        ev = svc.evaluate_turn_rules(
            user_message={"role": "user", "content": "冷门粮配料分析"},
            assistant_message={
                "role": "assistant",
                "response_type": "text",
                "content": "暂未收录该产品，资料不足。",
                "result_json": json.dumps({"intent": "food_analysis", "analysis_stage": "pending"}),
            },
            history=[],
            knowledge_gap={"reason": "no_match", "outcome": "model_general_advice"},
        )
        self.assertLessEqual(ev["knowledge_score"], 2)
        self.assertEqual(ev["primary_issue_type"], "knowledge_gap")

    def test_flow_gap_repeated_user_and_clarification_loop(self):
        history = [
            {"role": "user", "content": "帮我分析试吃粮"},
            {"role": "assistant", "response_type": "food_select", "content": "请选择粮", "result_json": '{"options":["A"]}'},
            {"role": "user", "content": "帮我分析试吃粮"},
            {"role": "assistant", "response_type": "food_select", "content": "请再选择粮", "result_json": '{"options":["A"]}'},
        ]
        ev = svc.evaluate_turn_rules(
            user_message={"role": "user", "content": "帮我分析试吃粮"},
            assistant_message={"role": "assistant", "response_type": "food_select", "content": "请确认品牌", "result_json": '{"options":["A"]}'},
            history=history,
            state={"followup_count": 3, "missing_slots_json": '["food_name"]'},
        )
        self.assertLessEqual(ev["flow_score"], 2)
        self.assertEqual(ev["primary_issue_type"], "flow_gap")

    def test_assembly_issue_empty_and_leaked_placeholder(self):
        ev_empty = svc.evaluate_turn_rules(
            user_message={"role": "user", "content": "你好"},
            assistant_message={"role": "assistant", "response_type": "text", "content": "", "result_json": "{}"},
            history=[],
        )
        self.assertEqual(ev_empty["assembly_score"], 1)
        self.assertEqual(ev_empty["primary_issue_type"], "assembly_issue")

        ev_leak = svc.evaluate_turn_rules(
            user_message={"role": "user", "content": "你好"},
            assistant_message={"role": "assistant", "response_type": "text", "content": "您好，{{pet_name}} 的方案如下", "result_json": "{}"},
            history=[],
        )
        self.assertEqual(ev_leak["assembly_score"], 1)
        self.assertEqual(ev_leak["primary_issue_type"], "assembly_issue")

    def test_batch_and_single_conversation_with_llm_and_dry_run(self):
        store, factory, cid1, cid2 = _sample_store()

        # Dry run must not persist anything
        dry = svc.evaluate_recent_messages(hours=24, use_llm=False, dry_run=True, conn_factory=factory)
        self.assertEqual(dry["evaluated_count"], 2)
        self.assertEqual(len(store["evals"]), 0)

        # LLM judge returns optimistic 5 on cid2, but high-severity knowledge_gap rule caps it to <= 2!
        def fake_llm(prompt: str, cfg: dict[str, Any]) -> str:
            return json.dumps({
                "knowledge_score": 5,
                "flow_score": 5,
                "assembly_score": 5,
                "overall_score": 5,
                "primary_issue_type": "none",
                "issue_tags": ["模型补充标签"],
                "diagnosis": "模型复核完成",
                "optimization_suggestion": "建议补充急救知识库条目",
            }, ensure_ascii=False)

        persisted = svc.evaluate_recent_messages(
            hours=24, use_llm=True, dry_run=False, conn_factory=factory, llm_caller=fake_llm
        )
        self.assertEqual(persisted["evaluated_count"], 2)
        self.assertEqual(len(store["evals"]), 2)
        cid2_eval = store["evals"]["a2" + "0" * 30]
        self.assertLessEqual(cid2_eval["knowledge_score"], 2)
        self.assertEqual(cid2_eval["primary_issue_type"], "knowledge_gap")
        self.assertEqual(cid2_eval["eval_mode"], "rules_plus_llm")

        # Second incremental run skips already evaluated turns
        second = svc.evaluate_recent_messages(hours=24, use_llm=False, conn_factory=factory)
        self.assertEqual(second["evaluated_count"], 0)

        # Listing sorts low-score conversation first
        listed = svc.list_eval_conversations(conn_factory=factory)
        self.assertEqual(listed["total"], 2)
        self.assertEqual(listed["items"][0]["conversation_id"], cid2)
        self.assertEqual(listed["summary"]["low_score_conversations"], 1)

        # Detail replay
        detail = svc.get_conversation_eval_detail(cid2, conn_factory=factory)
        self.assertEqual(len(detail["turns"]), 2)
        self.assertIsNotNone(detail["turns"][0].get("knowledge_gap"))
        self.assertIsNotNone(detail["turns"][1].get("evaluation"))


@unittest.skipUnless(HAS_APP_DEPS, "Flask not installed in local python")
class TestGuardianEvalAdminRoutes(unittest.TestCase):
    def test_admin_routes_auth_and_flow(self):
        store, factory, cid1, cid2 = _sample_store()
        orig_connect = svc._connect
        old_token = os.environ.get("MINIPROGRAM_ADMIN_TOKEN")
        svc._connect = factory
        svc._schema_ready = False
        os.environ["MINIPROGRAM_ADMIN_TOKEN"] = "eval-admin-secret"
        try:
            app = Flask(__name__)
            app.config.update(TESTING=True, SECRET_KEY="test-only")
            app.register_blueprint(eval_api.guardian_eval_api)
            client = app.test_client()

            # Unauthenticated -> 401
            self.assertEqual(client.get("/api/admin/guardian-evals/conversations").status_code, 401)
            self.assertEqual(client.post("/api/admin/guardian-evals/run", json={}).status_code, 401)

            headers = {"X-Admin-Token": "eval-admin-secret"}
            r_run = client.post("/api/admin/guardian-evals/run", headers=headers, json={"hours": 24, "use_llm": False})
            self.assertEqual(r_run.status_code, 200)
            self.assertEqual(r_run.get_json()["evaluated_count"], 2)

            r_list = client.get("/api/admin/guardian-evals/conversations?max_score=3", headers=headers)
            self.assertEqual(r_list.status_code, 200)
            self.assertEqual(r_list.get_json()["total"], 1)
            self.assertEqual(r_list.get_json()["items"][0]["conversation_id"], cid2)

            r_detail = client.get(f"/api/admin/guardian-evals/conversations/{cid2}", headers=headers)
            self.assertEqual(r_detail.status_code, 200)
            self.assertEqual(len(r_detail.get_json()["turns"]), 2)

            r_one = client.post(
                f"/api/admin/guardian-evals/conversations/{cid1}/evaluate",
                headers=headers,
                json={"use_llm": False, "force": True},
            )
            self.assertEqual(r_one.status_code, 200)
            self.assertEqual(r_one.get_json()["evaluated_count"], 1)
        finally:
            svc._connect = orig_connect
            if old_token is None:
                os.environ.pop("MINIPROGRAM_ADMIN_TOKEN", None)
            else:
                os.environ["MINIPROGRAM_ADMIN_TOKEN"] = old_token


if __name__ == "__main__":
    unittest.main()
