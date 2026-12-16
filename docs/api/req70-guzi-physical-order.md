# 需求 70：活动通用收货/取货地址 & 谷子/冰箱贴实物制作申领接口

- **对应需求**：宠析需求池 #70（支持用户上传或选中生成的图片，选择实物类型为谷子徽章或冰箱贴，提交联系方式与寄送地址；同时提供按「活动 + 用户」维度的通用地址保存与回显能力）
- **生产基准 URL**：`https://chongxi.cloud`
- **鉴权方式**：
  - 用户端接口：`Authorization: Bearer <miniprogram_token>`
  - 运营端接口：`X-Admin-Token: <MINIPROGRAM_ADMIN_TOKEN>`

---

## 一、前端典型调用时序

1. **进入活动/申领页回显地址**：调用 `GET /api/miniprogram/activity/<activity_id>/address`，若 `exists: true` 则用 `address` 预填表单。
2. **单独保存/修改地址**（可选）：调用 `PUT /api/miniprogram/activity/<activity_id>/address`（也兼容 `POST`）。
3. **提交实物制作单**：调用 `POST /api/miniprogram/guzi/orders`：
   - 传 `image_task_id`（生图任务 ID）或 `image_url`（或两者都传）。若只传 `image_task_id`，后端自动校验任务归属当前用户并解析已生成的 `image_url`。
   - 传 `product_type`：`badge`（谷子徽章）或 `fridge_magnet`（冰箱贴）。
   - 地址支持**两种传法**：
     - 方式 A：直接随单传地址字段（平铺或放在 `address` 对象中）；如果同时带了 `activity_id > 0`，后端会自动同步写入活动地址表，下次进入即可回显。
     - 方式 B：不传地址字段，只传 `activity_id > 0`，后端自动继承该用户在该活动下已保存的地址快照。
   - 强烈建议每次提交生成唯一 `request_id`（8~64 位字母数字下划线短横线），防止弱网连点重复下单；相同 `(user_id, request_id)` 重试直接幂等返回原订单（HTTP `200`, `created: false`）。
4. **查看我的申领记录**：调用 `GET /api/miniprogram/guzi/orders` 或 `GET /api/miniprogram/guzi/orders/<order_id>`。

---

## 二、活动通用地址接口（按 `activity_id + user_id` 读写）

### 1. 保存 / 更新活动地址

- **路径**：`PUT /api/miniprogram/activity/<activity_id>/address`（兼容 `POST`）
- **鉴权**：`Authorization: Bearer <token>`
- **路径参数**：
  - `activity_id`（正整数，如 `1001`）

#### 请求体（JSON）

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `store_type` | string | 否 | 门店/渠道类型（最长 32 字，如 `pickup`、`delivery`、`pet_shop`） |
| `store_name` | string | 否 | 门店名称（最长 128 字） |
| `province` | string | **是** | 省/直辖市（最长 64 字） |
| `city` | string | **是** | 城市（最长 64 字） |
| `district` | string | 否 | 区/县（最长 64 字） |
| `detail_address` | string | **是** | 详细地址（最长 255 字；兼容别名 `address`） |
| `recipient_name` | string | **是** | 收件人/联系人姓名（最长 64 字；兼容别名 `name`） |
| `phone` | string | **是** | 联系电话：11 位大陆手机号（支持 `+86`/空格自动清洗）或区号座机（兼容别名 `mobile`、`contact`） |

#### 响应示例（`200 OK`）

```json
{
  "ok": true,
  "address": {
    "id": 12,
    "activity_id": 1001,
    "user_id": "u_demo_001",
    "store_type": "delivery",
    "store_name": "",
    "province": "北京市",
    "city": "北京市",
    "district": "朝阳区",
    "detail_address": "望京SOHO T1 1201",
    "recipient_name": "张三",
    "phone": "13800138000",
    "created_at": "2026-12-16T05:20:00",
    "updated_at": "2026-12-16T05:20:00"
  }
}
```

