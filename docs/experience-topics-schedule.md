# 经验主题与检索词增量定时调度（需求 60 / 61）

本调度部署在**新生产服务器**（运行 `MODEL_KNOWLEDGE_DATABASE` 与 `chongxi.service` 的主机），由 `chongxi-experience-topics.timer` 每 30 分钟触发一次 `scripts/run_experience_topics_schedule.py`，打通「新补知识 → 生成检索词 → 同步老机清洗快照」链路：

1. **进程防重入**：对 `/var/lib/chongxi-experience-topics/schedule.lock` 加非阻塞 `flock`。
2. **源表指纹短路（无变化 0 模型调用）**：读取五张知识汇总表并计算 `source_digest(source)`，与本地 SQLite 记录的 `last_published_source_sha256` 一致时直接跳过构建与发布。
3. **纯增量主题抽取与分类**：
   - `service.prepare()` 复用 `var/experience-topic-cache` 磁盘缓存，仅对新增或变更的知识条目调模型抽取主题与 5 个检索词；
   - `service.prepare_classifications(..., existing=existing_classified)` 仅对新增或尚未完整分类的检索词调模型分类，老词直接沿用 `experience_search_term` 中的既有分类。
4. **原子同步老机快照**：导出 `experience_search_term` 为标准 `search_terms.json` 格式并比对 SHA-256；内容变化时通过 SSH（强制开启主机密钥校验）流式校验后原子替换老服务器 `8.130.170.148:/opt/chongxi-comment-cleaning/search_terms.json`。老机 68 号调度会在下一轮自动感知快照哈希变化并触发去噪重算。
5. **熔断保护**：连续失败达到 `max_consecutive_failures`（默认 3）自动暂停，排查后可通过 `--reset-circuit` 恢复；若发布成功但 SSH 同步短暂失败，下一轮会跳过重复发布，仅重试快照同步。

## 可选配置

默认无需配置即可运行；如需调整参数，可在新生产机创建 `/etc/chongxi/experience-topics-schedule.json`（仅 root 可读）：

```json
{
  "cache_dir": "/home/admin/projects/chongxi/var/experience-topic-cache",
  "workers": 4,
  "max_consecutive_failures": 3,
  "sync_snapshot_enabled": true,
  "snapshot_target_host": "root@8.130.170.148",
  "snapshot_target_path": "/opt/chongxi-comment-cleaning/search_terms.json",
  "snapshot_ssh_port": 22
}
```

## 常用排查与预检命令

```bash
cd /home/admin/projects/chongxi

# 查看本地调度状态与最近运行记录
.venv/bin/python -m scripts.run_experience_topics_schedule --status

# 预检（计算增量条数，不写库、不同步快照）
.venv/bin/python -m scripts.run_experience_topics_schedule --dry-run

# 仅更新检索词表，不同步老机快照
.venv/bin/python -m scripts.run_experience_topics_schedule --skip-sync

# 熔断后恢复
.venv/bin/python -m scripts.run_experience_topics_schedule --reset-circuit
```

## 安装与启停（仅在获用户明确部署授权后执行）

```bash
cd /home/admin/projects/chongxi
install -m 0644 scripts/systemd/chongxi-experience-topics.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now chongxi-experience-topics.timer
systemctl list-timers chongxi-experience-topics.timer --all
journalctl -u chongxi-experience-topics.service -n 30 --no-pager
```
