# 宠物参考图生图接口

登录鉴权沿用小程序 Bearer token，任务仅允许所属账号查询。

## 创建

`POST /api/miniprogram/image-generations`，multipart/form-data：

- `image`：一张 JPG/PNG，≤10MiB，宽高均 >14px，总像素 ≤3600 万，宽高比 1:16–16:1。实际解码检查，自动转正、透明底填白并缩至最长边 2048px。
- `prompt`：1–2000 个 Unicode 字符，去除首尾空白，2000 为产品限制。
- `request_id`：16–64 位字母、数字、下划线或连字符。同账号相同 ID 和输入只创建一次；重试必须复用 ID。

202 响应：`{"ok":true,"item":{"id":"32位任务ID","status":"pending","image_url":null,"error":null}}`。

## 查询

`GET /api/miniprogram/image-generations/{id}`，返回相同结构，状态为 `pending`、`generating`、`succeeded` 或 `failed`。成功的 `image_url` 为现有图片存储地址；失败的 `error` 可展示。查询其他账号的任务返回 404。

错误：400 输入不合法；401 未登录；404 无此任务；429 当前账号已有任务或进程队列满；503 配置缺失/服务暂不可用。客户端退出页面不会取消服务端任务。

## 运行配置

沿用 `get_ark_image_config()`：`ARK_API_KEY`（或 `VOLCENGINE_ARK_API_KEY`）、`ARK_BASE_URL`、`ARK_IMAGE_MODEL`。可用 `MINIPROGRAM_IMAGE_API_KEY` 单独配置参考图生图密钥，未配置则沿用共享密钥。小程序参考图生图独立使用 `MINIPROGRAM_IMAGE_MODEL`，默认模型为 `doubao-seedream-5-5-261028`；共享 `ARK_IMAGE_MODEL` 不受此次切换影响。参考图以 JPEG data URI 发送到 Ark `/images/generations`，请求 2048x2048 单图、b64_json 返回；5.5 显式请求 JPEG，不发送其不支持的 `sequential_image_generation`、`stream` 参数，不启用图层拆分；结果转 JPEG 后通过现有 moment image 存储服务持久化。需要已有 MySQL、图片存储配置及 Pillow/requests 依赖。

首次请求创建 `miniprogram_image_generation` 表，数据库账号需建表权限。任务记录在 MySQL；执行队列在进程内，每进程 2 个工作线程、最多 4 个运行/等待任务；数据库唯一索引限制每账号一个活跃任务。部署重启会中断内存队列，不自动重放有费用的模型请求；创建或查询时将该账号超过 10 分钟的活跃任务标记失败，用户可重试。多进程部署的总并发为进程数乘以 2。

验证：`python -m pytest tests/test_miniprogram_image_generation.py -q`。测试覆盖真实图片解析、Flask 上传/查询、权限隔离、幂等与工作线程失败释放；MySQL、Ark 和结果存储使用替身，不能代替线上数据库及模型验收。

## 提示词列表

`GET /api/miniprogram/image-generations/prompts`，公开只读，无需登录：

```json
{"ok":true,"prompt_limit":2000,"items":[{"id":"felt","name":"毛毡","prompt":"完整提示词…"},{"id":"sketch","name":"素描","prompt":"完整提示词…"}]}
```

提示词保存在 `services/miniprogram_image_prompts.py`。按用户提供的文本保留段落、构图要求及 `--ar 1:1`，去掉聊天排版的 Markdown 加粗与转义符。比例仍由生图接口的 `size=2048x2048` 保证。小程序选择标签后填入完整文本，编辑后的文本通过原有 `prompt` 字段提交，无需传风格 ID。先部署服务端列表接口及 2000 字限制，再发布小程序。

## 徽章转绘

同一创建接口可传 `style` 和照片（不传 `prompt`）。五种风格在 `services/miniprogram_image_generation_service.py` 的 `BADGE_STYLES` 中配置名称和提示词，使用豆包 `doubao-seedream-5-5-261028` 图生图。毛毡 `felt` 复用自定义头像中原有的毛毡预设提示词；招财猫使用财神主题及固定文案；喵系修行者和毛孩子有脾气每个新任务随机选取一句文案，后者还会随机选取文字颜色，重试沿用任务中保存的内容。原乘物接口代码保留但已停用，包括旧任务的查询；已有未完成的乘物任务不会继续自动收取结果。新生成结果沿用豆包流程，为 JPEG 图片。

小程序运行时实际后端由小程序工程的 `config.js` 决定。圆形构图和背景由模型根据提示词生成，输出为 JPEG，不支持透明背景；需对实际生成效果进行验收。
