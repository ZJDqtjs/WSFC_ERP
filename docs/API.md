# 企业台账系统 - 后端 API 文档

> 供前端（Web / **Flutter 移动端**）对接使用。
> 文档基于当前后端实现（FastAPI + SQLite），随代码同步维护。

***

## 1. 基础信息

### 1.1 服务地址（Linux 部署后）

| 环境              | 地址                                                       |
| --------------- | -------------------------------------------------------- |
| 生产（nginx 反代 80） | `http://<服务器地址>`（即 `http://<服务器地址>/api/...`） |
| 本地开发后端          | `http://127.0.0.1:8000`（`/api/...`）                      |

* 前端页面由 nginx 托管在 **80 端口**，后端 API 由 nginx 把 `/api`、`/uploads` 反代到本机 `127.0.0.1:8000`。

* 所有请求路径均以 `/api` 开头（`/uploads` 为静态图片，见第 11 节）。

### 1.2 认证方式（Cookie 会话）

* 除登录外，**所有接口都需要登录**。

* 登录成功后服务端通过响应头 `Set-Cookie: erp_token=...; HttpOnly; Path=/; SameSite=Lax` 下发会话令牌，有效期 7 天。

* 之后每个请求需携带 `Cookie: erp_token=...`，否则返回 `401 {"detail":"未登录"}`。

**Flutter 对接要点：**

* Flutter 的 `http` 包默认不管理 Cookie，需自行处理：

  * 登录时读取响应头 `set-cookie`，提取 `erp_token=xxx` 部分；

  * 后续每个请求手动加请求头 `Cookie: erp_token=xxx`；

  * 或使用 `cookie_jar` / `dio` 的 `cookieJar` 自动管理。

* Flutter 原生请求不经过浏览器，**不受 CORS 限制**，无需额外跨域配置。

### 1.3 通用约定

* 请求 / 响应均为 `application/json`（文件上传接口除外）。

* 日期格式统一为字符串 `YYYY-MM-DD`。

* 错误响应格式：`{"detail": "错误信息"}`，配合 HTTP 状态码（400 / 401 / 404 / 500 等）。

* 操作员（`operator`）：入库 / 出库 / 盘点调整 / 手动记账一律以**当前登录账号**为准，请求体里的 `operator` 会被忽略（批量导入的 Excel「操作员」列仍然生效）。

***

## 2. 认证 Auth

### 2.1 登录

`POST /api/auth/login`

请求（**私钥登录**，`private_key` 为 Ed25519 私钥文件全文）：

```json
{ "username": "xiaowan", "private_key": "-----BEGIN OPENSSH PRIVATE KEY-----\n..." }
```

响应 200：

```json
{
  "ok": true,
  "user": { "id": 2, "username": "xiaowan", "name": "小万", "role": "admin" },
  "warehouse": { "key": "default", "name": "奥斯迪" }
}
```

**登录失败分级锁定**（按账号独立计数，规则见 `backend/app/login_guard.py`；Web 端与移动端 PWA 共用）：

| 累计失败次数 | 需要等待 |
| --- | --- |
| 3 | 1 分钟 |
| 6 | 3 分钟 |
| 9 | 5 分钟 |
| 12 | 1 小时 |
| 15 及之后每满 3 次 | 24 小时 |

- 触发锁定时返回 `429`，`detail` 形如 `账号已锁定，请 3 分钟后再试`
- 锁定期内**即使私钥正确也一律拒绝**，直到倒计时结束
- **登录成功立即清零**，回到起始状态
- 状态存于 `backend/data/login_locks.json`（重启服务不会清零），管理员可在私钥管理工具中查看并手动解锁

响应头会带 `Set-Cookie`（登录成功才下发）。

### 2.2 登出

`POST /api/auth/logout`
响应：`{ "ok": true }`（清除 Cookie）

### 2.3 当前用户

`GET /api/auth/me`（需登录）
响应：

```json
{ "id": 1, "username": "admin1", "name": "管理员", "role": "admin" }
```

***

## 3. 商品 Products

### 3.1 商品列表

`GET /api/products`（需登录）
响应：`[Product]`（数组）

Product 字段：

| 字段                   | 类型       | 说明                                      |
| -------------------- | -------- | --------------------------------------- |
| id                   | int      | 商品 ID                                   |
| code                 | string   | 商品编码                                    |
| name                 | string   | 商品名称                                    |
| category             | string   | 分类（蔬菜/干货/包材/人工/快递/商品…）                  |
| product\_type        | string   | `stock` 库存商品（大类）/ `order` 订单商品（小类）      |
| base\_unit           | string   | 基础单位（克/个）                               |
| default\_unit        | string   | 默认展示/出库单位（斤/公斤/个…）                      |
| spec                 | string   | 规格说明                                    |
| sale\_price          | float    | 默认售价（每基础单位）                             |
| unit\_cost           | float    | 参考成本（每基础单位）                             |
| conversions          | object   | 单位换算表 `{单位: 到基础单位的系数}`                  |
| pack\_items          | array    | 关联结算清单 `[{product_id, quantity, unit}]` |
| pack\_fee            | float    | 每单固定人工/包装费                              |
| stock\_product\_id   | int/null | 订单商品关联的库存商品 ID（多关联时为**首项**，兼容旧逻辑/扣点分类） |
| stock\_product\_name | string   | 首个关联库存商品名称                              |
| multiplier           | float    | 1 单订单商品 = multiplier × 库存默认单位（首项倍数）      |
| stock\_links         | array    | 订单商品的多扣减关联 `[{product_id, name, category, multiplier, default_unit}]`；空数组 = 代发（不扣库存） |
| is\_active           | bool     | 是否启用                                    |
| stock                | float    | 当前库存（基础单位）                              |
| avg\_cost            | float    | 库存均价（先进先出剩余批次加权，基础单位）                   |
| stock\_value         | float    | 库存总值                                    |

