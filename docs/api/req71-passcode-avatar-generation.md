# 需求 71：自定义头像口令触发与生图接口文档

- **对应需求**：宠析需求池 #71（自定义头像改为输入口令模式，如输入「春节口令」，由后端触发对应主题 prompt 生成头像/徽章图，prompt 组织方式参考九宫格模块进行母版 + 主题池抽象解耦）
- **生产基准 URL**：`https://chongxi.cloud`
- **关联原文档**：基础生图、轮询与原图读取契约见 [../miniprogram-image-generation.md](../miniprogram-image-generation.md)

---

## 一、改动总览（给前端的 3 个关键变化）

1. **新增口令校验接口（免登录可调）**：`POST /api/miniprogram/image-generations/passcodes/validate`
   - 用于用户输入口令后即时校验口令是否有效、展示主题名称/说明，**不会向前端暴露任何底层 prompt 文本**，也不暴露未公开口令列表。
2. **生图提交接口新增 `passcode` 表单字段**：`POST /api/miniprogram/image-generations`
   - 推荐前端在口令模式下直接传 `passcode=春节口令`（此时无需传 `prompt`、`style`、`play`）。
   - **无缝向后兼容**：如果旧版或过渡版前端仍把口令填在 `prompt` 字段提交（且未传 `style`/`play`），只要命中有效口令，后端也会自动走口令母版扩写与防刷限流逻辑。
3. **配置探测接口新增 `passcode_mode_enabled` 字段**：`GET /api/miniprogram/image-generations/prompts`
   - 返回新增 `"passcode_mode_enabled": true`，便于前端灰度/开关识别。

---

## 二、接口详情

### 1. 校验口令是否有效（新增）

- **路径**：`POST /api/miniprogram/image-generations/passcodes/validate`
- **鉴权**：无需登录（公开只读）
- **请求体（JSON）**：

```json
{
  "passcode": "春节口令"
}
```

#### 响应示例（`200 OK`）

- 口令有效：

```json
{
  "ok": true,
  "valid": true,
  "passcode_id": "spring-festival",
  "theme_name": "新春贺岁",
  "description": "国潮新春主题宠物专属头像与58mm徽章图",
  "provider": "seedream"
}
```

- 口令无效 / 活动未开始或已过期：

```json
{
  "ok": true,
  "valid": false,
  "error": "口令无效或活动已结束"
}
```

> 说明：匹配时自动忽略首尾/中间空格与英文大小写；当前内置首批口令 `春节口令`（兼容别名：`春节`、`新年口令`、`新春口令`、`马年春节`、`过年口令`）。

---

### 2. 口令提交生图任务（增强既有接口）

- **路径**：`POST /api/miniprogram/image-generations`
- **鉴权**：`Authorization: Bearer <miniprogram_token>`
- **Content-Type**：`multipart/form-data`

#### 表单字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `image` | file | **是** | 宠物参考照片（JPG / PNG，≤ 10MB） |
| `request_id` | string | **是** | 16~64 位幂等键 `[a-zA-Z0-9_-]{16,64}` |
| `passcode` | string | **口令模式必填** | 用户输入的口令，如 `春节口令`。不能与 `style` / `play` 同时传 |
| `prompt` | string | 兼容模式可选 | 传了 `passcode` 时可不传；未传 `passcode` 但 `prompt` 恰好命中有效口令时也会自动展开为对应口令主题 |

#### 响应示例（`202 Accepted`）

```json
{
  "ok": true,
  "item": {
    "id": "4e1c2b3a9f8e7d6c5b4a321098765432",
    "status": "pending",
    "image_url": null,
    "error": null,
    "input_image_url": "/api/miniprogram/image-generations/4e1c2b3a9f8e7d6c5b4a321098765432/input-image"
  }
}
```

#### 任务轮询（保持不变）

- 调用 `GET /api/miniprogram/image-generations/<task_id>`（带 `Authorization: Bearer <token>`）
- 轮询至 `item.status == "succeeded"`，读取 `item.image_url` 渲染头像结果；失败时读取 `item.error`。
- 注意：响应中**不会返回**后端拼接后的完整 prompt。

#### 常见错误码

| HTTP 状态码 | 场景 |
| --- | --- |
| `400` | 口令无效或已过期、`passcode` 与 `style`/`play` 互斥冲突、图片/request_id 不合法、同 `request_id` 换了照片或口令 |
| `401` | 未登录或 token 失效 |
| `429` | 已有进行中任务、并发槽满、或触发单用户 24 小时口令生图上限（默认 10 次/人/24h） |
| `503` | 对应上游生图通道未配置密钥或暂不可用 |

---

### 3. 获取生图元数据（增强字段）

- **路径**：`GET /api/miniprogram/image-generations/prompts`
- **鉴权**：无需登录
- **新增字段**：`"passcode_mode_enabled": true`

---

## 三、后端 Prompt 架构与生图通道切换说明（运维 / 后续扩口令）

参照九宫格模块（`services/pet_emoji_prompt.txt` + `services/miniprogram_pet_emoji.py`），口令生图已做完全解耦：

1. **稳定母版**：`services/pet_passcode_prompt.txt`
   - 固化宠物身份强一致（品种、毛色斑纹、耳型瞳色、五官比例不漂移）与 1:1 头像 / 58mm 圆形徽章中心安全区构图规范。
2. **可配置口令主题库**：`services/pet_passcode_library.json`（支持环境变量 `MINIPROGRAM_PASSCODE_LIBRARY_PATH` 指定外部 JSON，新增节日/活动口令无需改业务代码）
   - 每个口令条目支持：`id`、`passcode`、`aliases`、`theme_name`、`description`、`active`、`starts_at`/`ends_at`、`daily_limit`、`scenes`（多子场景随机抽取保证出图丰富度）、`captions`、`show_caption`、`provider`。
3. **生图通道（`seedream` 默认 / `chengwu` 可切）**：
   - `provider: "seedream"`（**当前默认**）：走生产已验证稳定的 `doubao-seedream-5-5-261028` 图生图链路，直接接收完整编排后的中文主题 prompt，出图稳定可控。
   - `provider: "chengwu"`（**已预留并对接**）：走 `POST https://www.chengwuos.shop/v1/templates/pet-badge`（`services/chengwu_pet_badge.py::submit_prompt`），通过 `chengwu_mode`（`prompt` / `style`）控制提交 `prompt` + 可选 `style` 或仅 `style`。如需切到成物通道，只需在环境变量配置 `MINIPROGRAM_PASSCODE_PROVIDER=chengwu`（或修改 `pet_passcode_library.json` 中对应口令的 `provider` 字段）即可无缝切换，**前端接口完全无感**。
   - 每日每用户限流默认 `10` 次（可用 `MINIPROGRAM_PASSCODE_DAILY_LIMIT` 覆盖）。

---

## 四、联调 `curl` 示例

```bash
# 1. 校验口令
curl -X POST "https://chongxi.cloud/api/miniprogram/image-generations/passcodes/validate" \
  -H "Content-Type: application/json" \
  -d '{"passcode": "春节口令"}'

# 2. 提交口令生图
curl -X POST "https://chongxi.cloud/api/miniprogram/image-generations" \
  -H "Authorization: Bearer <USER_TOKEN>" \
  -F "image=@/path/to/pet.jpg" \
  -F "passcode=春节口令" \
  -F "request_id=passcode_20261216_0001"

# 3. 轮询生图结果
curl "https://chongxi.cloud/api/miniprogram/image-generations/<TASK_ID>" \
  -H "Authorization: Bearer <USER_TOKEN>"
```