### 2. 读取活动地址

- **路径**：`GET /api/miniprogram/activity/<activity_id>/address`
- **鉴权**：`Authorization: Bearer <token>`

#### 响应示例（`200 OK`）

- 已有地址：
```json
{
  "ok": true,
  "exists": true,
  "address": {
    "id": 12,
    "activity_id": 1001,
    "user_id": "u_demo_001",
    "store_type": "delivery",
    "store_name": "",
    "province": "北京市",
    "city": "北京市",
    "district": "朝阳区",
    "detail_address": "望京SOHO T1 1201",
    "recipient_name": "张三",
    "phone": "13800138000",
    "created_at": "2026-12-16T05:20:00",
    "updated_at": "2026-12-16T05:20:00"
  }
}
```
- 尚未保存过地址：
```json
{
  "ok": true,
  "exists": false,
  "address": null
}
```

---

## 三、谷子 / 冰箱贴实物制作申领接口（用户端）

### 1. 提交实物制作申领单

- **路径**：`POST /api/miniprogram/guzi/orders`
- **鉴权**：`Authorization: Bearer <token>`

#### 请求体（JSON）

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `product_type` | string | **是** | 实物类型：`badge`（谷子徽章）或 `fridge_magnet`（冰箱贴）；亦兼容 `guzi`/`谷子`/`徽章`→`badge`、`magnet`/`冰箱贴`→`fridge_magnet` |
| `image_task_id` | string | 条件必填 | 生图任务 ID（32 位小写十六进制）。与 `image_url` 至少填一个；若传入，后端校验该任务属于当前用户 |
| `image_url` | string | 条件必填 | 待制作图片 URL。仅允许 `/api/miniprogram/...` 相对路径，或 `chongxi.cloud` / 阿里云 OSS 的 `https://` 链接 |
| `request_id` | string | 推荐 | 幂等键（8~64 位 `[A-Za-z0-9_-]`），不传时后端自动生成 |
| `activity_id` | int | 否 | 关联活动 ID（默认 `0`）。传入正整数时支持继承已保存活动地址，或自动把本次地址回写至活动地址表 |
| `address` | object | 否 | 可选嵌套地址对象（结构同上方地址保存接口）；也可直接将 `province`/`city`/`district`/`detail_address`/`recipient_name`/`phone`/`store_type`/`store_name` 平铺在顶层 |
| `remark` | string | 否 | 制作备注（最长 255 字） |

#### 响应示例

- **首次创建（`201 Created`）**：

```json
{
  "ok": true,
  "created": true,
  "order": {
    "id": "9f8e7d6c5b4a3210fedcba9876543210",
    "user_id": "u_demo_001",
    "activity_id": 1001,
    "request_id": "order_20261216_001",
    "product_type": "fridge_magnet",
    "product_type_label": "冰箱贴",
    "image_task_id": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
    "image_url": "/api/miniprogram/moment-images/demo_badge.jpg",
    "store_type": "delivery",
    "store_name": "",
    "province": "北京市",
    "city": "北京市",
    "district": "朝阳区",
    "detail_address": "望京SOHO T1 1201",
    "recipient_name": "张三",
    "phone": "13800138000",
    "remark": "希望边缘裁切居中",
    "status": "submitted",
    "tracking_no": null,
    "created_at": "2026-12-16T05:25:00",
    "updated_at": "2026-12-16T05:25:00"
  }
}
```

- **同 `request_id` 重复提交（`200 OK`）**：返回 `created: false` 与已存在的 `order`。

#### 常见错误码

| HTTP 状态码 | 场景 |
| --- | --- |
| `400` | 缺少必填字段、`product_type` 非法、手机号格式不正确、`image_url` 非白名单域名、缺少地址且无已存活动地址 |
| `401` | 未登录或 Bearer token 失效 |
| `403` | `image_task_id` 不存在或不属于当前登录用户 |

