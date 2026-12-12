# 抖音评论检索词映射和去噪

在旧服务器本机运行：

```bash
cd /opt/chongxi-comment-cleaning
/home/admin/projects/chongxi/.venv/bin/python run_pipeline.py --snapshot search_terms.json
```

`search_terms.json` 是从新服务器的 `chongxi_model_knowledge.experience_search_term` 导出的静态快照，含问题文本。重新运行只会使用当前快照，不会自动拉取新服务器的数据；需要在检索词更新后先更新快照。快照结构为 JSON 数组，每项含 `topic_key`、`position_no`、`search_term`、`source_questions`（非空字符串数组）。

结果表：
- `csv_labeling.douyin_search_term_snapshot`：检索词与来源问题的快照。
- `csv_labeling.douyin_comment_search_term_map`：通过评论的 `search_keyword` 和快照中的 `search_term` 相等匹配产生的关系。数据库排序规则采用 `utf8mb4_0900_ai_ci`；不是文本包含或语义匹配。
- `csv_labeling.douyin_comment_denoise`：一条评论一条处理结果，`keep` 是候选，`review` 需复核，`drop` 是规则判定的噪音。保留原评论表；相同归一化文本仅保留一个待标注候选，优先复用已成功抽取的历史评论；未抽取文本按评论日期、入库时间、数据库 ID 依次取最新。其他尚未抽取的记录标记为 drop，duplicate_of_external_id 指向代表评论；已有历史结果的去噪记录保持不变。

联查示例：

```sql
SELECT c.external_id, c.comment_text, d.clean_text, d.noise_status,
       d.noise_reason, s.search_term, s.source_questions
FROM csv_labeling.douyin_comment_search_term_map AS m
JOIN csv_labeling.douyin_raw_comments AS c ON c.external_id = m.comment_external_id
JOIN csv_labeling.douyin_search_term_snapshot AS s
  ON s.topic_key = m.topic_key AND s.position_no = m.position_no
JOIN csv_labeling.douyin_comment_denoise AS d ON d.comment_external_id = c.external_id
WHERE d.noise_status = 'keep';
```

同一评论可以对应多个主题及问题，联查会返回多行；按评论去重时需自行聚合或选择 distinct。原表没有作者字段，所以不执行原脚本的同作者同帖重复判定。`external_id` 在源表是唯一键，重复 ID 冲突判定在此输入中不会触发。结果会逐批提交；中断可重新运行。原始评论及历史抽取结果仍保留；去重状态控制后续标注候选，同一评论的多个事件不会被拆散。
