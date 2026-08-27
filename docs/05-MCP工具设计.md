# MCP 工具设计文档

> 状态：已实现 ✅（11 个查询工具 + 受认证写入与对账工具）
> 范围：Agent 只读事实查询；确定性 Zimu Worker 在 Approval 之后执行写入

## 运行方式

```bash
cd backend
python -m app.mcp_server
```

- 监听 `http://0.0.0.0:9100/mcp`（streamable-http，团队多人共用）
- 代码位置：[backend/app/mcp_server.py](../backend/app/mcp_server.py)
- 依赖：`mcp==1.29.0`（注意：**不要**升级到 2.x，会破坏 FastAPI/starlette 兼容性）
- Python：3.11–3.13；当前锁定组合不支持 Python 3.14
- 客户端必须使用 Bearer token；生产 MCP 只在私有 Docker 网络内提供

> 端口说明：默认 9000 已被本机其他进程占用，故定为 9100。

## 0. 设计约束（已拍板）

| 决策项 | 结论 |
|--------|------|
| Transport | HTTP/SSE，团队多人共用 |
| 工具粒度 | 业务语义，贴近用户自然语言 |
| Agent 权限 | read token，只列出 11 个查询工具 |
| Worker 权限 | write token，列出写工具和 `get_mcp_write_request` |
| 写操作 | 只由确定性 Worker 在有效 Approval 之后调用 |
| 幂等 | operation + idempotency_key，payload hash 冲突即拒绝 |
| 对账 | request_id 精确回读；陈旧 IN_PROGRESS 进入 RECONCILIATION_REQUIRED |
| 分页 | 不用 page/pageSize，改用 `limit`（默认 20） |
| 命名 | `search_*`（模糊查询）/ `get_*_detail`（详情）/ `preview_*`（预演） |

## 1. 通用约定

- **分页**：所有查询工具用 `limit` 参数（默认 20，上限 100），返回 `total` + `items`。
- **状态**：返回原始值（如 `SAMPLE_COMMUNICATION`）**同时**返回中文 label（如 `样品沟通`）。
- **时间**：ISO 格式字符串，前端/AI 自行格式化。
- **金额**：字符串，保留两位小数（如 `"45000.00"`）。
- **指定记录**：详情类工具接受"编号或名称"二选一，内部自动匹配。
- **写入归因**：每个写工具都要求 `write_context`，包含 idempotency key、request ID、
  logical target 和 Zimu 签发的短期 Approval grant；Kehuzx 验签后才提取 Approval 与真实操作人。
- **写入结果**：统一返回 `status`、`request_id`、`idempotency_key`、`result` 和错误字段。
- **状态门禁**：`order_type` 只接受 `sample` / `formal`；订单状态只能进入下一合法阶段。
- **失败语义**：明确业务拒绝为 `FAILED`；确定未提交的技术失败为 `FAILED_RETRYABLE`；
  commit 结果不确定或陈旧的执行中请求为 `RECONCILIATION_REQUIRED`，必须先回读，不盲目重放。
- **精确回读**：`get_mcp_write_request` 支持 request ID 或已落库外部实体类型/ID；
  返回 payload hash、Approval、真实操作人、首次结果和错误状态。

### Approval grant 跨仓契约

Zimu 使用 HS256 与独立的 `MCP_APPROVAL_SIGNING_KEY` 签发短期 JWT。Kehuzx 要求下列
claims 全部存在，并验证 `iss=zimu`、`aud=kehuzx-mcp` 与 `exp`：

| claim | 语义 |
|------|------|
| `approval_id` | Zimu 的不可变 Approval ID |
| `operator_id` / `operator_name` | 已认证人工主体，不接受模型自报 |
| `logical_target` | `customer:<id>` / `sample:<id>` / `formal:<id>` 等目标 |
| `operation` | 精确 MCP 写工具名 |
| `payload_hash` | 下述规范化 payload 的 SHA-256 小写十六进制 |
| `draft_version` | Zimu 被审批的 Business Follow-up Draft 版本，独立持久化 |
| `target_version` | 可选的 Kehuzx 目标版本；草稿更新/确认时必须等于锁定后的当前订单版本 |
| `request_id` / `idempotency_key` | 与 `write_context` 完全一致，重放不得换 request ID |

payload 只包含工具业务参数，不含 `write_context`。规范化递归删除 JSON `null`，保留空数组
（`items=[]` 表示清空明细，不能与省略 `items` 混同），把无小数部分的数字统一为整数，随后用
UTF-8、Unicode 原文、键排序、无空格分隔符 `(',', ':')` 序列化。`create_order_draft`
省略 `items` 时，工具边界的规范值是 `items=[]`。例如：

```text
payload:   {"order_id":"abc","order_type":"formal"}
canonical: {"order_id":"abc","order_type":"formal"}
sha256:    d86a321b08a5bb67e4eb6807869889471554ae8962c9ca473de2f76bd21bd597
```

同一 `operation + idempotency_key` 的合法重放必须沿用首次 `request_id`、Approval、操作人和
服务身份。Zimu 草稿版本与 Kehuzx 订单版本属于两个独立命名空间，禁止混用。订单确认不是
“已提交即成功”：版本漂移或已由另一请求提交都会拒绝并要求重新审批。

