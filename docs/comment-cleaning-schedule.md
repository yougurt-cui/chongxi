# 抖音评论自动去噪与初轮批量标注调度（需求 68）

老服务器（`8.130.170.148`）上的清洗服务 `chongxi-comment-denoise-api.service` 监听 `127.0.0.1:18765`，提供：

1. 自动去噪：`POST /api/comment-denoise/runs`（状态查询 `GET /api/comment-denoise/runs/{job_id}`）
2. 初轮批量标注：`POST /api/comment-extract/runs`（状态查询 `GET /api/comment-extract/runs/{job_id}`）

由于两个接口在服务端共用同一把单并发任务锁（冲突返回 `HTTP 409`），本调度通过单一入口 `scripts/run_comment_cleaning_schedule.py` + `systemd timer` **串联**执行：

1. **进程防重入**：对本机锁文件加非阻塞 `flock`；若 API 返回 `409`（例如有人手工触发），温和跳过并等待下一轮。
2. **步骤 1（按需去噪）**：只读查询 `GET /api/comment-denoise/snapshot` 与本机 `csv_labeling` 中命中快照但未去噪/文本变更的评论数；仅在存在新数据、快照 `sha256` 变更或首次建立基线时触发 `POST /api/comment-denoise/runs`，并轮询至 `succeeded`。
3. **步骤 2（受控分批标注）**：去噪就绪后，按配置的 `extract_limit`（1–100）和 `daily_extract_cap`（每日上限）调用 `POST /api/comment-extract/runs`（默认 `skip_existing=true`），轮询至终态，并在 `/var/lib/chongxi-comment-cleaning-schedule/state.sqlite3` 持久化每日用量和运行历史。连续失败或整批零成功达到 `max_consecutive_failures` 时自动熔断，排查后可用 `--reset-circuit` 恢复。

## 老服务器配置（`8.130.170.148`）

默认无需额外配置文件即可按保守默认值运行（`extract_limit=50`、`daily_extract_cap=2000`、`max_consecutive_failures=3`）。如需调整参数，可创建 `/etc/chongxi/comment-cleaning-schedule.json`（仅 root 可读）：

```json
{
  "extract_limit": 100,
  "daily_extract_cap": 0,
  "poll_interval_seconds": 3,
  "extract_search_keyword": "",
  "extract_skip_existing": true,
  "extract_dry_run": false,
  "max_consecutive_failures": 3,
  "extract_max_error_attempts": 2,
  "extract_error_cooldown_minutes": 60
}
```

- 老机 `typed_job.py` 支持通过 `EXTRACT_WORKERS` 调整内部并发（默认 `10`，上限 `20`，OpenAI 客户端 `max_retries=2` 处理限流退避），MySQL 写入在主线程串行提交。
- 定时单元 `chongxi-comment-cleaning.timer` 在存量清完后调回常规增量档（`OnUnitInactiveSec=5min`，每批上限 100 条），有新 CSV 入库时自动去噪并分批标注，无数据时跳过零调用。
- 熔断器仅对服务级失败或 `total >= circuit_breaker_min_batch_size`（默认 `5`）的整批全败计数，避免收尾或增量阶段零星 1–4 条长尾 `ValueError` 误触全局熔断。

- 鉴权令牌默认从 `/etc/chongxi-comment-denoise-api.token` 读取（绝不写入代码、日志或配置文件）。
- 常用只读排查与预检命令：

```bash
# 查看调度状态、今日用量与库内待处理积压
/home/admin/projects/chongxi/.venv/bin/python /opt/chongxi-comment-cleaning/run_comment_cleaning_schedule.py --status

# 预检（不写库、不调 LLM）
/home/admin/projects/chongxi/.venv/bin/python /opt/chongxi-comment-cleaning/run_comment_cleaning_schedule.py --dry-run

# 熔断后恢复
/home/admin/projects/chongxi/.venv/bin/python /opt/chongxi-comment-cleaning/run_comment_cleaning_schedule.py --reset-circuit
```

## 安装与启停（仅在获用户明确部署授权后执行）

为避免改动老机 `/home/admin/projects/chongxi` 的现有工作区，与 `import_cloud_douyin.py` 保持一致，将调度脚本安装到 `/opt/chongxi-comment-cleaning/`（权限 `0600`）：

```bash
install -m 0600 scripts/run_comment_cleaning_schedule.py /opt/chongxi-comment-cleaning/run_comment_cleaning_schedule.py
install -m 0644 scripts/systemd/chongxi-comment-cleaning.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now chongxi-comment-cleaning.timer
systemctl list-timers chongxi-comment-cleaning.timer --all
journalctl -u chongxi-comment-cleaning.service -n 30 --no-pager
```

## 失败样本隔离与退避机制

老服务器 `/opt/chongxi-comment-cleaning/typed_job.py` 与本调度探针已统一开启失败样本退避与隔离（仅在 `skip_existing=true` 时生效，人工排查传 `skip_existing=false` 仍可强制重跑）：

- 某条评论在 `douyin_comment_typed_extraction_errors` 中累计失败 **≥ 2 次**（`EXTRACT_MAX_ERROR_ATTEMPTS=2`）时自动隔离，不再进入自动队列，避免 `ORDER BY external_id` 头部反复卡死并消耗模型额度；
- 首次失败的评论进入 **60 分钟冷却期**（`EXTRACT_ERROR_COOLDOWN_MINUTES=60`），不阻塞紧邻批次，冷却结束后自动再试 1 次；
- `douyin_comment_typed_extraction_errors` 已建立二级索引 `idx_comment_updated(comment_external_id, updated_at)`；
- `--status` 实时输出 `pending_extract`、`quarantined_extract_errors` 与 `cooling_down_extract_errors`，方便按需复核提示词或规则。

## 后续可继续完善的已知项

- `search_terms.json` 目前为手工更新的静态快照；快照更新后，本调度会在下一轮自动检测到 `sha256` 变更并触发重算。
