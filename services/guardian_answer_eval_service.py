"""Zero-intrusion sidecar evaluation & monitoring for Pet Guardian chat replies.

Reads persisted conversation history (`miniprogram_chat_conversation`,
`miniprogram_chat_message`, `miniprogram_chat_state`, `miniprogram_chat_knowledge_gap`)
and evaluates assistant replies across three operational dimensions:
  1. knowledge_gap  (知识盲区)
  2. flow_gap       (流程盲区)
  3. assembly_issue (内容组装问题)

Layer 1 runs deterministic zero-cost rules; Layer 2 optionally invokes a Qwen judge
model (`QWEN_EVAL_MODEL`, default `qwen-plus`) for semantic diagnosis and optimization
suggestions. Never mutates chat reply tables or blocks user responses.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
import threading
from typing import Any, Callable
import uuid

EVAL_TABLE = "miniprogram_chat_eval"
CONVERSATION_TABLE = "miniprogram_chat_conversation"
MESSAGE_TABLE = "miniprogram_chat_message"
STATE_TABLE = "miniprogram_chat_state"
GAP_TABLE = "miniprogram_chat_knowledge_gap"
PET_TABLE = "miniprogram_cat_profile"

EVAL_PROMPT_VERSION = "guardian-eval-v1"

ISSUE_TYPES = ("none", "knowledge_gap", "flow_gap", "assembly_issue")
ISSUE_TYPE_LABELS = {
    "none": "正常",
    "knowledge_gap": "知识盲区",
    "flow_gap": "流程盲区",
    "assembly_issue": "内容组装问题",
}

_FALLBACK_KNOWLEDGE_PHRASES = (
    "暂无相关资料",
    "资料不足",
    "未收录",
    "暂未收录",
    "暂时无法判断",
    "暂未查到",
    "缺少足够",
    "无法给出可靠",
    "知识库暂无",
)

_LEAKED_TOKEN_RE = re.compile(r"(\{\{.*?\}\}|Traceback \(most recent|NoneType|\bundefined\b|\bNaN\b)")
_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_CN_TZ = timezone(timedelta(hours=8))

_schema_lock = threading.Lock()
_schema_ready = False
logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _connect():
    import pymysql
    from pymysql.cursors import DictCursor
    from app_config import get_mysql_config

    return pymysql.connect(**get_mysql_config(), cursorclass=DictCursor, autocommit=False)


def _json_loads(raw: Any, default: Any):
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return default


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _iso_cn(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=timezone.utc).astimezone(_CN_TZ) if value.tzinfo is None else value.astimezone(_CN_TZ)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)


def _clamp_score(value: Any, default: int = 5) -> int:
    try:
        parsed = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(1, min(5, parsed))


def _normalize_text(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).strip().lower()


def _extract_quality_flags(result: dict[str, Any]) -> list[str]:
    flags: list[str] = []
    if not isinstance(result, dict):
        return flags
    for item in result.get("quality_flags") or []:
        if item:
            flags.append(str(item))
    health = result.get("health_analysis")
    if isinstance(health, dict):
        for subj in health.get("subjects") or []:
            if isinstance(subj, dict):
                for item in subj.get("quality_flags") or []:
                    if item:
                        flags.append(str(item))
    return list(dict.fromkeys(flags))


def _compact_result_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Produce a compact, token-efficient summary of result_json for rule & LLM eval."""
    if not isinstance(result, dict):
        return {}
    summary: dict[str, Any] = {}
    for key in ("intent", "status", "analysis_stage", "subject_role", "turn_no", "sequence_no"):
        if result.get(key) is not None:
            summary[key] = result.get(key)
    qflags = _extract_quality_flags(result)
    if qflags:
        summary["quality_flags"] = qflags[:10]
    kqa = result.get("knowledge_qa")
    if isinstance(kqa, dict):
        summary["knowledge_qa"] = {
            k: kqa.get(k) for k in ("status", "generation_source", "species", "topics") if kqa.get(k) is not None
        }
    ctx = result.get("context_answer")
    if isinstance(ctx, dict):
        summary["context_questions"] = (ctx.get("questions") or [])[:4]
    health = result.get("health_analysis")
    if isinstance(health, dict):
        subjs = health.get("subjects") or []
        summary["subjects"] = [
            {
                "label": s.get("label"),
                "result_stage": s.get("result_stage"),
                "formula_id": s.get("formula_id"),
            }
            for s in subjs[:4]
            if isinstance(s, dict)
        ]
    for list_key in ("options", "choices", "candidates", "products", "cards", "questions"):
        val = result.get(list_key)
        if isinstance(val, list):
            summary[f"{list_key}_count"] = len(val)
    summary["top_keys"] = sorted(list(result.keys()))[:20]
    return summary


