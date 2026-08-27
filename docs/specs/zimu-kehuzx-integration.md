# Zimu → Kehuzx 客户订单闭环规格补充

## Problem Statement

Zimu 已能接收企业微信材料、运行受控 Agent、记录订单草稿与复核事项，但尚未把一次客户沟通、Agent 基于客户订单中心事实生成的建议、真实 +1 人工确认以及确认后的客户、样品和正式订单写入串成可追溯闭环。Kehuzx 已有客户订单中心 UI、API 与 MCP 查询/写入工具，但当前写工具使用固定操作人，缺少服务身份认证、请求幂等、严格状态门禁和写后不确定结果对账，不能直接作为生产写入边界。

## Solution

以 Zimu 的 Business Follow-up、Business Follow-up Draft、Approval 和 Assignment 为人工控制面，以 Kehuzx 为 Customer、Demand、Sample Order、Formal Order 与商务条件的权威记录系统。Agent 只能通过受控的 Kehuzx 只读工具整理事实并生成版本化草稿；确认之后的外部写入由确定性 Worker 使用受认证 MCP 契约执行。每次写入都绑定 Approval、真实操作人、稳定幂等键、请求 ID、payload hash 和可回读的外部实体 ID，无法确定是否已经生效的请求进入 Reconciliation Required，禁止盲目重放。

代码通过 `jry21223/kehuzx` 独立 fork 交付，跨仓规格与实施票继续统一保存在 `rgfan123/zimu`。Zimu 与 Kehuzx 在 zimupc 上作为两个可独立升级和回滚的 Compose 项目运行，通过私有 Docker 网络通信；Kehuzx MCP 不直接暴露公网，页面由 Zimu Nginx 统一代理。

## User Stories

1. As an 一线员工, I want to 提交客户沟通材料和大体草稿, so that 原始证据先于任何模型处理被可靠保存。
2. As a +1 审批人, I want to 显式选择专属 Agent 并发起整理, so that 未判断价值的材料不会自动消耗模型或推进业务。
3. As a 专属 Agent, I want to 查询 Kehuzx 的现有 Customer、Demand 和历史 Order, so that 建议基于当前权威事实。
4. As a 专属 Agent, I want to 只能看到获批的只读工具, so that 模型不能直接创建或确认客户订单中心事实。
5. As a +1 审批人, I want to 核对带证据引用和上游实体 ID 的 Business Follow-up Draft, so that 我能区分 Zimu 推断与 Kehuzx 事实。
6. As a +1 审批人, I want to 对一个明确草稿版本作出确认、重做、需补充或暂不推进决定, so that 旧版本和重复点击不能覆盖新决定。
7. As a 系统审计人员, I want to 将 Approval 关联到真实操作人、Agent run、工具调用和企微事件, so that 模型身份不会被记录为人工确认人。
8. As a 客户运营人员, I want to 在确认后幂等创建或关联唯一 Customer, so that 重试不会制造重复客户。
9. As a 样品运营人员, I want to 将确认后的样品需求及商务条件写入 Sample Order, so that 模糊或过期草稿不会污染样品流程。
10. As a 订单运营人员, I want to 依次创建 Formal Order 草稿、写入商务条件和来源备注并确认订单, so that 每一步都能独立回读和对账。
11. As a 系统运营人员, I want to 区分写前失败、明确拒绝和提交后结果不确定, so that 只有可证明未提交的失败才自动重试。
12. As a 系统运营人员, I want to 在 Reconciliation Required 时先按请求 ID、幂等键或外部实体 ID 回读, so that 不会通过重复写伪造成功。
13. As a 任务负责人, I want to 查看每个 Assignment 的目标、执行者、来源 Approval 和当前结局, so that 后续责任不会隐藏在 Agent 文本中。
14. As a 业务人员, I want to 在确认后获得由权威事实生成的 Excel 和企微文件消息, so that 正式单元格不由模型自由生成。
15. As a 部署人员, I want to 独立升级或回滚 Kehuzx, so that 客户订单中心故障不会要求重建 Zimu 数据卷。
16. As a 安全负责人, I want to 轮换 MCP 服务凭据并限制网络边界, so that 公开端口和仓库默认密钥不能成为生产入口。
17. As a 验收人员, I want to 分开看到候选提交、CI、合并、部署、只读探针、真实写入、回读一致和用户确认, so that 任一技术绿灯不会冒充完整业务验收。
18. As a 维护者, I want to 保留 `rgfan123/kehuzx` 为只读 upstream 并在自己的 fork 开发, so that 并行协作不会覆盖同事仓库或丢失上游更新来源。

## Implementation Decisions

