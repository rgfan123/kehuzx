# 客户订单中心

面向内部运营人员的客户、样品及正式订单管理系统。业务依据见 `docs/01-业务需求文档.md`，技术与交互约束见其余 `docs` 文档。

## 已实现范围

- 客户档案、软删除、组合搜索、服务端分页和关联业务统计
- 客户详情，以及客户需求、样品模板、样品订单、正式订单标签页
- 单产品样品模板、模板状态、复制为新模板
- 供应商档案与订单产品级供应商关联；空值表示本公司供应
- 样品订单和正式订单主表、产品明细、交付与结账信息
- 模板加入订单时复制产品、规格、供价快照
- 草稿保存与提交校验
- 样品及正式订单顺序流程、中止、恢复和流程日志
- 客户、模板、订单等业务对象软删除
- 桌面、窄桌面和移动端响应式界面

## 技术栈

- 前端：React 19、TypeScript、Vite、Ant Design 5、React Router
- 后端：FastAPI、SQLAlchemy 2、Pydantic 2、Alembic
- Python：3.11–3.13（当前依赖组合不支持 Python 3.14）
- 正式数据库：PostgreSQL 16
- 测试：Pytest、FastAPI TestClient、Playwright

## 本地运行

### 1. 数据库

```powershell
docker compose up -d db
```

### 2. 后端

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
Copy-Item backend\.env.example backend\.env
Set-Location backend
..\.venv\Scripts\alembic.exe upgrade head
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
```

API 文档：http://127.0.0.1:8000/docs

### 3. MCP

在 `backend/.env` 中为本地环境设置彼此不同的 `MCP_READ_TOKEN`、
`MCP_FOLLOWUP_READ_TOKEN` 和 `MCP_WRITE_TOKEN`，需要测试写工具时再显式设置
`MCP_WRITE_ENABLED=1`：

```powershell
Set-Location backend
..\.venv\Scripts\python.exe -m app.mcp_server
```

MCP 地址为 `http://127.0.0.1:9100/mcp`。通用 Agent 客户端使用 read token，只能列出
查询工具；子牧客户跟进 Agent 使用 followup read token，只能列出五个批准的客户、需求和
订单查询工具；确定性 Worker 使用 write token，并且每次写工具调用都必须传递
`write_context`。其中 Approval grant 必须由 Zimu 使用独立签名密钥签发；生产环境禁止
复用仓库示例 secret，JWT、read token、followup read token、write token 与 Approval
签名密钥均须独立配置。

### 4. 前端

```powershell
Set-Location frontend
npm ci
npm run dev
```

页面：http://127.0.0.1:5173

前端工具链使用 Node.js `20.19+`（20.x）或 `22.12+`，Playwright 联调后端使用
Python `3.11`–`3.13`。Windows 可将 Python 虚拟环境建在仓库根目录 `.venv`；若使用
其他路径，运行 E2E 前设置 `KEHUZX_E2E_PYTHON` 为该环境的 `python.exe` 完整路径。

## 演示模式

无需 PostgreSQL 时，可使用进程内 SQLite 和演示数据：

```powershell
Set-Location backend
$env:DATABASE_URL='sqlite:///:memory:'
$env:SEED_DEMO='true'
..\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000
```

演示数据只在当前后端进程内存在，重启后会重新生成。

## 验证命令

```powershell
Set-Location backend
$env:DATABASE_URL='sqlite:///:memory:'
..\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
..\.venv\Scripts\alembic.exe upgrade head

Set-Location ..\frontend
npm ci
npm run lint
npm run build
npm run test:e2e
```

`npm run test:e2e` 会启动受控的 SQLite 演示后端（`127.0.0.1:8000`）与前端
（`127.0.0.1:5174`），结束后自动关闭；启动失败时会保留对应服务日志。首次在新机器
运行 Playwright 时先执行 `npx playwright install chromium`。

## 已确认业务规则

- 总体数量始终由单份数量乘以份数计算，不允许人工覆盖。
- 结账金额当前由使用者填写，允许为 0。
- 样品订单完成后由使用者确认是否把模板更新为“已被供应”，不静默自动修改。
- 正式订单可由模板创建，并预留来源样品订单字段。
- REST 操作人来自登录用户；MCP 写操作人来自受认证 Zimu Worker 提交的 Approval 上下文。