def evaluate_turn_rules(
    *,
    user_message: dict[str, Any] | None,
    assistant_message: dict[str, Any],
    history: list[dict[str, Any]],
    state: dict[str, Any] | None = None,
    knowledge_gap: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Layer 1: Deterministic rule-based evaluation across the 3 operational dimensions."""
    content = str(assistant_message.get("content") or "").strip()
    response_type = str(assistant_message.get("response_type") or "text").strip()
    result = _json_loads(assistant_message.get("result_json"), {})
    if not isinstance(result, dict):
        result = {}
    state = state or {}
    missing_slots = _json_loads(state.get("missing_slots_json"), [])
    if not isinstance(missing_slots, list):
        missing_slots = []

    flags: list[dict[str, str]] = []
    tags: list[str] = []
    k_score = 5
    f_score = 5
    a_score = 5

    def add_flag(dimension: str, code: str, severity: str, tag: str, detail: str, cap: int):
        nonlocal k_score, f_score, a_score
        flags.append({"dimension": dimension, "code": code, "severity": severity, "detail": detail})
        if tag not in tags:
            tags.append(tag)
        if dimension == "knowledge_gap":
            k_score = min(k_score, cap)
        elif dimension == "flow_gap":
            f_score = min(f_score, cap)
        elif dimension == "assembly_issue":
            a_score = min(a_score, cap)

    # ── 1. Knowledge Gap Rules ──
    gap_reason = ""
    if isinstance(knowledge_gap, dict) and knowledge_gap.get("reason"):
        gap_reason = str(knowledge_gap.get("reason") or "")
        outcome = str(knowledge_gap.get("outcome") or "")
        cap = 1 if outcome == "model_unavailable" else 2
        add_flag(
            "knowledge_gap",
            "knowledge_gap_logged",
            "high",
            f"知识缺口:{gap_reason}",
            f"命中 knowledge_gap（reason={gap_reason}, outcome={outcome or '-'}）",
            cap,
        )

    kqa = result.get("knowledge_qa") if isinstance(result.get("knowledge_qa"), dict) else {}
    if not gap_reason and kqa.get("status") in ("no_match", "insufficient_evidence", "scope_limited"):
        gap_reason = str(kqa.get("status"))
        add_flag(
            "knowledge_gap",
            "knowledge_qa_gap",
            "high",
            f"知识检索不足:{gap_reason}",
            f"knowledge_qa 状态为 {gap_reason}",
            2,
        )

    if result.get("analysis_stage") == "pending":
        add_flag(
            "knowledge_gap",
            "analysis_stage_pending",
            "medium",
            "产品分析待补充/未就绪",
            "result.analysis_stage 为 pending，可能缺少标准配方或画像数据",
            3,
        )

    qflags = _extract_quality_flags(result)
    if qflags:
        add_flag(
            "knowledge_gap",
            "quality_flags_present",
            "medium",
            "存在质量标记",
            f"检测到 quality_flags: {', '.join(qflags[:5])}",
            3,
        )

    matched_fallback = [p for p in _FALLBACK_KNOWLEDGE_PHRASES if p in content]
    if matched_fallback:
        add_flag(
            "knowledge_gap",
            "fallback_phrase",
            "medium",
            "回复提示资料不足",
            f"回复命中兜底措辞：{'/'.join(matched_fallback[:3])}",
            3,
        )

    # ── 2. Flow / Routing Gap Rules ──
    prior_users = [m for m in history if m.get("role") == "user"]
    prior_assistants = [m for m in history if m.get("role") == "assistant"]
    cur_user_text = _normalize_text((user_message or {}).get("content"))
    if cur_user_text and len(cur_user_text) >= 4 and prior_users:
        prev_user_text = _normalize_text(prior_users[-1].get("content"))
        if prev_user_text and cur_user_text == prev_user_text:
            add_flag(
                "flow_gap",
                "repeated_user_query",
                "high",
                "用户重复同一提问",
                "用户连续两轮发送相同问题，疑似上一轮未解决或流程卡住",
                2,
            )

    # Consecutive selection/clarification loop detection
    clarify_types = {"single_select", "food_select"}
    is_clarify = response_type in clarify_types or result.get("status") == "subject_details_needed"
    if is_clarify:
        streak = 1
        for prev in reversed(prior_assistants[-4:]):
            prev_res = _json_loads(prev.get("result_json"), {})
            if prev.get("response_type") in clarify_types or (isinstance(prev_res, dict) and prev_res.get("status") == "subject_details_needed"):
                streak += 1
            else:
                break
        if streak >= 3:
            add_flag(
                "flow_gap",
                "clarification_loop",
                "high",
                "连续多轮反问卡流程",
                f"已连续 {streak} 轮停留在选品/反问步骤，尚未给出有效结论",
                2,
            )

    followup_count = int(state.get("followup_count") or 0)
    if followup_count >= 3 and missing_slots:
        add_flag(
            "flow_gap",
            "missing_slots_stalled",
            "medium",
            "槽位长期缺失",
            f"追问轮次={followup_count}，仍缺少槽位：{', '.join(str(x) for x in missing_slots[:4])}",
            3,
        )

    if response_type in clarify_types:
        has_options = any(
            bool(result.get(k))
            for k in ("options", "choices", "candidates", "foods", "items", "products", "questions", "slots")
        )
        if not has_options and not content:
            add_flag(
                "flow_gap",
                "empty_select_options",
                "high",
                "选择交互缺少候选项",
                f"response_type={response_type} 但未返回可选项与引导文案",
                2,
            )

    # ── 3. Content Assembly Rules ──
    has_structured_body = bool(result) and any(
        k not in ("intent", "status", "turn_no", "sequence_no", "slots") for k in result.keys()
    )
    if not content and not has_structured_body:
        add_flag(
            "assembly_issue",
            "empty_reply",
            "high",
            "回复内容为空",
            "assistant 回复正文和结构化卡片内容均为空",
            1,
        )

    if content and _LEAKED_TOKEN_RE.search(content):
        add_flag(
            "assembly_issue",
            "leaked_template_token",
            "high",
            "正文泄露占位符或异常字样",
            "回复正文中出现模板占位符或程序异常关键字",
            1,
        )

    if response_type == "text" and len(content) > 260:
        add_flag(
            "assembly_issue",
            "overlong_text",
            "low",
            "正文偏长",
            f"纯文本回复长度 {len(content)} 字（高于 220 字简洁基线）",
            4 if len(content) <= 360 else 3,
        )

    if response_type == "result_card" and not has_structured_body:
        add_flag(
            "assembly_issue",
            "card_missing_payload",
            "high",
            "结果卡片数据缺失",
            "response_type=result_card 但 result_json 缺少核心结构化卡片字段",
            2,
        )

    overall = min(k_score, f_score, a_score)
    # Pick primary issue dimension by lowest score
    dim_scores = [
        ("knowledge_gap", k_score),
        ("flow_gap", f_score),
        ("assembly_issue", a_score),
    ]
    worst_dim, worst_score = min(dim_scores, key=lambda pair: pair[1])
    primary_issue = worst_dim if worst_score <= 3 else "none"

    if flags:
        diagnosis = "；".join(f["detail"] for f in flags[:3])
        suggestion = _default_suggestion(primary_issue, flags)
    else:
        diagnosis = "规则初检未发现明显知识缺口、流程卡顿或内容组装异常。"
        suggestion = "当前回答表现正常，可结合业务抽检确认细节表达。"

    return {
        "overall_score": overall,
        "knowledge_score": k_score,
        "flow_score": f_score,
        "assembly_score": a_score,
        "primary_issue_type": primary_issue,
        "issue_tags": tags[:8],
        "rule_flags": flags,
        "diagnosis": diagnosis,
        "optimization_suggestion": suggestion,
        "knowledge_gap_reason": gap_reason,
        "intent": str(result.get("intent") or state.get("primary_intent") or ""),
        "current_step": str(state.get("current_step") or result.get("status") or ""),
    }


def _default_suggestion(primary_issue: str, flags: list[dict[str, str]]) -> str:
    codes = {f["code"] for f in flags}
    if "knowledge_gap_logged" in codes or "knowledge_qa_gap" in codes:
        return "建议核查对应问题主题或试吃粮配方，补充知识库条目与标准产品映射。"
    if "analysis_stage_pending" in codes or "quality_flags_present" in codes:
        return "建议检查该产品的标准配方/画像入库状态，确保试吃会主推粮已完整建档。"
    if "clarification_loop" in codes or "repeated_user_query" in codes:
        return "建议复盘状态机意图路由与槽位继承逻辑，减少连续反问并直接给出阶段性结论。"
    if "empty_reply" in codes or "card_missing_payload" in codes or "leaked_template_token" in codes:
        return "建议排查回复组装模板与卡片序列化边界，补充异常兜底渲染。"
    if primary_issue == "knowledge_gap":
        return "建议针对该问答补齐知识库或产品营养依据。"
    if primary_issue == "flow_gap":
        return "建议优化意图识别与多轮上下文衔接。"
    if primary_issue == "assembly_issue":
        return "建议精简正文并核对结构化卡片字段展示。"
    return "可按需抽检微调。"


def _parse_json_object(raw: str) -> dict[str, Any]:
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    match = re.search(r"\{.*\}", text, flags=re.S)
    if match:
        parsed = json.loads(match.group(0))
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("模型未返回合法 JSON 评估结果")


def evaluate_turn_llm(
    *,
    user_message: dict[str, Any] | None,
    assistant_message: dict[str, Any],
    history: list[dict[str, Any]],
    state: dict[str, Any] | None,
    pet_profile: dict[str, Any] | None,
    rule_eval: dict[str, Any],
    llm_caller: Callable[[str, dict[str, Any]], str] | None = None,
) -> tuple[dict[str, Any], str]:
    """Layer 2: Semantic LLM-as-a-Judge evaluation merged conservatively with Layer 1 rules."""
    model_name = (os.getenv("QWEN_EVAL_MODEL") or "qwen-plus").strip()
    if llm_caller is None:
        from app_config import get_qwen_config

        cfg = get_qwen_config({"model": model_name})
        if not cfg.get("api_key"):
            raise RuntimeError("未配置评估模型 API Key")
    else:
        cfg = {"model": model_name}

    recent_turns = []
    for msg in history[-6:]:
        recent_turns.append({
            "role": msg.get("role"),
            "response_type": msg.get("response_type"),
            "content": str(msg.get("content") or "")[:300],
        })

    result_obj = _json_loads(assistant_message.get("result_json"), {})
    context_payload = {
        "pet_profile": {
            k: pet_profile.get(k)
            for k in ("name", "animal_type", "breed", "age_text", "weight_kg", "neutered", "food_brand", "food_product")
            if isinstance(pet_profile, dict) and pet_profile.get(k) not in (None, "")
        },
        "recent_history": recent_turns,
        "current_user_message": str((user_message or {}).get("content") or "")[:600],
        "assistant_reply": {
            "response_type": assistant_message.get("response_type"),
            "content": str(assistant_message.get("content") or "")[:1200],
            "result_summary": _compact_result_summary(result_obj if isinstance(result_obj, dict) else {}),
        },
        "conversation_state": {
            "primary_intent": (state or {}).get("primary_intent"),
            "current_step": (state or {}).get("current_step"),
            "missing_slots": _json_loads((state or {}).get("missing_slots_json"), []),
            "turn_count": (state or {}).get("turn_count"),
            "followup_count": (state or {}).get("followup_count"),
        },
        "rule_flags": rule_eval.get("rule_flags") or [],
    }

    prompt = (
        "你是宠析（宠物营养与养宠AI管家）的高级质检评估专家。请基于下方真实对话轮次、宠物档案、状态机信息和规则初检信号，"
        "从以下 3 个维度严格打分（1~5 整数，5=优秀无瑕疵，4=基本满意有小瑕疵，3=一般有明显短板，2=较差影响体验，1=严重失败）：\n"
        "1. knowledge_score（知识盲区）：是否准确基于专业营养/产品/健康知识回答，有无知识缺口、未收录试吃粮、泛泛而谈或缺乏依据。\n"
        "2. flow_score（流程盲区）：是否正确理解用户意图与多轮上下文，有无错误路由、无意义连续反问、卡死或答非所问。\n"
        "3. assembly_score（内容组装质量）：正文与卡片结构是否清晰完整、简洁可读（不堆砌重复、不泄露占位符、追问建议自然贴切）。\n"
        "只返回严格 JSON 对象，字段必须完整：\n"
        '{"knowledge_score":5,"flow_score":5,"assembly_score":5,"overall_score":5,'
        '"primary_issue_type":"none|knowledge_gap|flow_gap|assembly_issue",'
        '"issue_tags":["简短问题标签"],"diagnosis":"一句话定位问题根因（<=120字）",'
        '"optimization_suggestion":"具体可执行优化建议（<=120字）"}\n'
        "如果三项都 >=4 分，primary_issue_type 应为 none。\n"
        "待评估数据：\n"
        + _json_dumps(context_payload)
    )

    if llm_caller is not None:
        raw_reply = llm_caller(prompt, cfg)
    else:
        from openai import OpenAI

        client = OpenAI(api_key=cfg["api_key"], base_url=cfg["base_url"], timeout=30.0)
        resp = client.chat.completions.create(
            model=cfg["model"],
            messages=[{"role": "user", "content": prompt}],
            temperature=0,
            max_tokens=450,
        )
        raw_reply = resp.choices[0].message.content or ""

    parsed = _parse_json_object(raw_reply)

    # Conservative merge: high-severity rule flags cap the corresponding dimension score
    k_score = _clamp_score(parsed.get("knowledge_score"), rule_eval["knowledge_score"])
    f_score = _clamp_score(parsed.get("flow_score"), rule_eval["flow_score"])
    a_score = _clamp_score(parsed.get("assembly_score"), rule_eval["assembly_score"])
    for flag in rule_eval.get("rule_flags") or []:
        if flag.get("severity") == "high":
            if flag["dimension"] == "knowledge_gap":
                k_score = min(k_score, rule_eval["knowledge_score"])
            elif flag["dimension"] == "flow_gap":
                f_score = min(f_score, rule_eval["flow_score"])
            elif flag["dimension"] == "assembly_issue":
                a_score = min(a_score, rule_eval["assembly_score"])

    llm_overall = _clamp_score(parsed.get("overall_score"), min(k_score, f_score, a_score))
    overall = min(llm_overall, min(k_score, f_score, a_score) + 1)
    if min(k_score, f_score, a_score) <= 2:
        overall = min(overall, 2)

    primary = str(parsed.get("primary_issue_type") or "").strip()
    if primary not in ISSUE_TYPES:
        dim_scores = [("knowledge_gap", k_score), ("flow_gap", f_score), ("assembly_issue", a_score)]
        worst_dim, worst_score = min(dim_scores, key=lambda pair: pair[1])
        primary = worst_dim if worst_score <= 3 else "none"
    if min(k_score, f_score, a_score) <= 3 and primary == "none":
        dim_scores = [("knowledge_gap", k_score), ("flow_gap", f_score), ("assembly_issue", a_score)]
        primary = min(dim_scores, key=lambda pair: pair[1])[0]

    llm_tags = [str(t).strip()[:32] for t in (parsed.get("issue_tags") or []) if str(t).strip()]
    merged_tags = list(dict.fromkeys([*(rule_eval.get("issue_tags") or []), *llm_tags]))[:8]

    merged = {
        **rule_eval,
        "overall_score": overall,
        "knowledge_score": k_score,
        "flow_score": f_score,
        "assembly_score": a_score,
        "primary_issue_type": primary,
        "issue_tags": merged_tags,
        "diagnosis": str(parsed.get("diagnosis") or rule_eval["diagnosis"]).strip()[:500],
        "optimization_suggestion": str(
            parsed.get("optimization_suggestion") or rule_eval["optimization_suggestion"]
        ).strip()[:500],
    }
    return merged, cfg["model"]


def init_eval_tables(*, conn_factory: Callable[[], Any] | None = None, force: bool = False) -> None:
    global _schema_ready
    if _schema_ready and not force and conn_factory is None:
        return
    connect = conn_factory or _connect
    with _schema_lock:
        if _schema_ready and not force and conn_factory is None:
            return
        with connect() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {EVAL_TABLE} (
                        id CHAR(32) NOT NULL,
                        assistant_message_id CHAR(32) NOT NULL,
                        user_message_id CHAR(32) NULL,
                        conversation_id CHAR(32) NOT NULL,
                        user_id VARCHAR(128) NOT NULL,
                        pet_id CHAR(32) NULL,
                        response_type VARCHAR(32) NOT NULL DEFAULT '',
                        intent VARCHAR(64) NOT NULL DEFAULT '',
                        current_step VARCHAR(64) NOT NULL DEFAULT '',
                        knowledge_gap_reason VARCHAR(64) NOT NULL DEFAULT '',
                        overall_score TINYINT NOT NULL,
                        knowledge_score TINYINT NOT NULL,
                        flow_score TINYINT NOT NULL,
                        assembly_score TINYINT NOT NULL,
                        primary_issue_type VARCHAR(32) NOT NULL DEFAULT 'none',
                        issue_tags_json TEXT NULL,
                        rule_flags_json TEXT NULL,
                        diagnosis VARCHAR(512) NOT NULL DEFAULT '',
                        optimization_suggestion VARCHAR(512) NOT NULL DEFAULT '',
                        eval_mode VARCHAR(24) NOT NULL DEFAULT 'rules_only',
                        eval_model VARCHAR(64) NOT NULL DEFAULT '',
                        prompt_version VARCHAR(32) NOT NULL DEFAULT '',
                        message_created_at DATETIME NOT NULL,
                        evaluated_at DATETIME NOT NULL,
                        PRIMARY KEY (id),
                        UNIQUE KEY uq_chat_eval_assistant_msg (assistant_message_id),
                        KEY idx_chat_eval_conv (conversation_id, message_created_at),
                        KEY idx_chat_eval_issue_score (primary_issue_type, overall_score, message_created_at),
                        KEY idx_chat_eval_created (message_created_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                    """
                )
            conn.commit()
        if conn_factory is None:
            _schema_ready = True