### 3.2 新建商品

`POST /api/products`

请求：

```json
{
  "code": "",
  "name": "佛手柑大果",
  "category": "蔬菜",
  "product_type": "stock",
  "base_unit": "个",
  "default_unit": "个",
  "spec": "",
  "sale_price": 0,
  "unit_cost": 0,
  "conversions": { "个": 1, "斤": 10 },
  "pack_items": [ { "product_id": 3, "quantity": 1, "unit": "个" } ],
  "pack_fee": 0,
  "stock_product_id": null,
  "multiplier": 1,
  "stock_links": [ { "product_id": 3, "multiplier": 1 }, { "product_id": 7, "multiplier": 2 } ],
  "is_active": true
}
```

响应：创建的 `Product` 对象。`conversions` 缺省时按 `base_unit` 生成默认换算表。

> 订单商品（`product_type=order`）可用 `stock_links` 关联**多个**库存商品（大类）：卖 1 单时按各自 `multiplier` 依次扣减。
> 出库明细仍为一行（数量/金额/成本合计），库存流水按每个被扣减的库存商品各记一条（成本按 FIFO 分别结转）。
> `stock_product_id` + `multiplier` 保留为单关联的兼容字段（多关联时取 `stock_links` 首项）；请求体不传 `stock_links` 时按该单关联字段处理（未升级的旧客户端编辑商品若未改动关联，服务端会保留已有 `stock_links`）。

### 3.3 更新商品

`PUT /api/products/{pid}` 请求体同 3.2，响应更新后的 `Product`。

### 3.4 删除商品

`DELETE /api/products/{pid}` → `{ "ok": true }`

### 3.5 库存商品列表（大类）

`GET /api/stocks`
响应：`[{id, name, category, base_unit, default_unit, conversions, stock}]`，供订单商品关联选择。

### 3.6 批量删除

`POST /api/products/batch-delete` 请求：`{ "ids": [1,2] }`
响应：`{ "ok": true, "deleted": 2, "blocked": ["被引用商品名"] }`（被单据/关联引用的商品会跳过并列入 blocked）

### 3.7 批量修改

`POST /api/products/batch-update`
请求：`{ "ids": [1,2], "category": "蔬菜", "default_unit": "斤", "is_active": true, "sale_price": 5, "unit_cost": 1, "pack_fee": 0.5 }`（字段均可选）
响应：`{ "ok": true, "updated": 2 }`

### 3.8 单位管理

* `GET /api/units` → `[{id, name, category, gram_per_unit}]`

* `POST /api/units` 请求：`{ "name": "箱", "category": "count", "gram_per_unit": null }`（weight 类必填 gram\_per\_unit）

* `DELETE /api/units/{uid}` → `{ "ok": true }`（标准单位不可删）

***

## 4. 入库 Inbound

### 4.1 入库列表

`GET /api/inbounds?date_from=2026-01-01&date_to=2026-08-31`
响应：`[Inbound]`

Inbound 字段：`id, code(单号), product_id, product_name, unit, quantity, quantity_base, unit_price, total_amount, supplier, operator, date, remark`

### 4.2 新建入库

`POST /api/inbounds`
请求：

```json
{
  "product_id": 41,
  "unit": "公斤",
  "quantity": 100,
  "unit_price": 4,
  "supplier": "张三菜行",
  "operator": "",
  "date": "2026-08-31",
  "remark": ""
}
```

响应：创建的 `Inbound`（`code` 由系统生成）。订单商品（小类）不可入库，会返回 400。

### 4.3 删除入库

`DELETE /api/inbounds/{rid}` → `{ "ok": true }`（自动回退库存/成本/财务）

### 4.4 批量删除

`POST /api/inbounds/batch-delete` 请求：`{ "ids": [1,2] }`
响应：`{ "ok": true, "deleted": 2, "missing": 0 }`

***

## 5. 出库 / 销售 Outbound

### 5.1 出库预览（不落库，先算明细与校验）

`POST /api/outbounds/preview`
请求：

```json
{
  "lines": [
    { "product_id": 1, "unit": "斤", "quantity": 3, "price": 8, "pack_fee": null }
  ],
  "auto_express": true
}
```

> `auto_express`（默认 `true`）：是否按整单毛重自动结算快递费。手动出库时用户可在预览里删掉「快递费」行（或在出库表单取消勾选「自动计快递费」），前端会以 `auto_express: false` 再预览/提交，后端就不再自动追加快递费行；批量导入 / 聚水潭导入不传该参数，保持自动结算。

响应：

```json
{
  "sale_lines": [
    {
      "product_id": 1, "product_name": "番茄", "base_unit": "克",
      "unit": "斤", "quantity": 3, "quantity_base": 1500,
      "stock_product_id": 1, "stock_product_name": "番茄",
      "deduction_base": 1500, "unit_price": 8, "amount": 24,
      "cogs": 12, "pack_fee": 1, "line_type": "sale"
    }
  ],
  "pack_lines": [
    { "product_id": 3, "product_name": "泡沫箱", "base_unit": "个",
      "unit": "个", "quantity": 1, "quantity_base": 1,
      "unit_price": 2, "amount": 2, "cogs": 2, "pack_fee": 0, "line_type": "pack" }
  ],
  "total_amount": 24, "total_cogs": 14, "total_fee": 1,
  "gross_profit": 10, "net_profit": 9,
  "warnings": ["「番茄」库存不足：需 1.5 公斤，现有 0 公斤"]
}
```

> 关联结算清单（包材）会自动按商品配置的 `pack_items` 追加到 `pack_lines`。