服务 token 或 Approval 验签密钥轮换后必须重启 MCP 服务，使新 verifier 生效；部署验收需先用
旧 token 请求 `/mcp` 并确认 401，再用新 token 完成 initialize/tools-list 只读探针。轮换不能
只修改环境文件而继续复用旧进程。

## 2. 工具清单

### 工具 1：`get_dashboard`

**描述**：获取工作台概览，包括全局指标、流程待办、已中止订单、草稿订单、最近动态。

**输入**：无

**输出**：
```json
{
  "metrics": {
    "customers": 12,
    "in_progress": 8,
    "suspended": 2,
    "drafts": 3,
    "monthly_amount": "45000.00"
  },
  "workflow_summary": [
    { "key": "SAMPLE_COMMUNICATION", "label": "样品沟通", "sample_count": 3, "formal_count": 0 }
  ],
  "suspended_orders": [
    { "id": "u1", "code": "SO-260820-001", "name": "繁星牛肉饼", "type": "sample", "reason": "客户取消" }
  ],
  "draft_orders": [
    { "id": "u2", "code": "SO-260820-002", "name": "牛肉测试", "type": "sample" }
  ],
  "recent_logs": [
    { "action": "advance", "entity_type": "order", "entity_name": "繁星牛肉饼", "operator": "张经理", "created_at": "2026-08-24T10:00:00" }
  ]
}
```

---

### 工具 2：`search_customers`

**描述**：按关键词或状态搜索客户列表。关键词匹配客户名称、编号、公司名、联系人或电话。

**输入**：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| keyword | string | 否 | 匹配名称/编号/公司/联系人/电话 |
| status | string | 否 | 客户状态：潜在 / 合作中 / 暂停 |
| limit | integer | 否 | 返回条数，默认 20 |

**输出**：
```json
{
  "total": 12,
  "items": [
    {
      "id": "c1", "code": "KH-001", "name": "繁星食品",
      "company_name": "繁星食品有限公司", "contact_name": "张总", "phone": "13800000000",
      "status": "合作中",
      "demand_count": 3, "sample_order_count": 2, "formal_order_count": 1,
      "created_at": "2026-08-20T09:00:00"
    }
  ]
}
```

---

### 工具 3：`get_customer_detail`

**描述**：查单个客户详情，**连带返回**其需求列表、模板列表、样品订单列表、正式订单列表。

**输入**（三选一，至少传一个）：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| customer_id | string | 否 | 客户 ID |
| customer_code | string | 否 | 客户编号 |
| customer_name | string | 否 | 客户名称 |

**输出**：
```json
{
  "customer": {
    "id": "c1", "code": "KH-001", "name": "繁星食品",
    "company_name": "...", "contact_name": "张总", "phone": "...",
    "status": "合作中", "category": "连锁餐饮", "industry": "餐饮",
    "address": "...", "notes": "...", "created_at": "..."
  },
  "demands": [
    { "id": "d1", "code": "XQ-001", "name": "肥牛卷需求", "expected_delivery_date": "2026-11-20" }
  ],
  "templates": [
    { "id": "t1", "code": "MB-001", "name": "肥牛卷", "status": "已供应" }
  ],
  "sample_orders": [
    { "id": "o1", "code": "SO-001", "name": "繁星牛肉饼", "workflow_status": "样品沟通", "is_submitted": true }
  ],
  "formal_orders": [
    { "id": "o2", "code": "FO-001", "name": "正式订单", "workflow_status": "订单沟通", "is_submitted": true }
  ]
}
```

---

### 工具 4：`search_demands`

**描述**：查客户需求列表，可按客户或关键词过滤。

**输入**：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| customer_id | string | 否 | 限定某客户 |
| keyword | string | 否 | 匹配需求名称/产品名 |
| limit | integer | 否 | 默认 20 |

**输出**：
```json
{
  "total": 5,
  "items": [
    {
      "id": "d1", "code": "XQ-001", "name": "肥牛卷需求",
      "customer_name": "繁星食品", "product_name": "肥牛卷",
      "expected_delivery_date": "2026-11-20", "created_at": "..."
    }
  ]
}
```

---

### 工具 5：`search_templates`

**描述**：查样品模板列表，可按关键词、客户、供应状态过滤。

**输入**：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| keyword | string | 否 | 匹配模板名称/编号/产品名 |
| customer_id | string | 否 | 限定某客户 |
| status | string | 否 | UNSUPPLIED / SUPPLIED |
| limit | integer | 否 | 默认 20 |

**输出**：
```json
{
  "total": 8,
  "items": [
    {
      "id": "t1", "code": "MB-001", "name": "肥牛卷",
      "customer_name": "繁星食品", "product_name": "肥牛卷",
      "unit_price": "45.00", "pricing_unit": "kg",
      "status": "已供应", "created_at": "..."
    }
  ]
}
```

---

### 工具 6：`get_template_detail`

**描述**：查单个模板详情，含完整产品规格（基础信息 + 规格 + 价格）。