def _format_eval_row(row: dict[str, Any]) -> dict[str, Any]:
    issue_type = str(row.get("primary_issue_type") or "none")
    return {
        "id": row.get("id"),
        "assistant_message_id": row.get("assistant_message_id"),
        "user_message_id": row.get("user_message_id"),
        "conversation_id": row.get("conversation_id"),
        "response_type": row.get("response_type") or "",
        "intent": row.get("intent") or "",
        "current_step": row.get("current_step") or "",
        "knowledge_gap_reason": row.get("knowledge_gap_reason") or "",
        "overall_score": int(row.get("overall_score") or 0),
        "knowledge_score": int(row.get("knowledge_score") or 0),
        "flow_score": int(row.get("flow_score") or 0),
        "assembly_score": int(row.get("assembly_score") or 0),
        "primary_issue_type": issue_type,
        "primary_issue_label": ISSUE_TYPE_LABELS.get(issue_type, issue_type),
        "issue_tags": _json_loads(row.get("issue_tags_json"), []),
        "rule_flags": _json_loads(row.get("rule_flags_json"), []),
        "diagnosis": row.get("diagnosis") or "",
        "optimization_suggestion": row.get("optimization_suggestion") or "",
        "eval_mode": row.get("eval_mode") or "rules_only",
        "eval_model": row.get("eval_model") or "",
        "message_created_at": _iso_cn(row.get("message_created_at")),
        "evaluated_at": _iso_cn(row.get("evaluated_at")),
    }


