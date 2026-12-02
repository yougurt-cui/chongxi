# 毛孩子有脾气：静态透明表情包

继续使用 `POST /api/miniprogram/image-generations`，提交图片、`request_id` 与 `style=pet-attitude`；通过 `GET /api/miniprogram/image-generations/<task_id>` 轮询。新任务完成后，`image_url` 是透明背景的 3×3 PNG 预览；`emoji_items` 按从左到右、从上到下排列，共 9 项：

```json
{"caption":"好耶","png_url":"/api/miniprogram/moment-images/...","gif_url":"/api/miniprogram/moment-images/..."}
```

每项 `png_url` 为透明背景的静态 PNG。为兼容仍读取 `gif_url` 的旧客户端，`gif_url` 与 `png_url` 指向同一张 PNG，内容类型是 `image/png`，不再生成或上传 GIF。原始生图 JPEG 仍按原上传流程保存。历史任务及其返回地址不受影响。

每个任务仍执行一次生图和一次九宫格文案视觉识别；九张图通过本地 U²-Net 小型模型逐张抠图。模型文件和 Apache 2.0 许可位于 `services/assets/models/`，使用 `onnxruntime` CPU 推理，无需额外外部抠图服务。抠图质量取决于主体和背景，毛发细节可能有误差。文字统一使用随项目提供的站酷快乐体，采用粗黑手绘感字形、白色粗描边、轻微阴影和错落倾斜；主体会按文字尺寸调整，留出独立文字区域，避免遮挡五官。

请求幂等和轮询与其他谷子风格一致；仅所有成品成功保存后任务标记成功。