**输入**（三选一）：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| template_id | string | 否 | 模板 ID |
| template_code | string | 否 | 模板编号 |
| template_name | string | 否 | 模板名称 |

**输出**：
```json
{
  "id": "t1", "code": "MB-001", "name": "肥牛卷",
  "customer_name": "繁星食品", "status": "已供应",
  "product_name": "肥牛卷", "product_category": "牛肉",
  "raw_material_part": "牛腩", "meat_grade": "A级",
  "processing_method": "切片", "product_form": "卷",
  "fat_lean_ratio": "3:7", "cut_length": "20", "length_unit": "cm",
  "unit_price": "45.00", "pricing_unit": "kg", "price_currency": "元",
  "notes": "...", "created_at": "..."
}
```

---

### 工具 7：`search_suppliers`

**描述**：查供应商列表，可按关键词或状态过滤。

**输入**：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| keyword | string | 否 | 匹配名称/编号/联系人/电话 |
| status | string | 否 | 供应商状态 |
| limit | integer | 否 | 默认 20 |

**输出**：
```json
{
  "total": 4,
  "items": [
    { "id": "s1", "code": "GYS-001", "name": "宏源牛肉", "contact_name": "李总", "phone": "13900000000", "status": "合作中" }
  ]
}
```

---

### 工具 8：`search_orders`

**描述**：查订单列表（样品 + 正式），支持 4 个过滤维度：客户、流程状态、订单类型、交付日期范围。

**输入**：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| type | string | 否 | sample / formal，不传则都查 |
| customer | string | 否 | 客户名称或编号 |
| status | string | 否 | 流程状态（含 SUSPENDED） |
| keyword | string | 否 | 匹配订单名/编号/产品名 |
| date_from | string | 否 | 交付日期起（YYYY-MM-DD） |
| date_to | string | 否 | 交付日期止（YYYY-MM-DD） |
| limit | integer | 否 | 默认 20 |

**输出**：
```json
{
  "total": 15,
  "items": [
    {
      "id": "o1", "code": "SO-260820-001", "name": "繁星牛肉饼",
      "type": "sample", "customer_name": "繁星食品",
      "workflow_status": "SAMPLE_COMMUNICATION",
      "workflow_status_label": "样品沟通",
      "is_submitted": true, "is_suspended": false,
      "delivery_date": "2026-11-20",
      "settlement_amount": "45000.00",
      "item_count": 3
    }
  ]
}
```

---

### 工具 9：`get_order_detail`

**描述**：查单个订单详情，含产品明细、流程进度、中止原因、结账金额。日志另用 `get_order_logs` 查。

**输入**（二选一）：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| order_code | string | 否 | 订单编号，如 SO-260820-001 |
| order_name | string | 否 | 订单名称 |

**输出**：
```json
{
  "id": "o1", "code": "SO-260820-001", "name": "繁星牛肉饼",
  "type": "sample", "customer_name": "繁星食品",
  "workflow_status": "SAMPLE_COMMUNICATION",
  "workflow_status_label": "样品沟通",
  "is_submitted": true, "is_suspended": false, "suspended_reason": null,
  "delivery_date": "2026-11-20", "delivery_address": "...",
  "settlement_period": "月结", "settlement_method": "转账",
  "settlement_amount": "45000.00",
  "notes": "...",
  "items": [
    {
      "id": "i1", "product_name": "肥牛卷",
      "quantity_per_unit": "5", "quantity_unit": "kg",
      "unit_count": 10, "total_quantity": "50",
      "unit_price": "45.00", "pricing_unit": "kg",
      "supplier_name": "宏源牛肉"
    }
  ]
}
```

---

### 工具 10：`get_order_logs`

**描述**：查某个订单从创建到现在的操作轨迹（创建、提交、推进、中止、恢复等）。

**输入**（二选一）：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| order_code | string | 否 | 订单编号 |
| order_name | string | 否 | 订单名称 |

**输出**：
```json
[
  {
    "id": "l1", "action": "create", "action_label": "创建",
    "operator": "张经理", "created_at": "2026-08-20T09:00:00",
    "change_detail": "..."
  },
  {
    "id": "l2", "action": "submit", "action_label": "提交",
    "operator": "张经理", "created_at": "2026-08-21T10:00:00",
    "change_detail": "..."
  }
]
```

---

### 工具 11：`get_entity_logs`

**描述**：查任意记录（客户/需求/模板/供应商/订单）的操作日志。

**输入**：
| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| entity_type | string | 是 | customer / demand / template / supplier / order |
| entity_id | string | 是 | 记录 ID |

**输出**：同 `get_order_logs` 的日志列表结构。

---

## 3. Phase 2 预告（未实现）

预演类工具（只读，不落库）：
- `preview_submit_order` —— 校验草稿缺什么，算结账金额
- `preview_advance_order` —— 返回"当前状态 → 下一状态"
- `preview_suspend_order` —— 提示"将中止，需填原因"
- `preview_resume_order` —— 提示"将恢复到中止前状态"
- `preview_delete_order` —— 列出将删除的订单及明细