def _load_conversation_bundle(cursor, conversation_id: str) -> dict[str, Any] | None:
    cursor.execute(f"SELECT * FROM {CONVERSATION_TABLE} WHERE id=%s LIMIT 1", (conversation_id,))
    conv = cursor.fetchone()
    if not conv:
        return None
    cursor.execute(
        f"SELECT * FROM {MESSAGE_TABLE} WHERE conversation_id=%s AND status='active' "
        "ORDER BY created_at ASC, CASE WHEN role='user' THEN 0 ELSE 1 END, id ASC",
        (conversation_id,),
    )
    messages = list(cursor.fetchall() or [])
    cursor.execute(f"SELECT * FROM {STATE_TABLE} WHERE conversation_id=%s LIMIT 1", (conversation_id,))
    state = cursor.fetchone() or {}

    pet = {}
    if conv.get("pet_id"):
        cursor.execute(f"SELECT * FROM {PET_TABLE} WHERE id=%s LIMIT 1", (conv["pet_id"],))
        pet = cursor.fetchone() or {}

    user_msg_ids = [m["id"] for m in messages if m.get("role") == "user"]
    gaps_by_user_msg: dict[str, dict[str, Any]] = {}
    if user_msg_ids:
        placeholders = ",".join(["%s"] * len(user_msg_ids))
        cursor.execute(
            f"SELECT * FROM {GAP_TABLE} WHERE user_message_id IN ({placeholders})",
            tuple(user_msg_ids),
        )
        for row in cursor.fetchall() or []:
            gaps_by_user_msg[str(row["user_message_id"])] = row

    return {
        "conversation": conv,
        "messages": messages,
        "state": state,
        "pet": pet,
        "gaps_by_user_msg": gaps_by_user_msg,
    }