### 5.2 出库列表

`GET /api/outbounds?date_from=&date_to=`
响应：`[Outbound]`

Outbound 字段：`id, code, customer, operator, date, remark, total_amount, total_cogs, total_fee, gross_profit, net_profit, lines[]`

* `lines[]`：`{product_id, product_name, line_type(sale/pack), unit, quantity, quantity_base, unit_price, amount, cogs, pack_fee}`

### 5.3 新建出库（确认落库）

`POST /api/outbounds`
请求：

```json
{
  "customer": "李四",
  "operator": "",
  "date": "2026-08-31",
  "remark": "",
  "lines": [ { "product_id": 1, "unit": "斤", "quantity": 3, "price": 8, "pack_fee": null } ],
  "pack_lines": [],
  "pack_fee_total": null,
  "auto_express": true
}
```

> `auto_express: false` = 这笔不自动结算快递费（手动出库删掉「快递费」行时前端会传 `false`）；
> 不传（或 `true`）时按整单毛重自动加速递费，批量导入与聚水潭导入即走此默认。

响应：

```json
{
  "order": { "id": 1, "code": "CK202608310001", "...": "...", "lines": [] },
  "warnings": ["..."]
}
```

### 5.4 删除出库

`DELETE /api/outbounds/{oid}` → `{ "ok": true }`

### 5.5 批量删除

`POST /api/outbounds/batch-delete` 请求：`{ "ids": [1] }` → `{ "ok": true, "deleted": 1, "missing": 0 }`

***

## 6. 库存 Inventory

### 6.1 库存流水

`GET /api/movements?product_id=0&date_from=&date_to=`（最多 500 条，倒序）
响应：

```json
[
  {
    "id": 1, "product_id": 1, "product_name": "番茄",
    "move_type": "in", "quantity_base": 100, "amount": 300,
    "date": "2026-08-31", "operator": "管理员", "remark": ""
  }
]
```

`move_type`：`in` 入库 / `out` 出库 / `pack_out` 关联扣减 / `adjust` 盘点 / `avg` 均价重估 / `ucost` 成本单价。

### 6.2 库存盘点调整

`POST /api/adjust`
请求：

```json
{
  "product_id": 1,
  "quantity": -5,
  "unit_price": 0,
  "remark": "盘亏",
  "operator": "",
  "date": "2026-08-31"
}
```

`quantity` 以基础单位计，正=盘盈，负=盘亏，不可为 0。
响应：`{ "ok": true, "stock": 95, "avg_cost": 3, "stock_value": 285 }`

### 6.3 库存总览

`GET /api/stock-overview`
响应：

```json
[
  {
    "id": 1, "name": "番茄", "category": "蔬菜",
    "base_unit": "克", "stock": 95000, "stock_display": "95 公斤",
    "avg_cost": 0.003, "stock_value": 285
  }
]
```

***

## 7. 报表 / 财务 Report

### 7.1 首页看板

`GET /api/dashboard`
响应：

```json
{
  "user_name": "管理员",
  "today": "2026-08-31",
  "today_summary": { "revenue": 0, "gross": 0, "net": 0, "orders": 0 },
  "month_summary": { "revenue": 0, "gross": 0, "net": 0, "orders": 0 },
  "stock_value": 1234.5,
  "low_stock": [ { "id": 1, "name": "番茄", "stock": 0, "base_unit": "克", "default_unit": "公斤", "conversions": {} } ],
  "recent_inbounds": [ { "code": "", "product_name": "", "quantity": 0, "unit": "", "date": "", "operator": "", "amount": 0 } ],
  "recent_outbounds": [ { "code": "", "customer": "", "date": "", "operator": "", "amount": 0, "net": 0 } ],
  "product_count": 30
}
```

### 7.2 经营汇总

`GET /api/report/summary?date_from=&date_to=&wh=&exclude_other=`
响应：

```json
{
  "date_from": "", "date_to": "",
  "revenue": 0, "cogs": 0, "gross_profit": 0,
  "expense": 0, "other_expense": 0, "manual_expense": 0,
  "exclude_other_expense": false, "excluded_other_expense": 0,
  "net_profit": 0, "purchase": 0, "total_expense": 0, "stock_value": 0,
  "order_count": 0, "inbound_count": 0,
  "by_product": [ { "product_id": 1, "name": "番茄", "qty": 3, "amount": 24, "cogs": 12 } ],
  "fee_breakdown": { "人工打包费": 0, "其他支出": 0 }
}
```

**`wh` 参数**（报表页「全仓总览 / 单仓总览」共用同一批接口与四个分区 tab）：

* 省略 / `wh=<分仓key>`：单个分仓（省略 = 本登录会话所在分仓）；
* `wh=all`：**全仓合计**——各分仓是独立账套，后端逐个分仓计算后合并（金额/笔数相加，
  商品按「名称+规格+是否代发」归并，支出按日/按月归并，逐笔明细拼接并补 `warehouse` 来源分仓名）。
  响应额外带 `is_all: true`、`warehouse: {key:"all", name:"全仓合计"}`、`warehouse_count`、`failed: [...]`。

同样支持 `wh=all` 的还有：

* `GET /api/report/sales-by-spec?date_from=&date_to=&wh=all` → 出库明细（按天 × 规格）全仓合并；
* `GET /api/finance?date_from=&date_to=&wh=all` → 全仓财务流水（每条带 `warehouse` 来源分仓）。

**`exclude_other` 参数**（主界面「排除其他开支」开关，前端默认开启）：

* 省略 / `exclude_other=0`：其他开支并入期间费用（`expense = manual_expense + other_expense`），
  净利润 = 毛利 − 期间费用，与改造前完全一致；
