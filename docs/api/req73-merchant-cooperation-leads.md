# 需求 73：商家招商合作信息提交与后端运营平台管理接口

- **对应需求**：宠析需求池 #73（1. 确保商家招商页 `https://chongxi.cloud/merchant-cooperation.html` 提交的信息可靠保存；2. 后端运营平台 `https://chongxi.cloud/pipeline-review.html#merchant-lead` 可查看、筛选、跟进并一键转入商家认证）
- **生产基准 URL**：`https://chongxi.cloud`

---

## 一、公开提交接口（招商页表单调用）

### `POST /api/merchant-leads`

- **鉴权**：无需登录（公开提交）
- **Content-Type**：`application/json`（请求体上限 16KB）
- **限流与去重**：
  - 同一商家完整提交内容 24 小时内自动幂等去重，返回已有 `id`；
  - 反向代理（Nginx `X-Real-IP` / `X-Forwarded-For`）下按真实访客 IP 隔离限流，单 IP 每小时最多新增 10 条（避免多商家共享本机代理地址误触发 429）。

#### 请求体（JSON）

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `company` | string | **是** | 商家名称（1~100 字） |
| `contact` | string | **是** | 联系人（1~50 字） |
| `phone` | string | **是** | 11 位大陆手机号（自动清洗空格、短横线与 `+86` 前缀） |
| `category` | string | **是** | 经营品类：`宠物食品` / `宠物用品` / `宠物服务` / `其他` |
| `merchant_type` | string | 否 | 商家类型：`brand`（品牌方 / 渠道商）或 `store`（线下门店）；省略时后端也会自动从 `message` 前缀 `【品牌方 / 渠道商】`/`【线下门店】` 解析 |
| `message` | string | 否 | 合作需求描述（最多 1000 字） |
| `consent` | boolean | **是** | 必须为 `true`（同意为本次合作联系） |

#### 响应示例（`201 Created`）

```json
{
  "ok": true,
  "id": "9f8e7d6c5b4a3210fedcba9876543210"
}
```

#### 错误码
- `400`：必填项缺失、手机号格式非法、品类非法或未勾选同意
- `413`：提交内容超过 16KB
- `415`：未使用 `application/json`
- `429`：同一客户端 IP 1 小时内提交超过 10 条
- `503`：存储异常

---

## 二、运营后台管理接口（`pipeline-review.html` 使用）

> **鉴权方式**（二选一）：
> 1. 浏览器登录宠析工作台管理员会话（`data_admin` / `member`）
> 2. 请求头携带 `X-Admin-Token: <MINIPROGRAM_ADMIN_TOKEN>`

### 1. 查询与筛选招商线索列表

- **路径**：`GET /api/admin/merchant-leads`
- **Query 参数**（均可选）：
  - `q`：模糊搜索关键词（匹配商家名称 / 联系人 / 手机号 / 合作需求 / 运营备注）
  - `merchant_type`：`brand` / `store`
  - `category`：`宠物食品` / `宠物用品` / `宠物服务` / `其他`
  - `status`：`pending`（待跟进） / `contacted`（已联系） / `onboarded`（已入驻） / `archived`（已归档）
  - `page`（默认 `1`）、`page_size`（默认 `20`，最大 `100`）
  - `limit`（旧版兼容参数，未传筛选/分页参数时生效，默认 `100`，最大 `500`）

#### 响应示例（`200 OK`）

```json
{
  "ok": true,
  "total": 2,
  "page": 1,
  "page_size": 20,
  "counts": {
    "all": 2,
    "pending": 1,
    "contacted": 1,
    "onboarded": 0,
    "archived": 0
  },
  "items": [
    {
      "id": "9f8e7d6c5b4a3210fedcba9876543210",
      "company": "星宠品牌",
      "contact": "李经理",
      "phone": "13800138000",
      "category": "宠物食品",
      "merchant_type": "brand",
      "merchant_type_label": "品牌方 / 渠道商",
      "message": "【品牌方 / 渠道商】希望入驻试吃活动",
      "clean_message": "希望入驻试吃活动",
      "status": "contacted",
      "status_label": "已联系",
      "note": "已加微信约下周寄样",
      "consent": true,
      "consent_version": "merchant-contact-v1",
      "source": "merchant-cooperation",
      "created_at": 1798000000,
      "created_at_text": "2026-12-23 14:20:00",
      "updated_at": 1798000500,
      "updated_at_text": "2026-12-23 14:28:20",
      "updated_by": "管理员"
    }
  ]
}
```

### 2. 更新线索跟进状态与运营备注

- **路径**：`PATCH /api/admin/merchant-leads/<lead_id>`
- **请求体（JSON，至少传一个字段）**：
  - `status`：`pending` / `contacted` / `onboarded` / `archived`
  - `note`：运营跟进备注（最长 500 字）

#### 响应示例（`200 OK`）

```json
{
  "ok": true,
  "item": {
    "id": "9f8e7d6c5b4a3210fedcba9876543210",
    "status": "contacted",
    "status_label": "已联系",
    "note": "已加微信约下周寄样",
    "updated_at_text": "2026-12-23 14:28:20",
    "updated_by": "管理员"
  }
}
```

---

## 三、后端运营平台页面入口

- **后台路径**：`https://chongxi.cloud/pipeline-review.html#merchant-lead`（工作台 →「宠析数据生产线」→ 顶部「招商合作线索」Tab）
- **支持功能**：
  1. 顶部实时汇总：总线索 / 待跟进 / 已联系 / 已入驻 / 已归档
  2. 多条件筛选与搜索 + 分页浏览
  3. 点击「跟进」弹出状态与备注编辑框并保存
  4. 点击「转去认证」自动跳转「商家认证」Tab 并预填手机号与商家类型，打通招商入驻闭环
