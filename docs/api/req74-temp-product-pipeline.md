# 需求 74：临时商品库数据处理流程与统一对比接口文档

> 对应需求池 **#74**（管家模块）  
> 适用对象：小程序前端（Kevin-FE）、管家对话流、产品对比页  
> 生产基准域名：`https://chongxi.cloud`

---

## 1. 业务变更总览

为了解决此前「用户上传配料表后因品牌/产品/原料待人工审核而阻塞对比」的问题，后端新增了**与正式商品库完全物理隔离的临时商品库数据处理流程**，同时最大化复用现有接口：

1. **上传配料表不再强制填写品牌名和产品名**（均改为选填），减少上传门槛。
2. OCR 识别并清洗生成配方指纹后：
   - **唯一命中正式配方指纹库** → 直接返回正式标准化产品（`product_source_type="formal_matched"`，`catalog_key="formula:<id>"`），复用正式计算结果。
   - **未命中（或存在多品同指纹）** → 进入**隔离的临时配方指纹库**（命中已有临时指纹且计算结果仍有效时直接复用；否则创建临时指纹并通过统一计算引擎即时出分）。
3. **品牌/产品名补全与独立兜底规则**：
   - 优先保留用户手填或 OCR 识别出的名称；用户可手动补填、修改或跳过。
   - **分别填充缺失项**：品牌为空填 `临时商品`，产品名为空填 `临时商品`，两项都为空时均填 `临时商品`；已有的一项原样保留。
4. **虚拟标准原料粗匹配**：未命中正式标准原料库的原料会自动生成 `VSTD_*` 虚拟标准原料 ID 并关联真实原料大类（如 `鸡肉类`、`鱼类/海洋蛋白类`、`动物油脂类`、`根茎/淀粉类`、`益生元/可发酵纤维类` 等），保证一次性通过统一计算引擎，且**绝不写入正式商品库或审核队列**。
5. **统一对比展示**：临时商品与正式商品库产品共用同一套六维画像与对比接口（`POST /api/cat-food-compare/compare` 与管家对话流），支持临时商品 vs 正式商品 1:1 对比。

---

## 2. 接口清单（复用优先）

| 方法与路径 | 说明 | 鉴权 | 变更类型 |
| --- | --- | --- | --- |
| `POST /api/miniprogram/food-submissions` | 上传配料表图片（`brand_name`、`product_name` 改为选填） | `Authorization: Bearer <token>` | **复用并放宽** |
| `GET /api/miniprogram/food-submissions/<submission_id>/status` | 轮询分析进度与是否可对比 | `Authorization: Bearer <token>` | **复用并增强** |
| `GET /api/miniprogram/food-submissions/<submission_id>` | 获取单条记录详情、识别结果、计算画像与虚拟原料明细 | `Authorization: Bearer <token>` | **复用并增强** |
| `GET /api/miniprogram/food-submissions` | 获取当前用户的上传/投稿记录列表 | `Authorization: Bearer <token>` | **复用并增强** |
| `PATCH /api/miniprogram/food-submissions/<submission_id>` | 补全、修改或跳过品牌名与产品名 | `Authorization: Bearer <token>` | **新增子动作** |
| `GET /api/miniprogram/temp-products` | 获取当前用户的临时商品/命中正式商品记录列表（用于对比选品） | `Authorization: Bearer <token>` | **新增** |
| `POST /api/cat-food-compare/compare` | 双产品统一对比（新增支持临时商品 vs 正式商品） | 沿用现有 | **复用并增强** |

---

## 3. 接口详细契约

### 3.1 上传配料表图片（复用 `POST /api/miniprogram/food-submissions`）

- **Content-Type**：`multipart/form-data`
- **请求字段**：
  - `images`（或 `image`）：**必填**，1～3 张图片，单张 ≤ 10MB，总计 ≤ 30MB
  - `brand_name`（或 `brand`）：**选填**（以前必填，现可不传或传空字符串 `""`）
  - `product_name`：**选填**（以前必填，现可不传或传空字符串 `""`）
  - `remark`：选填，备注
- **成功响应（HTTP `202`）**：返回 `{ "ok": true, "item": { ... } }`，结构与现有接口完全兼容，新增字段见 3.3 节。

---

### 3.2 轮询分析状态（复用 `GET /api/miniprogram/food-submissions/<submission_id>/status`）

- **响应示例（HTTP `200`）**：

```json
{
  "ok": true,
  "item": {
    "id": "a1b2c3d4e5f6...",
    "revision": "f8c9...",
    "processing_status": "done",
    "processing_stage": "分析完成",
    "result_available": true,
    "result_id": "temp:12",
    "result_stage": "temporary",
    "result_updating": false,
    "is_processing": false,
    "needs_refresh": false,
    "is_temporary": true,
    "product_source_type": "temporary",
    "temp_fingerprint_id": "TF_9A1B2C3D4E5F6789",
    "display_brand": "临时商品",
    "display_product_name": "无谷鸡肉配方"
  }
}
```

- **前端轮询建议**：当 `needs_refresh === false` 且 `result_available === true` 时停止轮询，拉取详情或直接进入命名补全/对比展示。
- 若命中正式商品库：`product_source_type === "formal_matched"`、`is_temporary === false`、`result_stage === "official"`。

---

### 3.3 获取记录详情（复用 `GET /api/miniprogram/food-submissions/<submission_id>`）

