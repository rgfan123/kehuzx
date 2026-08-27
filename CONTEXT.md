# 客户订单中心

客户订单中心保存客户、需求、样品及正式订单的权威业务事实。Zimu 负责材料整理、人工审批与跨系统编排，只有经过明确人工确认的事实才能投影到客户订单中心。

## Language

**客户订单中心（Kehuzx）**:
客户、需求、样品订单、正式订单和商务条件的权威记录系统。
_Avoid_: Zimu、履约系统、Agent 平台

**Zimu**:
接收业务材料、生成可核对草稿、记录人工决定并编排后续执行责任的系统。
_Avoid_: 客户订单中心、Kehuzx

**Customer**:
客户订单中心内具有稳定身份的个人或组织记录；其他业务对象只能通过明确的 Customer 身份引用它。
_Avoid_: Receiver、联系人、操作人、账号

**Demand**:
Customer 明确表达、但尚未成为样品订单或正式订单的产品或合作需求。
_Avoid_: Order、Assignment

**Sample Order**:
为验证产品、规格或商务可行性而建立的样品业务记录，与 Formal Order 具有独立生命周期。
_Avoid_: Formal Order、Demand

**Formal Order**:
Customer 已确认进入正式交易流程的订单；其类型必须明确为 `formal`，不能由样品记录或模糊输入推断。
_Avoid_: Sample Order、Order Draft

**Business Follow-up**:
Zimu 中一次客户沟通及其原始证据、处理阶段和后续结果的业务记录。
_Avoid_: Customer、Order、Agent Run

**Business Follow-up Draft**:
基于固定证据版本产生、不可覆盖的业务建议版本；它在人工确认前不是客户订单中心的正式事实。
_Avoid_: Agent Definition Draft、Formal Order

**Approval**:
指定人工主体对一个明确草稿版本作出的可审计决定。
_Avoid_: Agent suggestion、card click、system acknowledgement

**Assignment**:
Approval 之后产生的执行责任，具有明确执行者、目标、状态和来源版本。
_Avoid_: Review Case、Approval、Agent Run

**Reconciliation Required**:
外部请求可能已经生效但无法可靠确认结果的业务状态；进入该状态后必须先回读核验，不能盲目重放写入。
_Avoid_: Failed、Retrying、Success