* `exclude_other=1`：**不计入其他开支**——`other_expense = 0`、`other_expenses = {}`，
  `expense` 只剩手工记账支出，`net_profit` 即「只看商品售卖」的利润；逐笔明细 `expense_items`
  与按日/按月支出里的「其他开支」也都为 0 / 不出现。
  被排除掉的真实金额仍以 `excluded_other_expense` 返回（配合 `exclude_other_expense: true` 供前端提示）。

`GET /api/report/all-warehouses` 支持同样的 `exclude_other` 参数（全仓总览口径一致）。

### 7.3 财务流水

`GET /api/finance?date_from=&date_to=&wh=`
响应：`[{id, type(income/expense), category, product_id, product_name, amount, date, operator, remark, ref_type, ref_id, warehouse?}]`
（`warehouse` 仅在 `wh=all` 全仓流水时返回，用于在流水表里标出来源分仓）

### 7.4 新增财务记录（手动）

`POST /api/finance`
请求：

```json
{
  "type": "expense",
  "category": "其他支出",
  "amount": 50,
  "date": "2026-08-31",
  "operator": "",
  "remark": "打车费"
}
```

响应：`{ "ok": true, "id": 1 }`

### 7.5 删除财务记录

`DELETE /api/finance/{fid}` → `{ "ok": true }`（仅可删除手动记录，单据自动生成的需在对应单据中删）

***

## 8. 备份 Backup

* `GET /api/backups` → `{ "config": {enabled, interval_hours, keep}, "backups": [{name, size, size_human, mtime}] }`

* `POST /api/backup` → 立即备份：`{ "ok": true, "name": "erp_backup_....db", "backups": [...] }`

* `POST /api/backup/restore` 请求：`{ "name": "erp_backup_....db" }` → `{ "ok": true }`

* `DELETE /api/backup/{name}` → `{ "ok": true, "backups": [...] }`

* `POST /api/backup/config` 请求：`{ "enabled": true, "interval_hours": 2, "keep": 30 }` → `{ "ok": true, "config": {...} }`

***

## 9. AI 智能录入

> 需配置 `llm` 段的 api\_key：默认配置在 `product_rules.json`，密钥写在本机私有的 `config.local.json`（或环境变量 `ERP_LLM_API_KEY`）；`enabled: false` 或未配置时接口返回 400。

### 9.1 文字解析（非流式）

`POST /api/ai/parse`
请求：`{ "text": "今天入库了100斤木耳，25一斤" }`
响应：

```json
{
  "type": "inbound",
  "date": "2026-08-31",
  "supplier": "", "customer": "", "remark": "",
  "lines": [
    {
      "product_id": 1, "product_name": "木耳", "quantity": 50,
      "unit": "公斤", "unit_price": 50,
      "matched": true, "auto_created": false,
      "hint": "已匹配「木耳」（stock）"
    }
  ],
  "raw": "今天入库了100斤木耳，25一斤"
}
```

> 入库时若商品不存在，**不会**在识别阶段新增商品档案，只返回 `new_product` 预览信息并标记 `auto_created: true`（`hint` 会提示"确认提交后新增"）；用户点「确认提交」时前端才调用 `POST /api/ai/products` 真正建档，点「取消」不会产生任何商品/包材/单位数据。
>
> 相似商品（如「6号箱」可能匹配到「6号纸箱」「6号拖箱」）会置 `ambiguous: true` 并返回 `candidates`（每项含 `last_price` 最近录入价），由用户在确认框中选择；`quantity/unit_price` 已折算到默认展示单位。

### 9.2 文字解析（流式，推荐）

`POST /api/ai/parse/stream`
请求：`{ "text": "..." }`；响应 `Content-Type: text/event-stream`（SSE）。
事件逐行推送：

```
data: {"stage": "正在调用大模型识别…"}          ← 阶段提示

data: {"think": "模型思考过程增量"}             ← 模型的 reasoning_content，实时推送（约 2 秒就出）

data: {"delta": "正式输出增量（JSON）"}         ← 正式回答

data: {"result": { ...同上 9.1 结果结构... }}

data: {"done": true}
```

> `think` 是模型的「思考过程」（思考型模型在正式回答前会先输出一大段推理，本系统原样透传，前端实时展示，避免长时间看不到反馈）。若所用模型不返回 `reasoning_content`，则不会有 `think` 事件，只有 `delta`。

异常时推送：`data: {"error": "..."}`。

### 9.3 票据图片识别（流式）

`POST /api/ai/parse-image/stream`

* `Content-Type: multipart/form-data`

* 字段：`file`（图片文件，必填）、`text`（补充说明，可选）
  响应 SSE 事件同上，`result` 额外含 `image_url`（如 `/uploads/invoice_xxx.jpg`，用于确认框预览与入库/出库备注挂图）。

> **补充说明（text）的用法**：图片识别时，`text` 会作为最高优先级的补充说明一起发给模型，用来纠正图片里的叫法。支持「别名 -> 正式名称」写法（也识别 `→` `=>` `=` `就是`）：
>
> ```
> text = "图里说的京东箱子就是纸箱箱子（京东8号->8号纸箱）"
> ```
>
> 效果：图片里的「京东四号」「京东五号」…会按正式名称输出并命中 `4号纸箱`「5号纸箱」…（汉字数字与阿拉伯数字写法等价，如「京东八号」=「京东8号」）。前端 Web 与移动端都会把输入框里的文字自动作为 `text` 传进来。

### 9.4 新商品建档（确认提交时调用）

`POST /api/ai/products`
请求：`{ "items": [ { "name": "6号纸箱", "category": "pack", "unit": "个" } ] }`
（`category`：`stock`/`order`/`pack`/`labor`）
响应：`{ "items": [ { "name": "6号纸箱", "product_id": 123, "category": "pack", "created": true } ] }`

