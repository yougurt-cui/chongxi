# 评论去噪和检索词关联 API

服务只监听旧服务器 `127.0.0.1:18765`，通过 SSH 隧道访问。接口要求 `Authorization: Bearer <token>`；token 保存在旧服务器 `/etc/chongxi-comment-denoise-api.token`（仅 root 可读）。

在自己的电脑上建立隧道：

```bash
ssh -N -L 18765:127.0.0.1:18765 root@8.130.170.148
```

另开终端读取 token 并查询（不要将 token 粘贴到公开位置）：

```bash
DENOISE_TOKEN=$(ssh root@8.130.170.148 'cat /etc/chongxi-comment-denoise-api.token')
curl -sS -G 'http://127.0.0.1:18765/api/comment-denoise/comments' \
  -H "Authorization: Bearer $DENOISE_TOKEN" \
  --data-urlencode 'search_keyword=幼猫体外驱虫' \
  --data-urlencode 'status=keep' --data-urlencode 'limit=20' --data-urlencode 'offset=0'
```

`GET /api/comment-denoise/comments`：参数 `search_keyword`（精确匹配，可省略）、`status`（`keep`、`review`、`drop`，可省略）、`limit`（1–100，默认 20）、`offset`（默认 0）。返回评论原文、去噪结果及 `associations`，其中包含每个主题的检索词与来源问题。一条评论可对应多个主题。

发起一次关联重建和去噪处理：

```bash
curl -sS -X POST 'http://127.0.0.1:18765/api/comment-denoise/runs' \
  -H "Authorization: Bearer $DENOISE_TOKEN" -H 'Content-Type: application/json' -d '{}'
```

返回 `job_id`，然后查询：

```bash
curl -sS 'http://127.0.0.1:18765/api/comment-denoise/runs/替换为job_id' \
  -H "Authorization: Bearer $DENOISE_TOKEN"
```

任务状态为 `queued`、`running`、`succeeded` 或 `failed`；同一时间仅允许一个任务，重复提交返回 409。这个任务使用当前快照重建映射并重新处理匹配评论；原始评论不会被修改。

`GET /api/comment-denoise/snapshot` 返回快照文件更新时间和哈希。快照 `search_terms.json` 是手工导入的静态文件，不自动与新服务器同步；新检索词/来源问题变化后，应先安全更新该文件，再发起任务。匹配使用 MySQL `utf8mb4_0900_ai_ci` 相等语义，不做文本包含或语义匹配。
