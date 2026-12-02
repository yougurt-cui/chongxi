# 毛孩子有脾气：表情包结果

继续使用原有 `POST /api/miniprogram/image-generations`，提交图片、`request_id` 与 `style=pet-attitude`；按原有方式通过 `GET /api/miniprogram/image-generations/<task_id>` 轮询。任务完成后，`image_url` 仍然是生成的九宫格原图；新增 `emoji_items` 数组，按从左到右、从上到下排列，共 9 项：

```json
{"caption":"好耶","png_url":"/api/miniprogram/moment-images/...","gif_url":"/api/miniprogram/moment-images/..."}
```

每项静态图与 GIF 分别是同一格的表情；GIF 是整图抖动、缩放或弹跳，不是关节动画。九宫格源图及成品使用浅色背景，并非透明抠图。具体动作从素材库随机选取；视觉模型一次识别整张九宫格，根据每格实际画面选择文案，识别失败时任务失败，不会使用未匹配的文案。调用次数和处理时间会增加：每个任务一次生图、一次视觉识别，以及成品图片上传。每格的布局依赖生图模型遵循九宫格要求。

视觉识别复用现有通义视觉配置（`QWEN_VISION_MODEL` 可选）；文本渲染使用 `PET_EMOJI_FONT_PATH` 或服务端已安装的中文字体。轮询和请求幂等逻辑与其他谷子风格一致。仅当所有结果成功保存后，任务才标记成功并返回 `emoji_items`；旧任务不包含该字段。前端需要自行接入该字段才能展示和保存独立表情。