> 识别接口只返回 `new_product` 预览，不写库；用户点「确认提交」时前端调用本接口真正创建商品（含商品类型/包材/单位）。同名商品已存在则复用（`created: false`），用户点「取消」不会调用本接口，因此不会污染商品资料。

### 9.5 商品最近价格查询

`GET /api/ai/last-price?product_id=123&op_type=inbound`
响应：`{ "product_id": 123, "price": 4.5, "unit": "个", "op_type": "inbound" }`

> 入库取该商品最近一条入库单价（无则回退参考采购单价 `unit_cost`），出库取最近一条出库单价（无则回退默认售价 `sale_price`）；已折算到默认展示单位。用于确认框切换商品时回填单价。

***

## 10. 鲜货现采 Fresh

### 10.1 鲜货库存（按展示清单顺序）

`GET /api/fresh`
响应：

```json
{
  "items": [
    { "id": 41, "name": "七彩土豆", "category": "蔬菜", "unit": "公斤",
      "stock": 15, "avg_cost": 4, "stock_value": 60 }
  ],
  "ids": [41, 149, 295]
}
```

`ids` 为当前用户配置的展示清单（有序商品 id）；清单外鲜货自动追加在末尾。

### 10.2 全部可选鲜货商品

`GET /api/fresh/options`
响应：`{ "items": [ { "id": 1, "name": "", "category": "", "unit": "" } ] }`

### 10.3 保存展示清单

`POST /api/fresh/config`
请求：`{ "ids": [41, 149, 295, 120] }` → `{ "ok": true, "count": 4 }`

### 10.4 导入今日订单预演算（不扣库存）

`POST /api/fresh/plan`

* `Content-Type: multipart/form-data`，字段：`file`（聚水潭订单 .xlsx）
  响应：

```json
{
  "items": [
    { "id": 1, "name": "番茄", "unit": "公斤", "stock": 10, "need": 3, "remain": 7, "suggest": 0 }
  ],
  "order_count": 10, "failed_count": 0, "skip": { "待出库": 0, "作废": 0, "其他": 0 },
  "unmapped": ["未关联编码"]
}
```

***

## 11. 批量导入 / 聚水潭 Import

### 11.1 模板下载（.xlsx 文件）

* `GET /api/templates/products`

* `GET /api/templates/inbounds`

* `GET /api/templates/outbounds`

### 11.2 商品批量导入

`POST /api/import/products`（multipart：`file`）
响应：`{ "ok": true, "created": n, "skipped": n, "failed": [{"row", "reason"}], "product_ids": [...], "failed_count": n }`

### 11.3 入库导入

* `POST /api/import/inbounds/preview`（multipart：`file`）→ `{ "items": [DraftInbound], "failed": [], "failed_count": 0 }`

  * DraftInbound：`{product_id, product_name, unit, quantity, unit_price, supplier, date, operator, remark}`

* `POST /api/import/inbounds/confirm` 请求：`{ "items": [DraftInbound...] }` → `{ "ok": true, "created": n, "failed": [...], "failed_count": n }`

* `POST /api/import/inbounds`（multipart：`file`，直接导入）→ 同上

### 11.4 出库导入

* `POST /api/import/outbounds/preview`（multipart：`file`）→ `{ "orders": [DraftOrder], "failed": [...], "failed_count": n }`

  * DraftOrder：`{doc_no, date, customer, operator, remark, pack_fee, lines:[{product_id, product_name, unit, quantity, price, amount, deduct}]}`

* `POST /api/import/outbounds/confirm` 请求：`{ "orders": [DraftOrder...] }` → `{ "ok": true, "created": n, "failed": [...], "warnings": [...], "failed_count": n }`

* `POST /api/import/outbounds`（multipart：`file`，直接导入）

### 11.5 聚水潭出库单

* `POST /api/jushuitan/parse`（multipart：`file`）→ 解析出外部商品编码并推荐匹配：

  ```json
  {
    "total_orders": 10,
    "skip": { "待出库": 0, "作废": 0, "其他": 0 },
    "codes": [
      { "external_code": "京鲜生茯苓500g", "count": 2, "spec": "500 g/件",
        "product_id": 1, "product_name": "茯苓", "score": 1.0 }
    ]
  }
  ```

* `POST /api/jushuitan/import/preview`（multipart：`file`）→ `{ "orders": [DraftOrder], "skip": {...}, "failed": [...], "unmapped_codes": [...], "failed_count": n }`

* `POST /api/jushuitan/import/confirm` 请求：`{ "orders": [DraftOrder...] }` → 确认导入

* `POST /api/jushuitan/import`（multipart：`file`，直接导入）→ `{ "ok": true, "created": n, "skip": {...}, "failed": [...], "warnings": [...], "unmapped_codes": [...], "failed_count": n }`

### 11.6 商品编码关联（CodeMapping）

* `GET /api/mappings` → `[{id, source, external_code, external_name, product_id, product_name, auto_score}]`

* `POST /api/mappings` 请求：`{ "source": "jushuitan", "external_code": "京鲜生茯苓500g", "product_id": 1 }` → `{ "ok": true }`

* `POST /api/mappings/bulk` 请求：`{ "source": "jushuitan", "items": [{external_code, product_id}...] }` → `{ "ok": true, "saved": n }`

* `POST /api/mappings/auto` → 自动为未关联编码推荐匹配：`{ "ok": true, "matched": n, "total": n }`