### 2. 查询当前用户的制作单列表

- **路径**：`GET /api/miniprogram/guzi/orders`
- **鉴权**：`Authorization: Bearer <token>`
- **Query 参数**：
  - `status`（可选）：`submitted` / `producing` / `shipped` / `completed` / `cancelled`
  - `limit`（可选）：默认 `20`，范围 `1~100`

#### 响应示例（`200 OK`）

```json
{
  "ok": true,
  "items": [
    {
      "id": "9f8e7d6c5b4a3210fedcba9876543210",
      "product_type": "fridge_magnet",
      "product_type_label": "冰箱贴",
      "status": "submitted",
      "tracking_no": null,
      "...": "..."
    }
  ]
}
```

### 3. 查询单笔制作单详情

- **路径**：`GET /api/miniprogram/guzi/orders/<order_id>`
- **鉴权**：`Authorization: Bearer <token>`
- **响应**：`200 OK` 返回 `{"ok": true, "order": {...}}`；不存在或非本人订单返回 `404`。

---

## 四、运营端管理接口（履约导出 & 物流回填）

> 鉴权头：`X-Admin-Token: <MINIPROGRAM_ADMIN_TOKEN>`

### 1. 分页查询全部制作订单

- **路径**：`GET /api/miniprogram/admin/guzi/orders`
- **Query 参数**：
  - `status`（可选）：`submitted` / `producing` / `shipped` / `completed` / `cancelled`
  - `product_type`（可选）：`badge` / `fridge_magnet`
  - `activity_id`（可选）：按活动筛选
  - `limit`（可选，默认 `50`，最大 `200`）
  - `offset`（可选，默认 `0`）

#### 响应示例（`200 OK`）

```json
{
  "ok": true,
  "total": 1,
  "limit": 50,
  "offset": 0,
  "items": [ { "...": "..." } ]
}
```

### 2. 更新订单状态与物流单号

- **路径**：`PATCH /api/miniprogram/admin/guzi/orders/<order_id>`
- **请求体（JSON，至少传一个字段）**：
  - `status`：`submitted` / `producing` / `shipped` / `completed` / `cancelled`
  - `tracking_no`：物流单号（字符串，传空串清空）
  - `remark`：备注（最长 255 字）

#### 订单状态枚举

| 状态值 | 含义 |
| --- | --- |
| `submitted` | 已提交，待制作 |
| `producing` | 制作中 |
| `shipped` | 已发货（配合 `tracking_no`） |
| `completed` | 已完成 |
| `cancelled` | 已取消 |

---

## 五、数据表结构（自动幂等建表）

- `miniprogram_activity_address`：唯一键 `(activity_id, user_id)`
- `miniprogram_guzi_order`：主键 `id (CHAR(32))`，唯一幂等键 `(user_id, request_id)`，完整保留提交时的收货地址快照，避免用户后续修改地址影响已下单履约。

---

## 六、联调 `curl` 示例

```bash
# 1. 保存活动 1001 地址
curl -X PUT "https://chongxi.cloud/api/miniprogram/activity/1001/address" \
  -H "Authorization: Bearer <USER_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{
    "store_type": "delivery",
    "province": "北京市",
    "city": "北京市",
    "district": "朝阳区",
    "detail_address": "望京SOHO T1 1201",
    "recipient_name": "张三",
    "phone": "13800138000"
  }'

# 2. 提交冰箱贴制作单（复用活动 1001 已存地址）
curl -X POST "https://chongxi.cloud/api/miniprogram/guzi/orders" \
  -H "Authorization: Bearer <USER_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{
    "activity_id": 1001,
    "request_id": "order_20261216_001",
    "product_type": "fridge_magnet",
    "image_url": "/api/miniprogram/moment-images/demo_badge.jpg",
    "remark": "希望居中"
  }'
```
