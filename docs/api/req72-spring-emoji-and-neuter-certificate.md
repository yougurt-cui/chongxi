# 需求 72：宠物拜年九宫格表情包 & 宠物绝育证书接口文档

- **对应需求**：宠析需求池 #72（新春庙会活动：1. 宠物拜年九宫格表情包；2. 宠物绝育证书生成、回显与档案联动）
- **生产基准 URL**：`https://chongxi.cloud`
- **鉴权方式**：用户端写/查接口统一携带 `Authorization: Bearer <miniprogram_token>`

---

## 一、宠物拜年九宫格表情包（完全复用现有九宫格链路）

保持原九宫格生图、轮询、透明 PNG 与 `with_caption` 协议完全不变，仅新增独立新春拜年风格 `pet-new-year`（不污染日常 `pet-attitude` 词库），底层固定走豆包 `doubao-seedream-5-5-261028`。

### 1. 元数据探测（`GET /api/miniprogram/image-generations/prompts`）

- 无需登录，返回中的 `badge_styles` 新增条目：
```json
{
  "id": "pet-new-year",
  "name": "宠物拜年表情包",
  "available": true
}
```

### 2. 提交拜年九宫格任务（`POST /api/miniprogram/image-generations`）

- **Content-Type**：`multipart/form-data`
- **鉴权**：`Authorization: Bearer <miniprogram_token>`

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `image` | file | **是** | 宠物参考照片（JPG / PNG，≤ 10MB） |
| `style` | string | **是** | 固定传 `pet-new-year` |
| `request_id` | string | **是** | 16~64 位幂等键 `[a-zA-Z0-9_-]{16,64}` |
| `with_caption` | string | 否 | `true`（默认，带拜年文案）或 `false`（无文字透明九宫格） |

> 注意：`style=pet-new-year` 不可与 `prompt`、`play`、`passcode` 同时传入。

### 3. 轮询结果（`GET /api/miniprogram/image-generations/<task_id>`）

与 `style=pet-attitude` 返回结构完全一致，成功后 `item.emoji_items` 返回 9 张透明背景静态 PNG：

```json
{
  "ok": true,
  "item": {
    "id": "4e1c2b3a9f8e7d6c5b4a321098765432",
    "status": "succeeded",
    "image_url": null,
    "error": null,
    "input_image_url": "/api/miniprogram/image-generations/4e1c2b3a9f8e7d6c5b4a321098765432/input-image",
    "emoji_items": [
      {
        "caption": "给您拜年啦",
        "png_url": "/api/miniprogram/moment-images/...",
        "gif_url": "/api/miniprogram/moment-images/..."
      }
    ]
  }
}
```

> 后端内置 12 组拜年主题动作与词汇（拜年作揖、讨要红包、招财进宝、干饭加餐、福气满满、岁岁平安、傲娇发福、守岁犯困、欢呼过年、贴贴拜年、吃瓜拜年、开工大吉），每次随机抽取 9 组生成，自动校验无乱码并做透明抠图排字。

---

## 二、宠物绝育证书生成与存储（同步渲染高清图）

对应「我的宠物 → 生成证书 · 绝育证书」流程。由后端同步渲染 `960×1200` 复古羊皮纸风格高清证书 PNG 并落库，同时自动将对应宠物档案的 `neutered` 同步置为 `true` 并写入 `neutered_date`。

### 前端典型调用时序

1. **进入「生成证书」页**：
   - 并行调用 `GET /api/miniprogram/cat-profiles`（拿宠物列表，含头像与 `neutered_date`）、`GET /api/miniprogram/pet-certificates/types`（拿证书类型选项）与 `GET /api/miniprogram/pet-certificates`（若该宠物已生成过证书，可直接回显历史日期与证书图）。
2. **点击「生成证书」**：
   - 调用 `POST /api/miniprogram/pet-certificates`，传入 `profile_id`、`event_date`、`certificate_type: "neuter"`。
   - 接口同步返回渲染好的高清证书 `certificate.image_url`，前端跳转「证书预览」页展示，并支持 `wx.downloadFile` + `wx.saveImageToPhotosAlbum` 保存到相册。
3. **点击「修改信息」重新生成**：
   - 修改宠物或绝育日期后再次调用 `POST /api/miniprogram/pet-certificates`：
     - 同一只宠物（同 `profile_id + certificate_type`）会覆盖更新最新证书图和日期（返回 `200 OK`, `created: false`）；
     - 切换为另一只宠物则会为该宠物创建独立证书（返回 `201 Created`, `created: true`）。

---

### 1. 查询可选证书类型（公开）

- **路径**：`GET /api/miniprogram/pet-certificates/types`
- **鉴权**：无需登录

#### 响应示例（`200 OK`）