* `POST /api/mappings/ai-suggest` 请求：`{ "source": "jushuitan", "codes": ["商品名"...], "apply": false }` → AI 归并库存大类并给出编码关联方案。`apply=false` 只试算不落库，返回 `{ "dry_run": true, "products": [{name, category, is_new, product_id}], "mappings": [{code, target}], "mapped": n, "total": n, "leftover": [...], "message": "..." }`；`apply=true`（缺省）真正新增库存大类并写入关联，返回 `{ "dry_run": false, "created_products": [...], "mapped": n, "total": n, "leftover": [...], "message": "..." }`

* `DELETE /api/mappings?source=jushuitan` → 清空该来源全部关联

* `DELETE /api/mappings/{mid}` → 删除单条

***

## 12. 静态资源 / 上传

* `GET /uploads/{filename}`：AI 票据识别时保存的票据图片，可直接用做 `<img src>` 预览，也可写入备注（形如 `/uploads/invoice_20260831_xxx.jpg`）。

### 12.1 备注附件上传（手动入库 / 出库）

`POST /api/uploads`（multipart：`file`，需登录）→ 上传任意格式附件（单文件 ≤ 20MB）。

响应：

```json
{ "url": "/uploads/attach_20260914_153000_123456_送货单.pdf", "name": "送货单.pdf", "size": 20480, "is_image": false }
```

* 把返回的 `url` 追加到入库 / 出库的 `remark` 即可（多个附件用换行分隔），记录列表会自动渲染：图片显示缩略图，其他格式显示下载链接。
* 前端新增接口只负责上传，落盘文件名会做字符净化（保留中英文、数字、下划线、短横线与点），因此 `remark` 里的附件路径格式稳定可解析。

***

## 12.5 对外成本表（京东投放工具）

`GET /api/open/sku-costs?sku=&date_from=&date_to=`

供京东投放工具（JD_AdOperation）拉取「每个京东 SKU 的单件成本」，用来算保本 ROI；同时返回每个 SKU 的**单件毛利**与所选时间段的**毛利合计**。

* **鉴权与登录会话无关**：请求头带 `X-Api-Token: <token>`（也兼容 `Authorization: Bearer <token>`）。
  令牌配在仓库根 `config.local.json`：

```json
{ "open_api": { "token": "换成一串随机字符" } }
```

  未配置时该接口返回 503（不会无鉴权开放）。

* **不分仓**：接口内部跨全部分仓合并后按 SKU 汇总，对方不需要感知分仓。

* **日期参数**：`date_from` / `date_to` 前导零可省（`2026-10-1` 也认，内部会规范化成 `2026-10-01`），
  也支持 `2026/10/1`、`20261001`；非法日期返回 422。**必须规范化后比较**：出库日期在库里是
  `YYYY-MM-DD` 字符串、区间过滤走字符串比较，若直接拿 `2026-10-1` 去比，
  `'2026-10-06' >= '2026-10-1'` 会因第 9 位 `'0' < '1'` 判为假，10-01~10-09 会被整段过滤掉。
  响应的 `meta.date_from` / `meta.date_to` 回显规范化结果，`meta.date_from_raw` / `date_to_raw` 回显原始输入。

* **指定 SKU 查询**：`sku=100284897924`；可一次查多个，用英文逗号、中文逗号或空格分隔（如 `sku=100284897924,100024877397`）。
  不传 / 留空返回全部 SKU（与旧版完全一致）。过滤只作用于响应，不改变计算口径（快照/实时链路都在输出前过滤）；
  未命中的 skuId 列在 `meta.sku_missing`，`meta.sku_filter` 回显请求的 sku 列表，`meta.sku_count` 是本次返回的 SKU 数
  （其余 `sale_sku_count` 等仍是全量汇总口径）。

* **单件毛利 / 时间段毛利**（每个 SKU 都带，也可配合 `sku` 只查一个）：
  * `unitProfit`：**单件毛利（元/件）**。毛利口径与财务报表 / 广告利润「按 SKU」一致：
    `毛利 = 收入 + 客户代收的关联结算 − 总成本`，总成本 = 商品成本（FIFO/入仓成本）+ 打包人工 + 包材耗材 + 其他关联结算 + 快递费 + 刷单结算。
    - 出库商品：口径同 `_period` —— 所选区间内有出库取「区间实际毛利 ÷ 区间销量」；区间内无出库用全量历史兜底并标 `_period=all`。
    - 入仓品：所选区间内有入仓记录取「区间毛利 ÷ 区间袋数」；否则取全部入仓记录 `毛利合计 ÷ 袋数`
      （`_period=spec` 只有资料价、无实际入仓记录时返回 `null`）。
  * `periodProfit`：**所选时间段（`date_from`~`date_to`）的毛利合计（元）**。
    - 出库商品：所选区间实际毛利合计；区间内无出库为 `0`（不拿全量兜底数顶替）。
    - 入仓品：所选区间内入仓记录的毛利合计（按入仓日期过滤 `warehouse_ins.date`）；无入仓记录为 `0`。
    - 未传 `date_from` / `date_to` 时等于全量历史毛利合计。
  * 毛利已按真实结算成本（FIFO/入仓成本、关联包材人工快递、刷单）计算，**不是**用 `supply − shipping − package − labor` 估算的近似值。

* **区间内没有出库记录的商品也会返回**（`skus` 始终是全部有编码的商品，成本表永远完整，
  对方不会因为「这个月没卖」而查不到成本、回落全店口径）。用 `_period` 区分成本取自哪段数据：

  | `_period` | 含义 |
  | --- | --- |
  | `range` | 成本是**所选区间**的均值（出库商品） |
  | `all` | 该商品在所选区间内没有出库，成本用**全量历史**兜底；入仓品若已录入仓记录也标 `all` |
  | `spec` | 入仓品**只有资料、还没录入仓记录**，成本取自资料上的采购价/运费/随货包材（不是实际结算价，销量记 0） |

