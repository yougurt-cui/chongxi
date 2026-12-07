# 抖音云电脑 CSV 自动入库（需求 67）

生产后端由新机的 `chongxi.service` 提供。每轮任务结束约一分钟后，`chongxi-cloud-douyin.timer` 会启动下一轮。任务通过已配置的 SSH 连接读取 Windows 导出目录清单，使用源机时间判断文件是否已停止修改至少 30 秒。首次运行会处理目录里所有符合条件的文件，后续只处理新增或大小、修改时间发生变化的文件。

每个文件单独调用本机后端 `POST /api/sync/cloud-douyin`，使用 `X-Admin-Token` 鉴权。例如，请求体可以是 `{"filename":"search_comments_example.csv"}`。省略文件名沿用手动全量拉取行为，`{"dry_run":true}` 只做解析校验。输入支持 `search_comments_*.csv` 和 `search_contents_*.csv`，含现有接口支持的 Excel 内容格式。

成功后，任务将文件名、长度和源文件修改时间写入 `/var/lib/chongxi-cloud-douyin/imports.sqlite3`。云电脑离线、导出文件被占用、请求超时或单个导入失败时，下轮会重试。接口以作品 ID 和评论外部 ID 去重，覆盖数据库已入库而本地检查点尚未提交的重试情形。原始帖子和评论分别写入 `douyin_raw_content` 和 `douyin_raw_comments`。

## 新机配置

在新生产机部署本次代码，并保留该机的 `.env` 和 MySQL 配置。读取源目录需设置本机专用文件 `/etc/chongxi/cloud-douyin.json`（root 可读），字段如下：

| 字段 | 含义 |
| --- | --- |
| windows_dir | Windows 上的 CSV 导出目录 |
| windows_host | SSH 连接云电脑所用的 user@host |
| port | 云电脑的 SSH 端口 |
| jump_host | 已有隧道的 SSH 跳板 user@host，可省略以直连 |

`CHONGXI_DOUYIN_WINDOWS_DIR` 可覆盖源目录，`CHONGXI_DOUYIN_SSH_KEY` 可指定现有 SSH 密钥。连接开启主机密钥校验。API 和定时任务应使用同一份源配置。安装单元并检查运行情况：

```sh
cd /home/admin/projects/chongxi
install -m 0644 scripts/systemd/chongxi-cloud-douyin.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now chongxi-cloud-douyin.timer
systemctl list-timers chongxi-cloud-douyin.timer --all
journalctl -u chongxi-cloud-douyin.service -n 20 --no-pager
```
