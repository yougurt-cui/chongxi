# 宠析需求 69：社区经验「问题—因素」关联聚合与增量调度

## 架构概述

将新服务器 `chongxi_model_knowledge.health_knowledge_point` 的专业知识「问题—因素」与老服务器 `8.130.170.148` `csv_labeling.douyin_comment_typed_extraction`（及 `douyin_raw_comments.comment_date`）做增量关联、归因映射与物化聚合，落在新服务器 `chongxi_model_knowledge` 四张表：

1. `community_issue_factor`：标准「问题—因素」词典，保留 `knowledge_point_ids_json` 溯源；
2. `community_issue_solution_dict`：安全、去品牌化、无处方药剂量的标准应对措施词典；
3. `community_comment_factor_mapping`：评论级增量归因与措施效果映射（按 `source_hash` 幂等跳过未变更评论）；
4. `community_issue_overview`：按 `(species_code, issue_code, window_days)` 预计算的物化汇总表（同时物化近 180 天与全量 `window_days=0`），线上管家毫秒级单行直读。

## 在线接口与管家集成

- **管家健康问答自动挂载**：`services/guardian_task_knowledge.py::health_answer` 自动按 `(species, issue_code)` 读取 `community_issue_overview` 并挂载到 `result.health_knowledge.community_overview`（异常 fail-open，不影响原有健康问答）。
- **只读查询接口**（[api/community_overview_api.py](../api/community_overview_api.py)）：
  - `GET /api/community/issue-overview?species=cat&issue_code=STOOL_ODOR`（也支持 `?question=猫咪便便臭是什么原因`）
  - `GET /api/community/issue-factors?species=cat&issue_code=STOOL_ODOR`（返回专业知识因素词典 + 社区统计对照，供下游内容工具复用）

## 定时配置示例（`/etc/chongxi/community-overview-schedule.json`）

```json
{
  "species": "cat,dog",
  "mode": "llm",
  "batch_size": 20,
  "window_days": 180,
  "old_host": "root@8.130.170.148",
  "old_ssh_key": "/root/.ssh/id_ed25519_cloud_csv",
  "state_file": "/var/lib/chongxi/community-overview-schedule-state.json"
}
```

## 预检与部署命令（需获明确部署指令后在 `8.130.163.165` 执行）

```bash
# 1. 预检（不写库）
/home/admin/projects/chongxi/.venv/bin/python scripts/run_community_issue_overview_schedule.py \
  --config /etc/chongxi/community-overview-schedule.json --issue STOOL_ODOR --species cat --dry-run

# 2. 启用每 30 分钟增量定时
cp scripts/systemd/chongxi-community-overview.service /etc/systemd/system/
cp scripts/systemd/chongxi-community-overview.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now chongxi-community-overview.timer
```