```json
{
  "ok": true,
  "items": [
    {
      "id": "neuter",
      "name": "绝育证书",
      "headline": "绝育证书",
      "award_text": "勇敢完成绝育手术，荣获勇气勋章",
      "disclaimer": "仅供纪念，不作为医疗证明",
      "date_label": "绝育日期"
    }
  ]
}
```

---

### 2. 生成 / 更新宠物绝育证书

- **路径**：`POST /api/miniprogram/pet-certificates`
- **鉴权**：`Authorization: Bearer <miniprogram_token>`

#### 请求体（JSON）

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `profile_id` | string | **是** | 宠物档案 ID（32 位小写十六进制，兼容别名 `pet_id`）；后端校验归属当前用户 |
| `event_date` | string | **是** | 绝育日期，推荐 `YYYY-MM-DD`（兼容 `neutered_date` 字段名及 `YYYY年M月D日` 格式） |
| `certificate_type` | string | 否 | 证书类型，默认 `neuter`（亦兼容传 `绝育证书`） |
| `pet_name` | string | 否 | 可选覆盖展示的宠物昵称（不传则自动读取宠物档案中的 `name`） |

#### 响应示例（首次创建 `201 Created`，修改重生成 `200 OK`）

```json
{
  "ok": true,
  "created": true,
  "certificate": {
    "id": "8a7b6c5d4e3f20198a7b6c5d4e3f2019",
    "user_id": "u_demo_001",
    "profile_id": "11223344556677889900aabbccddeeff",
    "certificate_type": "neuter",
    "certificate_type_name": "绝育证书",
    "pet_name": "奶糖",
    "pet_avatar_url": "/api/miniprogram/pet-images/aabbccdd...",
    "event_date": "2026-12-18",
    "event_date_text": "2026 年 12 月 18 日",
    "neutered_date": "2026-12-18",
    "image_url": "/api/miniprogram/moment-images/99887766...",
    "award_text": "勇敢完成绝育手术，荣获勇气勋章",
    "disclaimer": "仅供纪念，不作为医疗证明",
    "created_at": "2026-12-22T04:10:00",
    "updated_at": "2026-12-22T04:10:00"
  }
}
```

#### 联动说明
- 生成 `neuter` 证书后，后端会自动更新对应 `miniprogram_cat_profile`：`neutered = true`、`neutered_date = event_date`。
- 宠物档案接口（`GET / PUT / POST /api/miniprogram/cat-profiles`）亦已同步支持读写 `neutered_date`（`YYYY-MM-DD`）字段。
- 若宠物档案未上传头像，证书圆形头像区会自动渲染内置萌宠占位头像，不会报错。

#### 常见错误码

| HTTP 状态码 | 场景 |
| --- | --- |
| `400` | `profile_id` 格式错误、`event_date` 缺失或日期格式非法、`certificate_type` 不支持 |
| `401` | 未登录或 Bearer token 失效 |
| `404` | 宠物档案不存在、已删除或不属于当前用户 |

---

### 3. 查询当前用户的证书列表

- **路径**：`GET /api/miniprogram/pet-certificates`
- **鉴权**：`Authorization: Bearer <miniprogram_token>`
- **Query 参数**：
  - `profile_id`（可选，兼容 `pet_id`）：按宠物筛选
  - `certificate_type`（可选）：按证书类型筛选（如 `neuter`）
  - `limit`（可选，默认 `50`，范围 `1~100`）

#### 响应示例（`200 OK`）

```json
{
  "ok": true,
  "items": [
    {
      "id": "8a7b6c5d4e3f20198a7b6c5d4e3f2019",
      "profile_id": "11223344556677889900aabbccddeeff",
      "certificate_type": "neuter",
      "pet_name": "奶糖",
      "event_date": "2026-12-18",
      "image_url": "/api/miniprogram/moment-images/99887766..."
    }
  ]
}
```

---

### 4. 查询单张证书详情

- **路径**：`GET /api/miniprogram/pet-certificates/<cert_id>`
- **鉴权**：`Authorization: Bearer <miniprogram_token>`
- **响应**：`200 OK` 返回 `{"ok": true, "certificate": {...}}`；不存在或非本人证书返回 `404`。

---

## 三、联调 `curl` 示例

```bash
# 1. 提交宠物拜年九宫格表情包
curl -X POST "https://chongxi.cloud/api/miniprogram/image-generations" \
  -H "Authorization: Bearer <USER_TOKEN>" \
  -F "image=@/path/to/pet.jpg" \
  -F "style=pet-new-year" \
  -F "request_id=newyear_emoji_0001"

# 2. 获取证书类型
curl "https://chongxi.cloud/api/miniprogram/pet-certificates/types"

# 3. 生成宠物绝育证书
curl -X POST "https://chongxi.cloud/api/miniprogram/pet-certificates" \
  -H "Authorization: Bearer <USER_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{
    "profile_id": "11223344556677889900aabbccddeeff",
    "certificate_type": "neuter",
    "event_date": "2026-12-18"
  }'
```
