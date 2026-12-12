# 评论类型与七字段抽取接口

服务监听旧服务器的 `127.0.0.1:18765`，复用去噪接口的 Bearer token 和 SSH 隧道。所有接口要求 `Authorization: Bearer <token>`。

## 创建任务

`POST /api/comment-extract/runs`，JSON 参数：

- `search_keyword`：可选，评论采集检索词的精确匹配，默认不限制。
- `limit`：可选，1–100，默认 10。为限制模型调用量，每次最多处理 100 条评论。
- `skip_existing`：可选布尔值，默认 true；跳过输入内容哈希与旧抽取结果相同的评论。false 表示允许重复抽取。
- `dry_run`：可选布尔值，默认 false。true 只预览符合条件的评论 ID，不调用模型，不写抽取结果。

仅选择已建立检索词关联、去噪状态为 keep、且去噪内容对应当前原始评论的记录。分类为“用户经验”或“混合”才执行七字段抽取；“用户问题”和“待复核”的七个字段为 SQL NULL。“混合”类型要求模型只抽取已经发生的经验，仍需人工复核。

响应 HTTP 202，包含 `job_id` 和 `params`；同一时间最多一个去噪或抽取任务，冲突返回 HTTP 409。任务在旧服务器后台运行，模型使用服务器千帆配置（/etc/chongxi-comment-qianfan.env）。

## 任务状态

`GET /api/comment-extract/runs/{job_id}`

`status` 为 queued、running、succeeded、completed_with_errors、failed。`progress` 返回完成和失败数；dry_run 完成后 `preview` 返回所选评论 ID。任务运行中不要重启本服务，否则任务会中断。

## 结果

`GET /api/comment-extract/results?run_id={job_id}&limit=20&offset=0`

返回评论、检索词、来源问题、评论类型、用户问题原文、经验依据、分类理由，以及 object、phenomenon、scenario、observation、cause、action、outcome。一次最多 100 条记录，同一评论可能存在多条独立事件。数据保存在 `csv_labeling.douyin_comment_typed_extraction`，以 job_id 作为 run_id。

`GET /api/comment-extract/errors?run_id={job_id}&limit=20&offset=0` 查询失败记录，数据保存在 `csv_labeling.douyin_comment_typed_extraction_errors`。失败记录没有写入成功结果表。

## 示例

```bash
# 先按 API.md 建立 SSH 隧道并设置 DENOISE_TOKEN
curl -sS -X POST 'http://127.0.0.1:18765/api/comment-extract/runs' \
  -H "Authorization: Bearer $DENOISE_TOKEN" -H 'Content-Type: application/json' \
  -d '{"search_keyword":"幼猫体外驱虫","limit":10,"skip_existing":true,"dry_run":true}'

# 将 JOB_ID 换成上一步返回的值
curl -sS "http://127.0.0.1:18765/api/comment-extract/runs/$JOB_ID" \
  -H "Authorization: Bearer $DENOISE_TOKEN"
curl -sS "http://127.0.0.1:18765/api/comment-extract/results?run_id=$JOB_ID&limit=20" \
  -H "Authorization: Bearer $DENOISE_TOKEN"
```