在原有返回字段基础上，新增以下向后兼容字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `product_source_type` | string | `"formal_matched"`（唯一命中正式库）\| `"temporary"`（临时商品库）\| `"pending"` \| `"legacy"` |
| `is_temporary` | boolean | 是否为临时商品库结果 |
| `temp_formula_id` | number \| null | 临时商品库配方 ID（9 亿起，与正式库隔离） |
| `temp_fingerprint_id` | string | 临时配方指纹 ID，如 `"TF_9A1B2C3D4E5F6789"` |
| `catalog_key` | string | 正式命中时为 `"formula:<id>"`；临时商品时为 `"temp_formula:TF_..."` |
| `display_brand` | string | 最终展示品牌名（用户手填 > OCR 识别 > `"临时商品"`） |
| `display_product_name` | string | 最终展示产品名（用户手填 > OCR 识别 > `"临时商品"`） |
| `reused_calculation` | boolean | 本次是否直接复用了已有临时指纹的有效计算结果 |
| `matched_standard_count` | number | 命中正式标准原料库的原料数 |
| `virtual_ingredient_count` | number | 走粗略匹配虚拟出标准原料 ID 的原料数 |
| `virtual_ingredients` | array | 虚拟原料映射明细（`raw_name`、`standard_ingredient_id`、`ingredient_family`、`primary_nutrition_role`、`confidence`） |
| `calculation_result` | object | 含 `portrait`（六维画像）、`features`、`risks`、`nutrition`、`quality_flags` |

---

### 3.4 补全 / 修改 / 跳过品牌与产品名（新增 `PATCH /api/miniprogram/food-submissions/<submission_id>`）

用于流程图「补全品牌名称和产品名称（均选填）→ 分别填充缺失项，保留已有名称」步骤。

- **请求 JSON（字段均可选）**：

```json
{
  "brand_name": "百利",
  "product_name": "",
  "skip": false
}
```

- **行为约定**：
  - `skip: true`：保留已识别或已填写的名称，仅将仍为空的字段填充为 `"临时商品"`。
  - 只传 `brand_name` 不传 `product_name`：更新品牌名，保留原有产品名（若原为空则保持 `"临时商品"`）。
  - 显式传入某项为空字符串 `""`：仅将该项置为 `"临时商品"`，保留另一项已有名称。
  - 两项均为空时，品牌名与产品名均填充为 `"临时商品"`。
- **响应（HTTP `200`）**：返回更新后的完整 `{"ok": true, "item": {...}}`（与 `GET /api/miniprogram/food-submissions/<id>` 一致）。

---

### 3.5 查询用户临时商品列表（新增 `GET /api/miniprogram/temp-products`）

- **Query 参数**：`limit`（选填，默认 50，最大 100）
- **响应示例（HTTP `200`）**：

```json
{
  "ok": true,
  "count": 1,
  "items": [
    {
      "id": "e1f2...",
      "submission_id": "a1b2...",
      "source_type": "temporary",
      "is_temporary": true,
      "temp_formula_id": 900000001,
      "temp_fingerprint_id": "TF_9A1B2C3D4E5F6789",
      "formal_formula_id": null,
      "catalog_key": "temp_formula:TF_9A1B2C3D4E5F6789",
      "brand": "百利",
      "product_name": "临时商品",
      "label": "百利 临时商品",
      "ocr_brand_name": "",
      "ocr_product_name": "",
      "user_brand_name": "百利",
      "user_product_name": "",
      "reused_calculation": false,
      "compare_available": true,
      "result_stage": "temporary",
      "matched_standard_count": 18,
      "virtual_ingredient_count": 3,
      "quality_flags": ["temporary_product", "virtual_ingredient_proxy"],
      "portrait_headline": "蛋白质量较高，纤维支持中低，脂肪负担较低"
    }
  ]
}
```

---

### 3.6 统一产品对比（复用 `POST /api/cat-food-compare/compare`）

原有对比参数（`current_food` / `target_food` / `current_formula_id` / `target_formula_id` 等）完全兼容，**新增支持任意一侧（或两侧）传入临时商品**：

- **新增可选入参**（任意传入一种定位方式即可）：
  - `current_temp_fingerprint_id` / `target_temp_fingerprint_id`（如 `"TF_9A1B2C3D4E5F6789"`）
  - `current_submission_id` / `target_submission_id`（如 `"a1b2c3..."`，自动区分正式命中或临时商品）
  - `current_catalog_key` / `target_catalog_key`（如 `"temp_formula:TF_..."` 或 `"formula:101"`）
  - 或直接将 `"temp_formula:TF_..."` 传入原有的 `current_food` / `target_food` 字段！
- **请求示例（正式库产品 vs 临时商品）**：

```json
{
  "current_food": "蓝氏 猎鸟乳鸽",
  "current_formula_id": "101",
  "target_submission_id": "a1b2c3d4e5f6..."
}
```

- **响应结构**：与原 `/api/cat-food-compare/compare` 完全一致（含 `current_food`、`target_food`、`profile_diff`、`friendly_rows`、`core_diff_explanations`、`tag_diff_summary`、`llm_context`），且在 `current_food` / `target_food` 下新增 `is_temporary`、`temp_fingerprint_id`、`catalog_key` 标识字段。返回的 `llm_context` 可直接透传给 `POST /api/cat-food-compare/summary` 生成 AI 对比总结。

---

## 4. 数据隔离说明

- 临时商品库独立存储在以下 4 张隔离表中：`temp_formula_fingerprint`、`temp_formula_ingredient_mapping`、`temp_formula_calculation_result`、`miniprogram_user_temp_product`。
- 临时商品流程**只读**正式商品库与评分参考池，**不写入**正式品牌表、正式产品表、正式配方表、正式审核候选队列、正式评分宽表及公开商品目录（`catfood_product_catalog`）。