- `rgfan123/zimu#127` 是父规格，`#130` 至 `#134` 保留为既有业务纵切；补充票只填补基础、安全、交付和部署缺口，不重复已有范围。
- Kehuzx 交付 fork 固定从上游 `d7b5761` 起步；Zimu 集成线固定从本机已收敛并包含当前部署能力的 `5810ea6` 起步。两条实施线都使用独立分支，不能在其他开发者的脏主目录直接修改。
- Zimu 拥有 Business Follow-up、Business Follow-up Draft、Approval、Assignment、Agent run 与企微交互证据；Kehuzx 拥有 Customer、Demand、Sample Order、Formal Order、商务条件和其内部流程日志。两边只通过稳定 ID 和请求证据关联，不共享业务表。
- Agent 的 Kehuzx 工具白名单只包含客户、需求、样品、订单和日志查询。创建、更新、确认及状态推进工具不进入 Agent allowlist。
- Kehuzx MCP 请求必须经过服务身份认证。真实人工主体从 Zimu 已验证的 Approval 上下文投影，不能信任模型参数、固定 `MCP` 操作人或调用方自报身份。
- 每个写操作使用稳定幂等键、逻辑目标、payload hash、Approval 引用和请求 ID。相同键与相同 payload 返回首次结果；相同键与不同 payload 被拒绝。
- Kehuzx 保存外部请求执行记录及结果快照。写前失败可安全重试；明确业务拒绝为 Failed；已提交后超时、断线或进程中断进入 Reconciliation Required。
- `order_type` 只接受 `sample` 或 `formal`，Formal Order 创建路径必须显式传 `formal`。实体引用、状态迁移和确认顺序由 Kehuzx 确定性校验，不能用通用状态修改工具越级。
- Zimu Worker 将客户关联、样品写入、Formal Order 草稿创建、商务条件、来源备注和订单确认记录为独立外部步骤。一个步骤失败不抹掉已确认事实，也不盲目重复已经可能成功的步骤。
- Business Follow-up 原始证据在 Agent 或网络调用前持久化。每次整理和重做生成不可覆盖的新 Business Follow-up Draft 版本，旧任务结果受版本 fence 保护。
- Approval 与 Assignment 分阶段持久化。确认事务不包含远端 MCP 调用；外部执行通过持久化异步任务领取、租约和重启恢复推进。
- Excel 只从 confirmed version 与权威主数据确定性生成。Agent 只能提供摘要，不能写正式单元格或持有企微媒体凭据。
- Kehuzx 使用独立 Compose 项目和独立 PostgreSQL 卷；部署默认空正式库，不播种演示数据。生产密钥只存在于部署环境。
- Kehuzx MCP 仅通过私有 Docker 网络供 Zimu 使用；用户界面通过 Zimu Nginx 代理，不开放裸 MCP 公网端口。
- 首次真实客户、样品或 Formal Order 写入需要单独批准的测试数据与执行授权；本规格授权代码、推送、部署和只读探针，不自动授权生产写入。

## Testing Decisions

- 核心验收只设一条最高层跨栈接缝：从 Zimu 的真实材料入口开始，使用真实 PostgreSQL、AsyncTaskStore、AgentRuntimeFacade、Approval、Assignment、确定性 Worker、真实 MCP streamable HTTP 协议和 Kehuzx PostgreSQL，最终回读 Customer、Sample Order、Formal Order、商务条件及两边审计链。
- 核心验收中的模型 adapter 使用契约稳定的 stub，企微外端使用本地协议服务器；测试断言公开应用命令、MCP 帧、数据库业务结果、出站消息和审计证据，不断言私有方法调用次数。
- Kehuzx 增加协议级 MCP 合同测试，覆盖认证、tools/list 可见性、只读查询、写入幂等、payload 冲突、非法 order type、状态越级、部分完成和 Reconciliation Required 回读。
- Zimu 沿用现有 Spring Boot 应用级测试、AgentRuntimeFacade 工具绑定测试、AsyncTaskStore 租约测试、OrderDraft/ReviewCase 验收及企微 RFC6455 假服务器作为先例。
- 崩溃恢复测试覆盖 Agent 运行后落草稿前中断、Approval 后入队前中断、MCP 提交后断线、Worker 丢租、重复事件和并发点击。
- 部署验收使用固定提交和独立 release 目录，先备份并验证现有 Zimu 卷，再验证 Compose 健康、私有网络、认证失败路径、只读探针、重启恢复和回滚。健康 200 不能代替用户流程验收。
- CI 不连接真实模型、真实企微租户或生产客户数据。真实写入与用户确认单独记录。

## Out of Scope

- 不向 `rgfan123/kehuzx` 推送代码或自动创建上游 PR。
- 不重设计 Kehuzx 现有 UI；只增加身份、来源、幂等、外部请求和对账状态所必需的界面。
- 不允许 Agent 自动确认订单、创建客户、推进样品或 Formal Order 状态。
- 不建设通用 BPMN、通用跨系统事务或分布式两阶段提交。
- 不把 Zimu 与 Kehuzx 合并为一个数据库或一个部署项目。
- 不在首次部署中导入演示数据或执行未经单独授权的真实业务写入。
- 不把 Docker 健康检查、平台 ACK 或 CI 成功描述为真实业务闭环完成。

## Further Notes

- 上游 Kehuzx 仓库由用户同事维护，用户已明确确认拥有 fork、修改和部署授权。
- zimupc 当前运行 Zimu Compose，Kehuzx 尚无现存目录、容器、卷或端口占用，因此采用新空库部署，不覆盖既有 Kehuzx 数据。
- 当前 Kehuzx MCP 已包含读写工具，但文档仍声称只读，规格实施必须同步代码、工具可见性和文档，不能让部署人员误判安全边界。

