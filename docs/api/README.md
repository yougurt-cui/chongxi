# 宠析后端接口文档索引（前端联调专用）

> 本文档目录用于给前端（小程序 / H5 / 运营工具）提供标准化接口契约。
> 生产基准域名：`https://chongxi.cloud`

## 近期迭代接口一览

| 需求号 | 模块 | 文档 | 涉及接口 | 状态 |
| --- | --- | --- | --- | --- |
| 需求 74 | 临时商品库隔离处理流程、虚拟原料粗匹配与统一对比 | [req74-temp-product-pipeline.md](./req74-temp-product-pipeline.md) | `POST /api/miniprogram/food-submissions`（品牌/产品改选填）<br>`PATCH /api/miniprogram/food-submissions/<submission_id>`<br>`GET /api/miniprogram/food-submissions/<submission_id>/status`<br>`GET /api/miniprogram/temp-products`<br>`POST /api/cat-food-compare/compare`（支持临时商品 vs 正式商品） | 已上线 |
| 管家质检监控 | 宠物管家回答旁路打分与后台质检监控 | [guardian-answer-eval.md](./guardian-answer-eval.md) | `GET /api/admin/guardian-evals/conversations`<br>`GET /api/admin/guardian-evals/conversations/<id>`<br>`POST /api/admin/guardian-evals/conversations/<id>/evaluate`<br>`POST /api/admin/guardian-evals/run`<br>后台页：`/pipeline-review.html#guardian-eval` | 已上线 |
| 需求 73 | 商家招商合作信息提交与运营后台查看 | [req73-merchant-cooperation-leads.md](./req73-merchant-cooperation-leads.md) | `POST /api/merchant-leads`<br>`GET /api/admin/merchant-leads`<br>`PATCH /api/admin/merchant-leads/<lead_id>`<br>后台页：`/pipeline-review.html#merchant-lead` | 已上线 |
| 需求 72 | 宠物拜年九宫格表情包 & 宠物绝育证书 | [req72-spring-emoji-and-neuter-certificate.md](./req72-spring-emoji-and-neuter-certificate.md) | `POST /api/miniprogram/image-generations`（新增 `style=pet-new-year`）<br>`GET /api/miniprogram/pet-certificates/types`<br>`POST /api/miniprogram/pet-certificates`<br>`GET /api/miniprogram/pet-certificates`<br>`GET /api/miniprogram/pet-certificates/<cert_id>` | 已上线 |
| 需求 71 | 自定义头像口令触发与生图 | [req71-passcode-avatar-generation.md](./req71-passcode-avatar-generation.md) | `POST /api/miniprogram/image-generations/passcodes/validate`<br>`POST /api/miniprogram/image-generations`（新增 `passcode`）<br>`GET /api/miniprogram/image-generations/prompts`（新增 `passcode_mode_enabled`） | 已上线 |
| 需求 70 | 活动收货/取货地址 & 谷子/冰箱贴实物申领 | [req70-guzi-physical-order.md](./req70-guzi-physical-order.md) | `PUT/POST /api/miniprogram/activity/<activity_id>/address`<br>`GET /api/miniprogram/activity/<activity_id>/address`<br>`POST /api/miniprogram/guzi/orders`<br>`GET /api/miniprogram/guzi/orders`<br>`GET /api/miniprogram/guzi/orders/<order_id>`<br>`GET /api/miniprogram/admin/guzi/orders`<br>`PATCH /api/miniprogram/admin/guzi/orders/<order_id>` | 已上线 |
| 需求 69 | 社区经验「问题—因素」数据概览 | [../community-issue-overview-schedule.md](../community-issue-overview-schedule.md) | `GET /api/community/issue-overview`<br>及管家流式回复 `community_overview` 字段 | 已上线 |

## 历史常用接口文档参考

- 小程序参考图生图基础契约：[../miniprogram-image-generation.md](../miniprogram-image-generation.md)
- 宠物九宫格表情包接口：[../pet-emoji-api.md](../pet-emoji-api.md)
- 活动兑换码领取接口：[../activity-code-claim.md](../activity-code-claim.md)

## 通用鉴权约定

1. **小程序用户接口**：请求头携带 `Authorization: Bearer <miniprogram_token>`（由微信登录接口获取）；未登录或 token 失效统一返回 `401`：`{"ok": false, "error": "请先登录"}`。
2. **运营管理接口（`/api/miniprogram/admin/*`）**：请求头携带 `X-Admin-Token: <MINIPROGRAM_ADMIN_TOKEN>`（或 `Authorization: Bearer <MINIPROGRAM_ADMIN_TOKEN>`）。
3. **错误响应格式**：所有失败请求均返回 JSON：`{"ok": false, "error": "<中文错误提示>"}`，前端可直接用于 Toast 提示。
