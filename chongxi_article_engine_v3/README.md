# 宠析文章生成引擎 V3.0

保留 V2 两张输入表及专业知识输入接口。无需重新蒸馏评论。新增核心议题、证据匹配、跨议题选题去重及本地模型调用缓存。

## 运行
Python 3.10+。`python main.py --demo` 离线演示；内置虚构样例仅一条，默认不会生成文章。`python main.py --demo --min-samples 1 --output-dir demo_article` 可验证草稿流程（仅测试，不可发布）。

网页工作台：安装依赖后执行 `python web_app.py`，在本机浏览器打开 `http://127.0.0.1:15390`。页面可检查服务器数据关联，并在配置模型后进行字段聚类。`.env.example` 提供 DeepSeek 配置示例，`.env` 包含密钥，不应提交或分享。任务输出保存在 `web_runs/`，包含评论数据，请限制访问；服务重启后页面内的任务状态不会保留。仅监听本机，不提供远程访问。

网页当前提供字段聚类：使用 DeepSeek 分批归纳已有字段值，并在每个字段展示评论数最多的前 10 类。每类按评论 ID 去重，同一评论可以计入多个类别；措施状态、陈述性质和结果方向分开统计。模型分类及跨批次合并是近似结果，需结合展开的原始表述审核；不等同于医学结论。使用模型会产生费用，完整处理需要一段时间。

### 读取现有服务器的表

使用已配置免交互登录的 SSH 主机别名 `chongxi`（新服务器）和 `chongxi-old`（旧服务器），分别只读查询 `chongxi_model_knowledge.experience_search_term` 和 `csv_labeling.douyin_comment_typed_extraction`。数据库连接配置从各服务器 `/home/admin/projects/chongxi` 的现有配置读取，密码不复制到本机。运行端需要 Python 3.10+、SSH 和已验证的主机密钥；服务器需有项目虚拟环境及其 PyMySQL、python-dotenv 依赖。

先检查关联，不调用模型：

```bash
python main.py --source servers --theme 日常驱虫 --category 猫 --audit-only --output-dir ./audit-output
```

正式生成时去掉 `--audit-only`，并在本工具 `.env` 配置模型。可用 `--new-host`、`--old-host` 指定其他已配置的 SSH 主机。当前按主题从新服务器读取检索词，再筛选旧服务器评论；因此服务器模式的关联审计只覆盖读取的候选评论，不能用它统计旧表中所有未匹配评论。知识库仍从 `--data-dir` 读取 `knowledge` 文件；未提供时按无专业知识处理。输出和缓存包含评论内容，须放在受限目录。两库分别查询，非跨服务器一致性快照。

正式运行：`pip install -r requirements.txt`，复制 `.env.example` 为 `.env` 并填写模型参数。执行 `python main.py --theme 日常驱虫 --category 猫 --data-dir ./my_data --output-dir ./my_output --cache-dir .cache --min-samples 10`。

## 输入
导出 `experience_search_term` 与 `douyin_comment_typed_extraction` 为 JSON 数组、JSONL、CSV 或 TSV（带表头，嵌套字段为 JSON）。按 search_term / search_keyword 精确规范化匹配（去空白及大小写）；跨主题歧义隔离。内置演示数据为虚构样例，不得用作正式数据。专业知识接口 `knowledge.json` 为数组，字段 id、question、content、source、reviewed 等；仅 reviewed=true 且有 source 的条目进入检索。实际知识库表结构尚未提供。

## 新增流程
1. 主题聚合：评论ID去重，同一 record_no 取最新记录，保留候选问题。跨运行编号稳定性需确认。
2. 议题聚合：原问题不删除，按语义分组，保留限制条件；未分组问题单独保留。议题ID按名称及问题集合计算，集合变化会变更ID。
3. 证据匹配：逐评论逐记录匹配所有议题；direct、partial、new、unrelated。引文必须在原评论中，未返回的映射保守排除。候选问题不是事实。部分相关仅统计明确字段；不允许推断年龄、类型或疗效。新议题待人工审核，不自动纳入统计。
4. 按议题生成统计方案、标准化、计数：统计单位是去重评论ID；非空维度需逐字原文证据，缺失不进细分统计；多标签占比可超100%。统计口径由模型生成，仍需人工审核，尤其措施和结果的语义关联。
5. 数据发现及选题：默认至少10条已知维度样本才参与，不是统计显著性保证。
6. 跨议题选题去重：Jaccard=共同评论ID/并集评论ID。模型综合问题、发现和证据判断，不设置硬性重合阈值；相同标题直接去重。离线演示仅按相同标题或相同统计ID判断。仅当前批次去重，跨历史文章需另接发布库。
7. 专业知识检索及文章生成：草稿需人工审核，引用ID校验不等于医学事实核验。

## 输出（每次运行建议使用独立目录）
- 01_join_audit.json：关联审计
- 02_theme_dataset.json：聚合评论
- 03_core_issues.json：核心议题及标准问题
- 04_evidence_mapping.json：逐记录议题/问题匹配及证据
- 04_new_issues.json：待审核新议题
- 03_plan.json：分议题统计方案
- 04_evidence.json：标准化证据
- 05_statistics.json：分议题统计
- 06_topics_candidates.json：原始选题
- 06_topic_dedup_audit.json：选题比较、重合度及理由
- 06_topics.json：去重选题
- 07_bundle_N.json / 08_article_N.md：素材包/待审核草稿（有足够数据才生成）

## 增量与上线边界
缓存按输入内容、提示词、模型配置及 issues.py 内容计算哈希；同一议题集合和同一评论可复用匹配结果。议题变化会重新匹配；统计与选题重新计算。缓存为本地文件，包含模型输出，应限制访问；不支持多进程并发写入。不是数据库增量调度服务。正式接入需要数据库适配、稳定议题ID、人工审核、历史选题库、真实数据回归与模型接口验证。未提供真实数据库或API密钥，本版仅离线验证。

测试：`python -m unittest discover -s tests -v`。