* 销量与成交额分两套，避免把「区间内没卖」误读成「卖得好」：
  `_qty` / `_turnover` 是**区间内**的（区间内没卖就是 0），
  `_totalQty` / `_totalTurnover` 是**全量历史**的（判断成本样本大小用）。
  每个商品还带 `_firstDate` / `_lastDate`（成本所依据的日期范围），
  `meta.sale_date_range` 给出区间内出库数据的整体日期范围。
* `meta.cost_period_range_count` / `cost_period_all_count` 分别是两种口径的商品个数，
  `sale_sku_count`（区间内有出库）/ `sale_sku_total`（全量有出库）可用于核对。
* **入仓品来源**：优先按**入仓记录**汇总（`meta.warehouse_record_count`）；没有入仓记录的入仓品
  用**资料价**兜底（`meta.warehouse_spec_count`，标 `_period=spec`）—— 这样新开的分仓
  只要建了入仓品资料就能出成本，不必等录完入仓记录。
* **分仓自动纳入**：接口遍历 `warehouses.json` 里注册的全部分仓，**新开仓无需改代码即可生效**
  （`meta.warehouse_count` 会 +1）。若新仓表结构不全，会在 `meta.failed` 里单独报错，不影响其它仓。

* **SKU 对应关系**：

  * 订单商品：`products.code` = 京东 skuId（聚水潭导入时按商品名称匹配到系统商品，编码取自京东）；
  * 入仓品：`warehouse_products.sku` = 京东 skuId。

* **字段口径**（全部按「每 1 件售卖单位」）：

| 字段 | 含义与来源 |
| --- | --- |
| `supply` | **最近一个有效结算日**的京东结算给我们的单件金额（出库取 `_priceDate` 当日正向成交 `amount` ÷ 件数，排除退货红冲与非正数量；入仓品取最近有效入仓日收入 ÷ 袋数；无有效正向成交或仅有资料价 `_period=spec` 时回落区间/全量均价）。注意不是我方买货成本 |
| `supplyGross` | **最近一个有效结算日**的扣点前单件金额（口径同 `supply`，无有效正向成交或仅有资料价时回落区间/全量均价） |
| `avgSupply` | 区间（或全量兜底）加权均价（扣点后，保留原区间均值口径供对账） |
| `avgSupplyGross` | 区间（或全量兜底）加权均价（扣点前，保留原区间均值口径供对账） |
| `price` | 固定 `null`，请继续用报表里的真实客单价 |
| `shipping` | 单件快递运费（出库关联结算的快递费 ÷ 件数；入仓品为入仓运费 ÷ 袋数） |
| `package` | 单件包材耗材 |
| `labor` | 单件打包人工（入仓品恒为 0） |
| `platformRate` | 扣点比例，与 `supply` / `supplyGross` 同取价口径（出库按 `1 − supply ÷ supplyGross` 反推；入仓品取最近有效入仓日扣点） |
| `returnRate` | 固定 `null`，ERP 不记退货率，回落到 `default` |
| `unitProfit` | 单件毛利（元/件），口径同 `_period`：出库取区间实际毛利 ÷ 区间销量（区间无出库用全量历史兜底）；入仓品区间有入仓记录取区间毛利 ÷ 区间袋数，否则取全部入仓记录毛利 ÷ 袋数（`_period=spec` 时为 `null`） |
| `periodProfit` | 所选时间段毛利合计（元）：出库按所选区间实际毛利、入仓品按所选区间入仓记录毛利；区间内无记录为 `0`，未传日期时为全量历史合计 |
| `_period` | 成本口径：`range` = 所选区间；`all` = 区间内没卖，用了全量历史兜底；`spec` = 仅有入仓品资料 |
| `_priceDate` | `supply` / `supplyGross` 实际取自哪个结算日 / 入仓日（`YYYY-MM-DD`；资料价或回落均价时为空串） |
| `_tier` | 多端商品价格分档备注（如 `优质货` / `中等货` / `一般货`；未配档位名时为空串）。同店铺/通用下配置 ≥2 条带「参考采购价」的编码时，接口按每笔出库单件扣点前成交价就近归入对应 SKU |

* `null` 字段由对方回落到 `default`（可在 `backend/json/sku_cost_defaults.json` 维护）。
* `_` 前缀的是附带信息（名称、销量、我方买货成本、毛利率、数据日期），对方可忽略。
* **数据源：日粒度独立快照库**（`backend/data/openapi_snapshot.db`，与各分仓业务 SQLite 物理隔离）：
  * `sale_daily`：按「分仓 × 日期 × SKU」预汇总销售数量/金额/各项成本/客户代收关联结算/刷单结算/毛利，
    以及当日正向有效成交价（供 `supply` / `_priceDate` 取最近结算日价）；
  * `warehouse_daily`：按「分仓 × 日期 × SKU」预汇总入仓记录（数量/收入/商品成本/运费/包材/固定成本/毛利/扣点）；
  * `warehouse_spec`：只有入仓品资料、还没录入仓记录的入仓品兜底快照；
  * 接口只对日表按所选区间聚合（毫秒级），支持任意日期区间与 `sku` 指定，不再在请求链路里扫描全量出库单。
  * 后台同步线程每 60 秒检查各分仓业务库的 SQLite `data_version`（任何业务提交都会感知），
    再结合「按日指纹 + 商品/入仓品指纹」只重建发生变化的日期；商品编码/多端编码/单位换算等映射变化会触发该分仓销售日表全量重建；
    入仓品资料/入仓记录变化触发入仓日表重建；每次写入为单事务原子替换。
  * 快照是派生缓存：删除快照文件会自动全量重建，不参与业务自动备份；`meta.snapshot_updated_at` 给出快照数据最后更新时间。
  * 首次部署/快照尚未构建完成或快照读取异常时，接口自动回退实时计算链路（口径与快照一致），保证接口始终可用。
  * 日表按天四舍五入后汇总，与单次实时区间汇总可能存在分位级（约 ≤0.01 元/项）四舍五入差异。

