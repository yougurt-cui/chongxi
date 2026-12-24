# 宠物管家回答旁路打分与后台质检监控

- **上线状态**：已合并 `main` 并部署至新生产机 `8.130.163.165`（`https://chongxi.cloud`），已启用每 5 分钟增量旁路定时扫描（`chongxi-guardian-eval.timer`）；**纯后端与运营后台能力，无需小程序端改动或对接**。
- **核心设计**：**零侵入旁路评估**，不修改宠物管家主回复链路，不增加用户等待时延；仅读取已落库的会话/消息/状态机/知识缺口表，写入独立评估表 `miniprogram_chat_eval`。

---

## 一、三维度双层打分机制

每轮 `assistant` 回复从以下三个维度打 `1~5` 分并定位主问题（`primary_issue_type`）：

| 维度 | `primary_issue_type` | Layer 1 规则快筛信号（0 成本） | Layer 2 模型裁判补充（可选 `qwen-plus`） |
| --- | --- | --- | --- |
| **知识盲区** | `knowledge_gap` | 命中 `miniprogram_chat_knowledge_gap`、`analysis_stage=pending`、`quality_flags` 非空、回复含“未收录/资料不足/暂无相关资料”等兜底词 | 是否答非所问、泛泛而谈或缺少宠析营养/产品依据 |
| **流程盲区** | `flow_gap` | 用户连续重复同一提问、连续 ≥3 轮卡在 `single_select/food_select/subject_details_needed`、`followup_count≥3` 且槽位仍缺、选项为空 | 是否误判意图、无意义反问或丢上下文 |
| **内容组装** | `assembly_issue` | 正文与卡片均空、泄露 `{{...}}`/异常字样、`result_card` 缺结构化字段、纯文本超过简洁基线 | 结论是否清晰、前后是否矛盾、追问建议是否自然 |

> 保守融合策略：命中高严重度规则信号（如真实 `knowledge_gap`、空卡片、占位符泄露）时，会硬性限制对应维度最高分，防止模型裁判“打高分漏报”。

---

## 二、管理员接口（均需工作台管理员登录或 `X-Admin-Token`）

| 接口 | 说明 |
| --- | --- |
| `GET /api/admin/guardian-evals/conversations` | 分页获取会话级质检监控列表（低分置顶）与顶部汇总指标；支持 `q`、`issue_type`、`max_score`、`hours`、`page`、`page_size` |
| `GET /api/admin/guardian-evals/conversations/<conversation_id>` | 获取单会话完整多轮回放（含宠物档案、状态机、知识缺口与逐轮三维度评分、诊断、优化建议） |
| `POST /api/admin/guardian-evals/conversations/<conversation_id>/evaluate` | 立即对单个指定会话执行打分/重评（JSON 可选 `use_llm`、`force`） |
| `POST /api/admin/guardian-evals/run` | 手动触发近 N 小时增量扫描（JSON 可选 `hours`、`limit`、`use_llm`、`force`） |

---

## 三、运营后台入口与定时脚本

- **后台可视化面板**：`/pipeline-review.html#guardian-eval`（顶部「管家质检监控」Tab）
  - 支持「仅规则快扫」「规则+模型扫描」「盯单个会话（输入 32 位 `conversation_id`）」「会话多轮回放」与「重评」。
- **命令行 / 定时调度脚本**：`scripts/run_guardian_answer_eval_schedule.py`
  - 只读试跑（不建表、不写库、不扣模型费）：
    `python scripts/run_guardian_answer_eval_schedule.py --hours 24 --rules-only --dry-run`
  - 定时增量落库（可配 5 分钟 systemd timer）：
    `python scripts/run_guardian_answer_eval_schedule.py --hours 24 --limit 100`
  - 定向盯单个会话：
    `python scripts/run_guardian_answer_eval_schedule.py --conversation-id <32位ID> --force`