def _evaluate_bundle_turns(
    bundle: dict[str, Any],
    *,
    target_assistant_ids: set[str] | None = None,
    use_llm: bool = True,
    llm_caller: Callable[[str, dict[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    conv = bundle["conversation"]
    messages = bundle["messages"]
    state = bundle["state"]
    pet = bundle["pet"]
    gaps = bundle["gaps_by_user_msg"]

    results: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    last_user_msg: dict[str, Any] | None = None

    for msg in messages:
        role = msg.get("role")
        if role == "user":
            last_user_msg = msg
            history.append(msg)
            continue
        if role != "assistant":
            history.append(msg)
            continue

        aid = str(msg["id"])
        if target_assistant_ids is None or aid in target_assistant_ids:
            uid_msg = str(last_user_msg["id"]) if last_user_msg else None
            gap_row = gaps.get(uid_msg) if uid_msg else None
            prior_history = history[:-1] if (history and last_user_msg is not None and history[-1] is last_user_msg) else history
            rule_eval = evaluate_turn_rules(
                user_message=last_user_msg,
                assistant_message=msg,
                history=prior_history,
                state=state,
                knowledge_gap=gap_row,
            )
            eval_mode = "rules_only"
            eval_model = ""
            final_eval = rule_eval
            if use_llm:
                try:
                    final_eval, eval_model = evaluate_turn_llm(
                        user_message=last_user_msg,
                        assistant_message=msg,
                        history=prior_history,
                        state=state,
                        pet_profile=pet,
                        rule_eval=rule_eval,
                        llm_caller=llm_caller,
                    )
                    eval_mode = "rules_plus_llm"
                except Exception as exc:
                    logger.warning("Guardian LLM eval fallback to rules for msg=%s: %s", aid, exc)

            results.append({
                "id": uuid.uuid4().hex,
                "assistant_message_id": aid,
                "user_message_id": uid_msg,
                "conversation_id": conv["id"],
                "user_id": conv["user_id"],
                "pet_id": conv.get("pet_id"),
                "response_type": str(msg.get("response_type") or ""),
                "intent": final_eval["intent"][:64],
                "current_step": final_eval["current_step"][:64],
                "knowledge_gap_reason": final_eval["knowledge_gap_reason"][:64],
                "overall_score": int(final_eval["overall_score"]),
                "knowledge_score": int(final_eval["knowledge_score"]),
                "flow_score": int(final_eval["flow_score"]),
                "assembly_score": int(final_eval["assembly_score"]),
                "primary_issue_type": final_eval["primary_issue_type"],
                "issue_tags_json": _json_dumps(final_eval["issue_tags"]),
                "rule_flags_json": _json_dumps(final_eval["rule_flags"]),
                "diagnosis": final_eval["diagnosis"][:500],
                "optimization_suggestion": final_eval["optimization_suggestion"][:500],
                "eval_mode": eval_mode,
                "eval_model": eval_model[:64],
                "prompt_version": EVAL_PROMPT_VERSION,
                "message_created_at": msg.get("created_at") or _utc_now(),
                "evaluated_at": _utc_now(),
            })
        history.append(msg)
    return results


def _persist_evals(cursor, records: list[dict[str, Any]]) -> int:
    saved = 0
    for rec in records:
        cursor.execute(
            f"""
            INSERT INTO {EVAL_TABLE} (
                id, assistant_message_id, user_message_id, conversation_id, user_id, pet_id,
                response_type, intent, current_step, knowledge_gap_reason,
                overall_score, knowledge_score, flow_score, assembly_score,
                primary_issue_type, issue_tags_json, rule_flags_json,
                diagnosis, optimization_suggestion, eval_mode, eval_model, prompt_version,
                message_created_at, evaluated_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s
            )
            ON DUPLICATE KEY UPDATE
                response_type=VALUES(response_type),
                intent=VALUES(intent),
                current_step=VALUES(current_step),
                knowledge_gap_reason=VALUES(knowledge_gap_reason),
                overall_score=VALUES(overall_score),
                knowledge_score=VALUES(knowledge_score),
                flow_score=VALUES(flow_score),
                assembly_score=VALUES(assembly_score),
                primary_issue_type=VALUES(primary_issue_type),
                issue_tags_json=VALUES(issue_tags_json),
                rule_flags_json=VALUES(rule_flags_json),
                diagnosis=VALUES(diagnosis),
                optimization_suggestion=VALUES(optimization_suggestion),
                eval_mode=VALUES(eval_mode),
                eval_model=VALUES(eval_model),
                prompt_version=VALUES(prompt_version),
                evaluated_at=VALUES(evaluated_at)
            """,
            (
                rec["id"], rec["assistant_message_id"], rec["user_message_id"], rec["conversation_id"],
                rec["user_id"], rec["pet_id"], rec["response_type"], rec["intent"], rec["current_step"],
                rec["knowledge_gap_reason"], rec["overall_score"], rec["knowledge_score"],
                rec["flow_score"], rec["assembly_score"], rec["primary_issue_type"],
                rec["issue_tags_json"], rec["rule_flags_json"], rec["diagnosis"],
                rec["optimization_suggestion"], rec["eval_mode"], rec["eval_model"],
                rec["prompt_version"], rec["message_created_at"], rec["evaluated_at"],
            ),
        )
        saved += 1
    return saved


def evaluate_conversation(
    conversation_id: str,
    *,
    use_llm: bool = True,
    force: bool = False,
    dry_run: bool = False,
    conn_factory: Callable[[], Any] | None = None,
    llm_caller: Callable[[str, dict[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Evaluate all (or unevaluated) assistant replies in a single conversation."""
    cid = str(conversation_id or "").strip()
    if not _ID_RE.fullmatch(cid):
        raise ValueError("conversation_id 格式不正确")
    if not dry_run:
        init_eval_tables(conn_factory=conn_factory)
    connect = conn_factory or _connect
    with connect() as conn:
        with conn.cursor() as cursor:
            bundle = _load_conversation_bundle(cursor, cid)
            if not bundle:
                raise LookupError("会话不存在")
            existing_ids: set[str] = set()
            if not force and not dry_run:
                cursor.execute(
                    f"SELECT assistant_message_id FROM {EVAL_TABLE} WHERE conversation_id=%s",
                    (cid,),
                )
                existing_ids = {str(r["assistant_message_id"]) for r in (cursor.fetchall() or [])}
            all_assistant_ids = [str(m["id"]) for m in bundle["messages"] if m.get("role") == "assistant"]
            target_ids = {mid for mid in all_assistant_ids if force or mid not in existing_ids}
            records = (
                _evaluate_bundle_turns(
                    bundle,
                    target_assistant_ids=target_ids,
                    use_llm=use_llm,
                    llm_caller=llm_caller,
                )
                if target_ids
                else []
            )
            if not dry_run and records:
                _persist_evals(cursor, records)
                conn.commit()
    return {
        "ok": True,
        "conversation_id": cid,
        "dry_run": dry_run,
        "evaluated_count": len(records),
        "skipped_count": len(all_assistant_ids) - len(target_ids),
        "items": [_format_eval_row(r) for r in records],
    }


def evaluate_recent_messages(
    *,
    hours: int = 24,
    limit: int = 100,
    use_llm: bool = True,
    force: bool = False,
    dry_run: bool = False,
    conn_factory: Callable[[], Any] | None = None,
    llm_caller: Callable[[str, dict[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Incrementally evaluate recent assistant replies across conversations."""
    hours = max(1, min(720, int(hours)))
    limit = max(1, min(500, int(limit)))
    if not dry_run:
        init_eval_tables(conn_factory=conn_factory)
    connect = conn_factory or _connect
    since = _utc_now() - timedelta(hours=hours)

    with connect() as conn:
        with conn.cursor() as cursor:
            if force or dry_run:
                cursor.execute(
                    f"""
                    SELECT id, conversation_id FROM {MESSAGE_TABLE}
                    WHERE role='assistant' AND status='active' AND created_at >= %s
                    ORDER BY created_at DESC LIMIT %s
                    """,
                    (since, limit),
                )
            else:
                cursor.execute(
                    f"""
                    SELECT m.id, m.conversation_id FROM {MESSAGE_TABLE} m
                    LEFT JOIN {EVAL_TABLE} e ON e.assistant_message_id = m.id
                    WHERE m.role='assistant' AND m.status='active'
                      AND m.created_at >= %s AND e.assistant_message_id IS NULL
                    ORDER BY m.created_at DESC LIMIT %s
                    """,
                    (since, limit),
                )
            pending_rows = list(cursor.fetchall() or [])

            by_conv: dict[str, set[str]] = {}
            for row in pending_rows:
                by_conv.setdefault(str(row["conversation_id"]), set()).add(str(row["id"]))

            all_records: list[dict[str, Any]] = []
            for cid, target_ids in by_conv.items():
                bundle = _load_conversation_bundle(cursor, cid)
                if not bundle:
                    continue
                recs = _evaluate_bundle_turns(
                    bundle,
                    target_assistant_ids=target_ids,
                    use_llm=use_llm,
                    llm_caller=llm_caller,
                )
                if not dry_run and recs:
                    _persist_evals(cursor, recs)
                    conn.commit()
                all_records.extend(recs)

    low_count = sum(1 for r in all_records if r["overall_score"] <= 3)
    by_issue = {t: 0 for t in ISSUE_TYPES}
    for r in all_records:
        by_issue[r["primary_issue_type"]] = by_issue.get(r["primary_issue_type"], 0) + 1

    return {
        "ok": True,
        "dry_run": dry_run,
        "hours": hours,
        "conversations_touched": len(by_conv),
        "evaluated_count": len(all_records),
        "low_score_count": low_count,
        "issue_breakdown": by_issue,
        "items": [_format_eval_row(r) for r in all_records],
    }


def list_eval_conversations(
    *,
    q: str = "",
    issue_type: str = "",
    max_score: int | None = None,
    hours: int | None = None,
    page: int = 1,
    page_size: int = 20,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Return aggregated conversation-level evaluation list & summary for ops dashboard."""
    init_eval_tables(conn_factory=conn_factory)
    q_norm = str(q or "").strip().lower()
    issue_filter = str(issue_type or "").strip()
    if issue_filter and issue_filter not in ISSUE_TYPES:
        raise ValueError("无效的问题分类筛选")
    page = max(1, int(page))
    page_size = min(100, max(1, int(page_size)))

    connect = conn_factory or _connect
    with connect() as conn:
        with conn.cursor() as cursor:
            where = ["1=1"]
            params: list[Any] = []
            if hours is not None and int(hours) > 0:
                since = _utc_now() - timedelta(hours=int(hours))
                where.append("e.message_created_at >= %s")
                params.append(since)
            cursor.execute(
                f"""
                SELECT e.*, c.title AS conv_title, c.primary_intent AS conv_intent,
                       c.last_message_at AS conv_last_message_at
                FROM {EVAL_TABLE} e
                LEFT JOIN {CONVERSATION_TABLE} c ON c.id = e.conversation_id
                WHERE {' AND '.join(where)}
                ORDER BY e.message_created_at DESC
                LIMIT 2000
                """,
                tuple(params),
            )
            eval_rows = list(cursor.fetchall() or [])

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in eval_rows:
        grouped.setdefault(str(row["conversation_id"]), []).append(row)

    conv_items: list[dict[str, Any]] = []
    summary = {
        "conversation_count": 0,
        "turn_count": len(eval_rows),
        "avg_overall_score": 0.0,
        "low_score_conversations": 0,
        "knowledge_gap_turns": 0,
        "flow_gap_turns": 0,
        "assembly_issue_turns": 0,
    }
    if eval_rows:
        summary["avg_overall_score"] = round(
            sum(int(r["overall_score"]) for r in eval_rows) / len(eval_rows), 2
        )
        summary["knowledge_gap_turns"] = sum(1 for r in eval_rows if r["primary_issue_type"] == "knowledge_gap")
        summary["flow_gap_turns"] = sum(1 for r in eval_rows if r["primary_issue_type"] == "flow_gap")
        summary["assembly_issue_turns"] = sum(1 for r in eval_rows if r["primary_issue_type"] == "assembly_issue")

    for cid, rows in grouped.items():
        min_overall = min(int(r["overall_score"]) for r in rows)
        avg_overall = round(sum(int(r["overall_score"]) for r in rows) / len(rows), 2)
        min_k = min(int(r["knowledge_score"]) for r in rows)
        min_f = min(int(r["flow_score"]) for r in rows)
        min_a = min(int(r["assembly_score"]) for r in rows)
        low_turns = sum(1 for r in rows if int(r["overall_score"]) <= 3)
        worst_row = min(rows, key=lambda r: (int(r["overall_score"]), -int(r["message_created_at"].timestamp()) if hasattr(r["message_created_at"], "timestamp") else 0))
        latest_row = rows[0]
        worst_issue = str(worst_row.get("primary_issue_type") or "none")
        all_tags: list[str] = []
        for r in rows:
            for t in _json_loads(r.get("issue_tags_json"), []):
                if t not in all_tags:
                    all_tags.append(t)

        item = {
            "conversation_id": cid,
            "title": latest_row.get("conv_title") or "未命名会话",
            "user_id": latest_row.get("user_id") or "",
            "intent": latest_row.get("conv_intent") or latest_row.get("intent") or "",
            "evaluated_turns": len(rows),
            "low_score_turns": low_turns,
            "min_overall_score": min_overall,
            "avg_overall_score": avg_overall,
            "min_knowledge_score": min_k,
            "min_flow_score": min_f,
            "min_assembly_score": min_a,
            "primary_issue_type": worst_issue,
            "primary_issue_label": ISSUE_TYPE_LABELS.get(worst_issue, worst_issue),
            "issue_tags": all_tags[:6],
            "worst_diagnosis": worst_row.get("diagnosis") or "",
            "eval_mode": latest_row.get("eval_mode") or "rules_only",
            "last_message_at": _iso_cn(latest_row.get("conv_last_message_at") or latest_row.get("message_created_at")),
        }
        conv_items.append(item)

    summary["conversation_count"] = len(conv_items)
    summary["low_score_conversations"] = sum(1 for c in conv_items if c["min_overall_score"] <= 3)

    # Apply filters
    filtered = []
    for item in conv_items:
        if issue_filter and item["primary_issue_type"] != issue_filter:
            continue
        if max_score is not None and item["min_overall_score"] > int(max_score):
            continue
        if q_norm:
            haystack = " ".join([
                item["conversation_id"],
                item["title"],
                item["intent"],
                item["worst_diagnosis"],
                " ".join(item["issue_tags"]),
            ]).lower()
            if q_norm not in haystack:
                continue
        filtered.append(item)

    # Sort: low-score conversations first, then most recent
    filtered.sort(key=lambda c: (c["min_overall_score"] > 3, c["min_overall_score"], c["last_message_at"] == ""), reverse=False)
    total = len(filtered)
    start = (page - 1) * page_size
    return {
        "ok": True,
        "summary": summary,
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": filtered[start : start + page_size],
    }


def get_conversation_eval_detail(
    conversation_id: str,
    *,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Return full multi-turn replay of a conversation with per-turn evaluations."""
    cid = str(conversation_id or "").strip()
    if not _ID_RE.fullmatch(cid):
        raise LookupError("会话不存在")
    init_eval_tables(conn_factory=conn_factory)
    connect = conn_factory or _connect
    with connect() as conn:
        with conn.cursor() as cursor:
            bundle = _load_conversation_bundle(cursor, cid)
            if not bundle:
                raise LookupError("会话不存在")
            cursor.execute(
                f"SELECT * FROM {EVAL_TABLE} WHERE conversation_id=%s",
                (cid,),
            )
            evals_by_msg = {str(r["assistant_message_id"]): _format_eval_row(r) for r in (cursor.fetchall() or [])}

    conv = bundle["conversation"]
    state = bundle["state"]
    pet = bundle["pet"]
    gaps = bundle["gaps_by_user_msg"]

    turns = []
    for msg in bundle["messages"]:
        mid = str(msg["id"])
        role = msg.get("role")
        result_obj = _json_loads(msg.get("result_json"), None)
        entry: dict[str, Any] = {
            "id": mid,
            "role": role,
            "content": msg.get("content") or "",
            "response_type": msg.get("response_type") or "",
            "model_name": msg.get("model_name") or "",
            "created_at": _iso_cn(msg.get("created_at")),
        }
        if role == "user" and mid in gaps:
            g = gaps[mid]
            entry["knowledge_gap"] = {
                "reason": g.get("reason") or "",
                "outcome": g.get("outcome") or "",
                "species": g.get("species") or "",
                "topics": _json_loads(g.get("topics_json"), []),
            }
        if role == "assistant":
            entry["result_summary"] = _compact_result_summary(result_obj) if isinstance(result_obj, dict) else {}
            entry["evaluation"] = evals_by_msg.get(mid)
        turns.append(entry)

    return {
        "ok": True,
        "conversation": {
            "id": conv["id"],
            "title": conv.get("title") or "未命名会话",
            "user_id": conv.get("user_id") or "",
            "pet_id": conv.get("pet_id"),
            "primary_intent": conv.get("primary_intent") or "",
            "created_at": _iso_cn(conv.get("created_at")),
            "last_message_at": _iso_cn(conv.get("last_message_at")),
        },
        "pet": {
            "name": pet.get("name") or "",
            "animal_type": pet.get("animal_type") or "",
            "breed": pet.get("breed") or "",
            "age_text": pet.get("age_text") or "",
            "food_brand": pet.get("food_brand") or "",
            "food_product": pet.get("food_product") or "",
        } if pet else None,
        "state": {
            "primary_intent": state.get("primary_intent") or "",
            "secondary_intent": state.get("secondary_intent") or "",
            "current_step": state.get("current_step") or "",
            "missing_slots": _json_loads(state.get("missing_slots_json"), []),
            "turn_count": int(state.get("turn_count") or 0),
            "followup_count": int(state.get("followup_count") or 0),
        } if state else None,
        "turns": turns,
    }