响应：

```json
{
  "updatedAt": "2026-10-07",
  "default": { "shipping": 5.0, "platformRate": 0.0, "package": 0.0, "labor": 0.0, "returnRate": 0.05 },
  "skus": {
    "100284897924": { "supply": 18.47, "supplyGross": 19.0, "avgSupply": 18.55, "avgSupplyGross": 19.08,
                      "price": null, "shipping": 0.0, "package": 0.6, "labor": 0.4, "platformRate": 0.0278, "returnRate": null,
                      "unitProfit": 3.42, "periodProfit": 4805.1,
                      "_name": "牛奶芋头4.5斤50g＋", "_source": "sale", "_qty": 1405.0, "_priceDate": "2026-10-06" },
    "100024877397": { "supply": 23.5, "supplyGross": 25.0, "avgSupply": 23.5, "avgSupplyGross": 25.0,
                      "price": null, "shipping": 1.5, "package": 0.0, "labor": 0.0, "platformRate": 0.06, "returnRate": null,
                      "unitProfit": 8.49, "periodProfit": 2037.6,
                      "_name": "白拇指玉米", "_source": "warehouse", "_marginRate": 36.16, "_priceDate": "2026-10-05" }
  },
  "meta": { "sku_count": 15, "sale_sku_count": 7, "warehouse_sku_count": 8, "failed": [] }
}
```

**下游对接示例**（查单个 SKU 在 2026-12-01~2026-12-31 的单件毛利与时间段毛利）：

```bash
curl -H "X-Api-Token: <token>" \
  "http://<服务器地址>/api/open/sku-costs?sku=100284897924&date_from=2026-12-01&date_to=2026-12-31"
```

响应（节选）：

```json
{
  "skus": {
    "100284897924": {
      "supply": 18.47, "supplyGross": 19.0, "avgSupply": 18.55, "avgSupplyGross": 19.08,
      "shipping": 1.6, "package": 0.6, "labor": 0.4, "platformRate": 0.0278,
      "unitProfit": 3.42, "periodProfit": 1026.0,
      "_period": "range", "_qty": 300.0, "_turnover": 5541.0,
      "_name": "牛奶芋头4.5斤50g＋", "_source": "sale", "_priceDate": "2026-12-30"
    }
  },
  "meta": {
    "date_from": "2026-12-01", "date_to": "2026-12-31",
    "sku_filter": ["100284897924"], "sku_missing": [], "sku_count": 1,
    "snapshot_updated_at": "2026-12-30T18:35:02"
  }
}
```

对接要点：
1. 只需毛利时优先传 `sku`（可多个逗号分隔），响应仅含目标 SKU；不传仍兼容旧的「返回全部 SKU」用法。
2. `unitProfit` 是每件真实毛利（元/件），`periodProfit` 是所选时间段毛利合计（元）；
   需要「区间毛利率」可用 `periodProfit ÷ (_turnover + 代收关联结算)` 或直接用报表口径，但注意 `_turnover` 是扣点后结算额。
3. 区间内没有出库的 SKU 仍会返回（`_period=all`），此时 `_qty=0`、`_turnover=0`、`periodProfit=0`，
   `unitProfit` 是历史兜底的单件毛利；判断该 SKU 区间内是否有成交请看 `_qty` / `periodProfit` / `_period`。
4. 入仓品的成本字段不随区间变化（`_period=all`），但 `periodProfit` 与 `unitProfit` 在所选区间有入仓记录时按区间汇总；
   区间无入仓记录时 `periodProfit=0`、`unitProfit` 回落到全部入仓记录口径；`_period=spec` 时 `unitProfit=null`。
5. 快照由后台每 60 秒增量同步业务库变更（出入库/导入/编辑/删除、商品编码/多端配置/入仓品资料变更等）；
   `refresh=1` 会先同步强制重建所选区间（不传 `date_from`/`date_to` 则全量重建）再返回，改完商品编码/店铺后要立即生效可带它，也可作为手工兜底。
6. 响应 `meta.snapshot_updated_at` 是快照数据最后更新时间（无该字段时表示走了实时回退链路）。

***

## 13. Flutter 对接速查

1. **基础 URL**：`http://<服务器地址>`（nginx 80）。本地联调可用 `http://127.0.0.1:8000`（注意 127.0.0.1 只在本机；真机调试用局域网 IP + 8000 或部署后域名/公网 IP）。
2. **登录**：`POST /api/auth/login` → 捕获 `set-cookie` 里的 `erp_token`。
3. **鉴权**：每个请求头加 `Cookie: erp_token=xxx`；遇 `401` 则重新登录。
4. **文件上传**：`multipart/form-data`，文件字段名统一为 `file`（AI 图片接口另有 `text` 字段）。
5. **流式 AI**：`parse/stream`、`parse-image/stream` 返回 `text/event-stream`，按行解析 `data: `  前缀的 JSON，事件键为 `delta` / `result` / `error` / `done`。
6. **关键业务时序建议**：

   * 销售出库：`GET /api/products` 选商品 → `POST /api/outbounds/preview` 看明细/预警 → 确认后 `POST /api/outbounds`；

   * 智能录入：`POST /api/ai/parse/stream`（或票据图）→ 前端确认 → 按 `type` 调 `POST /api/inbounds` 或 `POST /api/outbounds` 落库。

