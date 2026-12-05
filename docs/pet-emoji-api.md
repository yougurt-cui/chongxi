# 毛孩子有脾气：静态透明表情包

继续使用 `POST /api/miniprogram/image-generations`，提交图片、`request_id` 与 `style=pet-attitude`；通过 `GET /api/miniprogram/image-generations/<task_id>` 轮询。新任务完成后，`image_url` 是透明背景的 3×3 PNG 预览；`emoji_items` 按从左到右、从上到下排列，共 9 项：

```json
{"caption":"好耶","png_url":"/api/miniprogram/moment-images/...","gif_url":"/api/miniprogram/moment-images/..."}
```

随机九宫格创建请求可使用 multipart 表单字段 `with_caption` 控制文字：`true` 为带文字（默认值，省略时与旧版一致），`false` 为无文字。无文字模式返回的九张 PNG 和九宫格预览均不含文字，`emoji_items[].caption` 为空字符串，并跳过文案视觉识别。同一 `request_id` 重试时文字选项必须一致；切换选项请使用新的 `request_id`。该字段只适用于 `style=pet-attitude` 且不传 `play` 的随机九宫格。

每项 `png_url` 为透明背景的静态 PNG。为兼容仍读取 `gif_url` 的旧客户端，`gif_url` 与 `png_url` 指向同一张 PNG，内容类型是 `image/png`，不再生成或上传 GIF。原始生图 JPEG 仍按原上传流程保存。历史任务及其返回地址不受影响。

每个任务仍执行一次生图和一次九宫格文案视觉识别；九张图通过本地 U²-Net 小型模型逐张抠图。模型文件和 Apache 2.0 许可位于 `services/assets/models/`，使用 `onnxruntime` CPU 推理，无需额外外部抠图服务。抠图质量取决于主体和背景，毛发细节可能有误差。文字统一使用随项目提供的站酷快乐体，采用粗黑手绘感字形、白色粗描边、轻微阴影和错落倾斜；主体会按文字尺寸调整，留出独立文字区域，避免遮挡五官。

请求幂等和轮询与其他谷子风格一致；仅所有成品成功保存后任务标记成功。

## 场景表情

`GET /prompts` 的 `emoji_plays` 列出已支持的玩法。使用相同的登录、图片和幂等字段，指定 `style=pet-attitude`，再传 `play`。不传此字段时仍返回随机九宫格。

| play | 返回的透明无字 PNG，按顺序 |
| --- | --- |
| voice | 我家开口了，共同道具的两张素材 |
| ask | 发起接话，一张素材 |
| reply | 回应接话，一张素材 |
| feed | 空碗讨饭、吃饱作证 |
| taste | 嗅闻试吃、舔碗认可 |
| picky | 犹豫嗅闻、转身拒吃 |
| decline | 帮我婉拒，生成两张婉拒素材 |
| mischief | 猜它闯啥祸，生成两张闯祸相关素材 |

每次生成只使用当前提交的宠物照片。结果在 `emoji_items[].png_url`，`image_url` 指向首张素材。小程序画布负责排字和拼图，改台词无需再次调用生图。接话卡片携带发起人生成素材的媒体 ID，接收方独立生成自己的回应。

场景玩法使用纯绿背景生成宠物与道具，服务端移除与画布边缘相连的绿幕，以及门框等道具内部的大块绿幕。缺少可识别绿幕时保留原场景。随机九宫格仍沿用 U²-Net 主体分割。

`voice`、`decline`、`mischief` 从成组场景中随机选择情绪库动作，动作与场景一起写入任务提示词。同一 `request_id` 重试复用首次结果。`ask` 和 `reply` 分别生成一张，供双宠接话使用。旧玩法仍可调用。

`voice`、`decline` 和 `mischief` 每次从完整的成组场景中选择，两张图使用相同道具。`ask` 与 `reply` 是独立任务，支持表单字段 `pair_scene` 指定共同场景，可取值见 `GET /prompts` 返回的 `emoji_chat_scenes`；不传时双方默认 `door`。前端需将发起任务的场景标识随接话卡片传给回应方，确保双方选择同一场景。切换场景请使用新 `request_id`。

场景素材的 `emoji_items` 每项包含 `png_url`、默认台词 `caption` 和候选列表 `caption_suggestions`。四个主题的候选列表包含至少 12 条，前端可一次显示 6 条，再从其余候选中切换；用户编辑台词及合成图片由小程序完成，不需要重新生图。候选依据所选场景提供，不是对实际生成画面的视觉识别。旧 `feed`、`taste`、`picky` 玩法的候选列表为空。历史任务不补写候选字段。

`voice`、`decline`、`mischief` 各有 8 组成对场景，覆盖催饭、监工、抢座、起床、撒娇、婉拒加班或邀约、翻垃圾桶、偷吃、推倒杯子等生活情境。新动作登记在情绪库的 `actions` 字段；每组两张图分别提供场景台词及通用候选。

新增场景：`voice` 包含高冷嫌弃、干饭、毛绒创口贴贴和呼噜声震天；`mischief` 包含调皮拆家。这些为随机场景，不要求输入主题参数。

新增 15 组双图场景存放于 `services/pet_emoji_scene_additions.json`，每组包含共享道具、两张各自的情绪与关键动作及候选台词；动作同时登记在情绪库。场景不指定完整房间或主人肢体，使用绿幕素材流程。

带文字随机九宫格在文案视觉识别时同时检查生图是否包含意外文字；检测到文字时自动重新生图一次，仍检测到则任务失败，请用户重试。检查依赖视觉模型，可能漏检或误判；无文字模式仍跳过该视觉检查。
