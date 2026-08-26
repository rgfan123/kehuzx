"""Authenticated MCP server for 客户订单中心。

Agent 服务身份只能列出和调用业务查询工具。确定性 Zimu Worker 使用独立写 token，
写操作必须携带经过 Approval 归因的 write_context，并持久化幂等与对账证据。

运行方式（backend 目录下）：
    python -m app.mcp_server
"""

import os
import secrets
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from app import models
from app.config import settings
from app.database import SessionLocal
from app.enums import FORMAL_FLOW_TEXT, SAMPLE_FLOW_TEXT
from app.mcp_write import McpWriteContext, VerifiedApproval, execute_write, get_write_request
from app.services import (
    PRODUCT_FIELD_NAMES,
    append_business_note_service,
    create_customer_service,
    create_order_draft_service,
    link_business_entities_service,
    order_to_dict,
    submit_order_service,
    update_business_status_service,
    update_commercial_terms_service,
    update_customer_service,
    update_order_draft_service,
)

# ── 常量映射（返回原始值 + 中文 label）─────────────────────────────────

WORKFLOW_LABELS: dict[str, str] = {**SAMPLE_FLOW_TEXT, **FORMAL_FLOW_TEXT}
TEMPLATE_STATUS_LABELS: dict[str, str] = {"UNSUPPLIED": "未供应", "SUPPLIED": "已供应"}
ACTION_LABELS: dict[str, str] = {
    "create": "创建", "update": "更新", "delete": "删除",
    "create_from_demand": "从需求创建", "duplicate": "复制",
    "status_change": "状态变更", "login": "登录",
    "submit": "提交", "advance": "推进", "suspend": "中止", "resume": "恢复",
}
ENTITY_LABELS: dict[str, str] = {
    "customer": "客户", "demand": "需求", "template": "模板",
    "supplier": "供应商", "order": "订单", "user": "用户",
}

INSTRUCTIONS = (
    "这是「客户订单中心」的受认证 MCP 接口，用于肉类供应链的客户、需求、样品模板、"
    "供应商与订单管理。Agent read token 只能看到只读查询；写工具仅对确定性 Zimu Worker "
    "开放，并要求 Approval 归因、持久幂等和请求回读。"
    "状态字段会同时返回原始值（如 SAMPLE_COMMUNICATION）和中文名称（如 样品沟通）。"
    "查询订单时可用订单编号（如 SO-260820-001）或订单名称二选一。"
)

WRITE_TOOL_NAMES = frozenset({
    "create_customer",
    "update_customer",
    "create_order_draft",
    "update_order_draft",
    "confirm_order",
    "create_sample_request",
    "update_sample",
    "update_business_status",
    "update_commercial_terms",
    "append_business_note",
    "link_business_entities",
    "get_mcp_write_request",
})

FOLLOWUP_READ_TOOL_NAMES = frozenset({
    "search_customers",
    "get_customer_detail",
    "search_demands",
    "search_orders",
    "get_order_detail",
})


def _has_scope(scope: str) -> bool:
    access_token = get_access_token()
    return access_token is not None and scope in access_token.scopes


def _canonical_business_entity_type(entity_type: str) -> str:
    normalized = (entity_type or "").strip().lower()
    if normalized in {"sample", "sample_order"}:
        return "sample"
    if normalized in {"formal", "formal_order", "order"}:
        return "formal"
    if normalized in {"demand", "customer_demand", "customer_requirement"}:
        return "demand"
    return normalized


def _strict_order_type(order_type: str | None) -> str:
    if order_type not in {"sample", "formal"}:
        raise ToolError("ORDER_TYPE_INVALID: order_type 只接受 sample 或 formal")
    return order_type


class ScopedFastMCP(FastMCP):
    """Keep write tools outside the Agent-facing MCP interface."""

    async def list_tools(self):
        tools = await super().list_tools()
        if _has_scope("kehuzx:write"):
            return tools
        if _has_scope("kehuzx:followup-read"):
            return [tool for tool in tools if tool.name in FOLLOWUP_READ_TOOL_NAMES]
        return [tool for tool in tools if tool.name not in WRITE_TOOL_NAMES]

    async def call_tool(self, name: str, arguments: dict[str, Any]):
        if _has_scope("kehuzx:followup-read") and name not in FOLLOWUP_READ_TOOL_NAMES:
            raise ToolError("客户跟进服务身份无此工具权限")
        if name in WRITE_TOOL_NAMES and not _has_scope("kehuzx:write"):
            raise ToolError("当前服务身份无 Kehuzx 写权限")
        return await super().call_tool(name, arguments)


class StaticServiceTokenVerifier:
    """Verify deployment-provided tokens without embedding credentials in code."""

    def __init__(
        self,
        read_token: str | None,
        write_token: str | None,
        followup_read_token: str | None = None,
    ):
        self._read_token = read_token
        self._write_token = write_token
        self._followup_read_token = followup_read_token

    async def verify_token(self, token: str) -> AccessToken | None:
        if self._write_token and secrets.compare_digest(token, self._write_token):
            return AccessToken(
                token=token,
                client_id="zimu-worker",
                subject="zimu-worker",
                scopes=["kehuzx:read", "kehuzx:write"],
            )
        if self._followup_read_token and secrets.compare_digest(
            token, self._followup_read_token
        ):
            return AccessToken(
                token=token,
                client_id="zimu-followup-agent",
                subject="zimu-followup-agent",
                scopes=["kehuzx:read", "kehuzx:followup-read"],
            )
        if self._read_token and secrets.compare_digest(token, self._read_token):
            return AccessToken(
                token=token,
                client_id="zimu-agent",
                subject="zimu-agent",
                scopes=["kehuzx:read"],
            )
        return None


mcp = ScopedFastMCP(
    "客户订单中心",
    instructions=INSTRUCTIONS,
    host="0.0.0.0",
    port=9100,
    streamable_http_path="/mcp",
    token_verifier=StaticServiceTokenVerifier(
        settings.mcp_read_token,
        settings.mcp_write_token,
        settings.mcp_followup_read_token,
    ),
    auth=AuthSettings(
        issuer_url=settings.mcp_issuer_url,
        resource_server_url=settings.mcp_resource_server_url,
        required_scopes=["kehuzx:read"],
    ),
)

# ── Helpers ────────────────────────────────────────────────────────────


def _serialize(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, str)):
        return value
    return str(value)


def _clean(obj: Any) -> Any:
    """递归把 dict/list 里的 Decimal/datetime 序列化成 JSON 兼容类型。"""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    return _serialize(obj)


def _active(model: Any) -> Any:
    return model.deleted_at.is_(None)


def _db() -> Session:
    return SessionLocal()


def _require_write() -> None:
    """写工具开关：默认关闭，需设置环境变量 MCP_WRITE_ENABLED=1 才允许写。"""
    if os.getenv("MCP_WRITE_ENABLED", "").strip().lower() not in ("1", "true", "yes", "on"):
        raise RuntimeError("MCP 写功能未启用，请设置环境变量 MCP_WRITE_ENABLED=1 后重试")


def _match_score(c: Any, keyword: str | None, customer_name: str | None,
                 company_name: str | None, contact_name: str | None, phone: str | None) -> int:
    """根据命中字段数计算匹配度（0-100），供上游 AI 判断是否已存在同客户。"""
    score = 0
    if customer_name and c.name == customer_name:
        score += 100
    if company_name and c.company_name and company_name == c.company_name:
        score += 80
    if contact_name and c.contact_name and contact_name == c.contact_name:
        score += 60
    if phone and c.phone and phone == c.phone:
        score += 70
    if keyword:
        k = keyword.lower()
        for field in (c.name, c.code, c.company_name, c.contact_name, c.phone):
            if field and k in field.lower():
                score += 30
    return min(score, 100)


def _get_sample(db: Session, sample_id: str) -> Any:
    return db.scalar(select(models.SampleOrder).where(
        models.SampleOrder.id == sample_id, _active(models.SampleOrder)))


def _find_customer(db: Session, customer_id: str | None, customer_code: str | None, customer_name: str | None):
    if customer_id:
        return db.scalar(select(models.Customer).where(
            models.Customer.id == customer_id, _active(models.Customer)))
    if customer_code:
        return db.scalar(select(models.Customer).where(
            models.Customer.code == customer_code, _active(models.Customer)))
    if customer_name:
        return db.scalar(select(models.Customer).where(
            models.Customer.name == customer_name, _active(models.Customer)))
    return None


def _find_order(db: Session, order_code: str | None, order_name: str | None):
    if order_code:
        for model in (models.SampleOrder, models.FormalOrder):
            order = db.scalar(select(model).options(joinedload(model.customer)).where(
                model.code == order_code, _active(model)))
            if order:
                return order
    if order_name:
        for model in (models.SampleOrder, models.FormalOrder):
            order = db.scalar(select(model).options(joinedload(model.customer)).where(
                model.name == order_name, _active(model)))
            if order:
                return order
    return None


def _order_summary(order: Any, order_type: str) -> dict:
    return {
        "id": order.id,
        "code": order.code,
        "name": order.name,
        "type": order_type,
        "customer_id": order.customer_id,
        "customer_name": order.customer.name if order.customer else None,
        "workflow_status": order.workflow_status,
        "workflow_status_label": WORKFLOW_LABELS.get(order.workflow_status, order.workflow_status) if order.workflow_status else None,
        "is_submitted": order.is_submitted,
        "is_suspended": order.is_suspended,
        "delivery_date": _serialize(order.delivery_date),
        "settlement_amount": _serialize(order.settlement_amount),
        "item_count": len(order.items),
        "created_at": _serialize(order.created_at),
    }


def _log_item(log: Any) -> dict:
    return {
        "id": log.id,
        "action": log.action,
        "action_label": ACTION_LABELS.get(log.action, log.action),
        "entity_type": log.entity_type,
        "entity_type_label": ENTITY_LABELS.get(log.entity_type, log.entity_type),
        "entity_name": log.entity_name,
        "record_code": log.record_code,
        "operator": log.operator,
        "change_detail": log.change_detail,
        "created_at": _serialize(log.created_at),
    }


# ── 工具 1：工作台概览 ──────────────────────────────────────────────────


@mcp.tool()
def get_dashboard() -> dict:
    """获取工作台概览：全局指标、流程待办、已中止订单、草稿订单、最近动态。"""
    db = _db()
    try:
        today = date.today()
        month_start = today.replace(day=1)

        customer_count = db.scalar(select(func.count(models.Customer.id)).where(_active(models.Customer))) or 0

        def _count(model, **conds):
            q = select(func.count(model.id))
            for k, v in conds.items():
                q = q.where(getattr(model, k).is_(v) if isinstance(v, bool) else getattr(model, k) == v)
            return db.scalar(q) or 0

        in_progress = (_count(models.SampleOrder, is_submitted=True, is_suspended=False)
                       + _count(models.FormalOrder, is_submitted=True, is_suspended=False))
        suspended = _count(models.SampleOrder, is_suspended=True) + _count(models.FormalOrder, is_suspended=True)
        drafts = _count(models.SampleOrder, is_submitted=False) + _count(models.FormalOrder, is_submitted=False)

        def _monthly_amount(model):
            return db.scalar(select(func.coalesce(func.sum(model.settlement_amount), 0)).where(
                model.delivery_date >= month_start, model.delivery_date <= today)) or 0

        monthly_amount = _monthly_amount(models.SampleOrder) + _monthly_amount(models.FormalOrder)

        workflow_summary = []
        for key, label in SAMPLE_FLOW_TEXT.items():
            cnt = _count(models.SampleOrder, workflow_status=key, is_suspended=False)
            workflow_summary.append({"key": key, "label": label, "sample_count": cnt, "formal_count": 0})
        for key, label in FORMAL_FLOW_TEXT.items():
            cnt = _count(models.FormalOrder, workflow_status=key, is_suspended=False)
            existing = next((w for w in workflow_summary if w["key"] == key), None)
            if existing:
                existing["formal_count"] = cnt
            else:
                workflow_summary.append({"key": key, "label": label, "sample_count": 0, "formal_count": cnt})

        suspended_orders = []
        for model, t in ((models.SampleOrder, "sample"), (models.FormalOrder, "formal")):
            for o in db.scalars(select(model).where(model.is_suspended.is_(True))
                                .order_by(model.updated_at.desc()).limit(5)).all():
                suspended_orders.append({
                    "id": o.id, "code": o.code, "name": o.name, "type": t,
                    "reason": o.suspended_reason or "",
                })

        draft_orders = []
        for model, t in ((models.SampleOrder, "sample"), (models.FormalOrder, "formal")):
            for o in db.scalars(select(model).where(model.is_submitted.is_(False))
                                .order_by(model.created_at.desc()).limit(5)).all():
                draft_orders.append({"id": o.id, "code": o.code, "name": o.name, "type": t})

        recent_logs = []
        for log in db.scalars(select(models.OperationLog)
                              .order_by(models.OperationLog.created_at.desc()).limit(10)).all():
            recent_logs.append({
                "action": log.action, "action_label": ACTION_LABELS.get(log.action, log.action),
                "entity_type": log.entity_type, "entity_type_label": ENTITY_LABELS.get(log.entity_type, log.entity_type),
                "entity_name": log.entity_name, "operator": log.operator,
                "created_at": _serialize(log.created_at),
            })

        return {
            "metrics": {
                "customers": customer_count,
                "in_progress": in_progress,
                "suspended": suspended,
                "drafts": drafts,
                "monthly_amount": str(monthly_amount),
            },
            "workflow_summary": workflow_summary,
            "suspended_orders": suspended_orders,
            "draft_orders": draft_orders,
            "recent_logs": recent_logs,
        }
    finally:
        db.close()


# ── 工具 2：查客户列表 ──────────────────────────────────────────────────


@mcp.tool()
def search_customers(
    keyword: str | None = None,
    customer_name: str | None = None,
    company_name: str | None = None,
    contact_name: str | None = None,
    phone: str | None = None,
    status: str | None = None,
    limit: int = 20,
) -> dict:
    """搜索客户（写入前查重）。keyword 模糊匹配名称/编号/公司/联系人/电话；customer_name/company_name/contact_name/phone 为精确过滤。返回 match_score（0-100）辅助判断是否已存在。"""
    db = _db()
    try:
        q = select(models.Customer).where(_active(models.Customer)).order_by(models.Customer.created_at.desc())
        if keyword:
            p = f"%{keyword}%"
            q = q.where(or_(
                models.Customer.name.ilike(p), models.Customer.code.ilike(p),
                models.Customer.company_name.ilike(p), models.Customer.contact_name.ilike(p),
                models.Customer.phone.ilike(p)))
        if customer_name:
            q = q.where(models.Customer.name == customer_name)
        if company_name:
            q = q.where(models.Customer.company_name == company_name)
        if contact_name:
            q = q.where(models.Customer.contact_name == contact_name)
        if phone:
            q = q.where(models.Customer.phone == phone)
        if status:
            q = q.where(models.Customer.status == status)
        customers = db.scalars(q.limit(max(1, min(limit, 100)))).all()
        items = []
        for c in customers:
            items.append({
                "id": c.id, "customer_id": c.id, "code": c.code,
                "name": c.name, "customer_name": c.name,
                "company_name": c.company_name, "contact_name": c.contact_name, "phone": c.phone,
                "status": c.status, "category": c.category, "industry": c.industry,
                "match_score": _match_score(c, keyword, customer_name, company_name, contact_name, phone),
                "demand_count": db.scalar(select(func.count()).where(
                    models.CustomerDemand.customer_id == c.id, _active(models.CustomerDemand))) or 0,
                "sample_order_count": db.scalar(select(func.count()).where(
                    models.SampleOrder.customer_id == c.id, _active(models.SampleOrder))) or 0,
                "formal_order_count": db.scalar(select(func.count()).where(
                    models.FormalOrder.customer_id == c.id, _active(models.FormalOrder))) or 0,
                "created_at": _serialize(c.created_at),
            })
        return {"total": len(items), "items": items}
    finally:
        db.close()


# ── 工具 3：查客户详情（连带返回需求/模板/订单）───────────────────────────


@mcp.tool()
def get_customer_detail(customer_id: str | None = None, customer_code: str | None = None, customer_name: str | None = None) -> dict:
    """查单个客户详情，连带返回其需求列表、模板列表、样品订单列表、正式订单列表。customer_id/customer_code/customer_name 三选一。"""
    if not customer_id and not customer_code and not customer_name:
        return {"error": "请提供 customer_id、customer_code 或 customer_name 之一"}
    db = _db()
    try:
        customer = _find_customer(db, customer_id, customer_code, customer_name)
        if not customer:
            return {"error": "客户不存在"}

        def _demand_summary(d):
            return {"id": d.id, "code": d.code, "name": d.name,
                    "product_name": d.product_name,
                    "expected_delivery_date": _serialize(d.expected_delivery_date),
                    "created_at": _serialize(d.created_at)}

        def _template_summary(t):
            return {"id": t.id, "code": t.code, "name": t.name,
                    "product_name": t.product_name,
                    "status": t.status, "status_label": TEMPLATE_STATUS_LABELS.get(t.status, t.status),
                    "unit_price": _serialize(t.unit_price), "pricing_unit": t.pricing_unit,
                    "created_at": _serialize(t.created_at)}

        demands = [_demand_summary(d) for d in db.scalars(
            select(models.CustomerDemand).where(models.CustomerDemand.customer_id == customer.id,
                                                 _active(models.CustomerDemand))
            .order_by(models.CustomerDemand.created_at.desc()).limit(50)).all()]
        templates = [_template_summary(t) for t in db.scalars(
            select(models.SampleTemplate).where(models.SampleTemplate.customer_id == customer.id,
                                                _active(models.SampleTemplate))
            .order_by(models.SampleTemplate.created_at.desc()).limit(50)).all()]
        sample_orders = [_order_summary(o, "sample") for o in db.scalars(
            select(models.SampleOrder).options(joinedload(models.SampleOrder.customer))
            .where(models.SampleOrder.customer_id == customer.id, _active(models.SampleOrder))
            .order_by(models.SampleOrder.created_at.desc()).limit(50)).all()]
        formal_orders = [_order_summary(o, "formal") for o in db.scalars(
            select(models.FormalOrder).options(joinedload(models.FormalOrder.customer))
            .where(models.FormalOrder.customer_id == customer.id, _active(models.FormalOrder))
            .order_by(models.FormalOrder.created_at.desc()).limit(50)).all()]

        return {
            "customer": {
                "id": customer.id, "code": customer.code, "name": customer.name,
                "company_name": customer.company_name, "contact_name": customer.contact_name,
                "phone": customer.phone, "wechat": customer.wechat,
                "status": customer.status, "category": customer.category, "industry": customer.industry,
                "address": customer.address, "notes": customer.notes,
                "created_at": _serialize(customer.created_at),
            },
            "demands": demands,
            "templates": templates,
            "sample_orders": sample_orders,
            "formal_orders": formal_orders,
        }
    finally:
        db.close()


# ── 工具 4：查需求列表 ──────────────────────────────────────────────────


@mcp.tool()
def search_demands(customer_id: str | None = None, keyword: str | None = None, limit: int = 20) -> dict:
    """查客户需求列表，可按客户或关键词（需求名称/产品名）过滤。"""
    db = _db()
    try:
        q = select(models.CustomerDemand).options(joinedload(models.CustomerDemand.customer)) \
            .where(_active(models.CustomerDemand)) \
            .order_by(models.CustomerDemand.created_at.desc())
        if customer_id:
            q = q.where(models.CustomerDemand.customer_id == customer_id)
        if keyword:
            p = f"%{keyword}%"
            q = q.where(or_(models.CustomerDemand.name.ilike(p),
                            models.CustomerDemand.product_name.ilike(p)))
        demands = db.scalars(q.limit(max(1, min(limit, 100)))).all()
        items = []
        for d in demands:
            items.append({
                "id": d.id, "code": d.code, "name": d.name,
                "customer_id": d.customer_id,
                "customer_name": d.customer.name if d.customer else None,
                "product_name": d.product_name, "product_category": d.product_category,
                "expected_delivery_date": _serialize(d.expected_delivery_date),
                "notes": d.notes, "created_at": _serialize(d.created_at),
            })
        return {"total": len(items), "items": items}
    finally:
        db.close()


# ── 工具 5：查模板列表 ──────────────────────────────────────────────────


@mcp.tool()
def search_templates(keyword: str | None = None, customer_id: str | None = None, status: str | None = None, limit: int = 20) -> dict:
    """查样品模板列表，可按关键词（模板名称/编号/产品名）、客户、供应状态（UNSUPPLIED/SUPPLIED）过滤。"""
    db = _db()
    try:
        q = select(models.SampleTemplate).options(joinedload(models.SampleTemplate.customer)) \
            .where(_active(models.SampleTemplate)) \
            .order_by(models.SampleTemplate.created_at.desc())
        if keyword:
            p = f"%{keyword}%"
            q = q.where(or_(models.SampleTemplate.name.ilike(p),
                            models.SampleTemplate.code.ilike(p),
                            models.SampleTemplate.product_name.ilike(p)))
        if customer_id:
            q = q.where(models.SampleTemplate.customer_id == customer_id)
        if status:
            q = q.where(models.SampleTemplate.status == status)
        templates = db.scalars(q.limit(max(1, min(limit, 100)))).all()
        items = []
        for t in templates:
            items.append({
                "id": t.id, "code": t.code, "name": t.name,
                "customer_id": t.customer_id,
                "customer_name": t.customer.name if t.customer else None,
                "product_name": t.product_name, "product_category": t.product_category,
                "processing_method": t.processing_method,
                "unit_price": _serialize(t.unit_price), "pricing_unit": t.pricing_unit,
                "status": t.status, "status_label": TEMPLATE_STATUS_LABELS.get(t.status, t.status),
                "created_at": _serialize(t.created_at),
            })
        return {"total": len(items), "items": items}
    finally:
        db.close()


# ── 工具 6：查模板详情 ──────────────────────────────────────────────────


@mcp.tool()
def get_template_detail(template_id: str | None = None, template_code: str | None = None, template_name: str | None = None) -> dict:
    """查单个模板详情，含完整产品规格（基础信息 + 规格 + 价格）。template_id/template_code/template_name 三选一。"""
    if not template_id and not template_code and not template_name:
        return {"error": "请提供 template_id、template_code 或 template_name 之一"}
    db = _db()
    try:
        q = select(models.SampleTemplate).where(_active(models.SampleTemplate))
        if template_id:
            q = q.where(models.SampleTemplate.id == template_id)
        elif template_code:
            q = q.where(models.SampleTemplate.code == template_code)
        else:
            q = q.where(models.SampleTemplate.name == template_name)
        t = db.scalar(q)
        if not t:
            return {"error": "模板不存在"}
        fields = {f: _serialize(getattr(t, f)) for f in PRODUCT_FIELD_NAMES}
        return {
            "id": t.id, "code": t.code, "name": t.name,
            "customer_id": t.customer_id, "customer_name": t.customer.name if t.customer else None,
            "status": t.status, "status_label": TEMPLATE_STATUS_LABELS.get(t.status, t.status),
            "source_demand_id": t.source_demand_id,
            "notes": t.notes, "created_at": _serialize(t.created_at),
            **fields,
        }
    finally:
        db.close()


# ── 工具 7：查供应商列表 ────────────────────────────────────────────────


@mcp.tool()
def search_suppliers(keyword: str | None = None, status: str | None = None, limit: int = 20) -> dict:
    """查供应商列表，可按关键词（名称/编号/联系人/电话）或状态过滤。"""
    db = _db()
    try:
        q = select(models.Supplier).where(_active(models.Supplier)) \
            .order_by(models.Supplier.created_at.desc())
        if keyword:
            p = f"%{keyword}%"
            q = q.where(or_(models.Supplier.name.ilike(p), models.Supplier.code.ilike(p),
                            models.Supplier.contact_name.ilike(p), models.Supplier.phone.ilike(p)))
        if status:
            q = q.where(models.Supplier.status == status)
        suppliers = db.scalars(q.limit(max(1, min(limit, 100)))).all()
        items = [{
            "id": s.id, "code": s.code, "name": s.name,
            "contact_name": s.contact_name, "phone": s.phone,
            "address": s.address, "status": s.status, "notes": s.notes,
            "created_at": _serialize(s.created_at),
        } for s in suppliers]
        return {"total": len(items), "items": items}
    finally:
        db.close()


# ── 工具 8：查订单列表 ──────────────────────────────────────────────────


@mcp.tool()
def search_orders(type: str | None = None, customer: str | None = None, status: str | None = None,
                  keyword: str | None = None, date_from: str | None = None, date_to: str | None = None,
                  limit: int = 20) -> dict:
    """查订单列表（样品 + 正式）。type 为 sample/formal，不传则都查；customer 为客户名称或编号；status 为流程状态（含 SUSPENDED）；date_from/date_to 为交付日期（YYYY-MM-DD）。"""
    db = _db()
    try:
        customer_id = None
        if customer:
            c = db.scalar(select(models.Customer).where(
                or_(models.Customer.name == customer, models.Customer.code == customer),
                _active(models.Customer)))
            customer_id = c.id if c else None

        def _parse(d: str | None):
            return date.fromisoformat(d) if d else None

        results: list[dict] = []
        order_types = ["sample", "formal"] if not type else ([type] if type in ("sample", "formal") else [])
        for t in order_types:
            model = models.SampleOrder if t == "sample" else models.FormalOrder
            item_model = models.SampleOrderItem if t == "sample" else models.FormalOrderItem
            q = select(model).options(joinedload(model.customer)).where(_active(model))
            if keyword:
                p = f"%{keyword}%"
                q = q.where(or_(model.name.ilike(p), model.code.ilike(p),
                                model.items.any(item_model.product_name.ilike(p))))
            if status == "SUSPENDED":
                q = q.where(model.is_suspended.is_(True))
            elif status:
                q = q.where(model.workflow_status == status, model.is_suspended.is_(False))
            if customer_id:
                q = q.where(model.customer_id == customer_id)
            if date_from:
                q = q.where(model.delivery_date >= _parse(date_from))
            if date_to:
                q = q.where(model.delivery_date <= _parse(date_to))
            q = q.order_by(model.created_at.desc())
            for o in db.scalars(q).all():
                results.append(_order_summary(o, t))

        results.sort(key=lambda x: x["created_at"] or "", reverse=True)
        total = len(results)
        return {"total": total, "items": results[:max(1, min(limit, 100))]}
    finally:
        db.close()


# ── 工具 9：查订单详情 ──────────────────────────────────────────────────


@mcp.tool()
def get_order_detail(order_code: str | None = None, order_name: str | None = None) -> dict:
    """查单个订单详情，含产品明细、流程进度、中止原因、结账金额。order_code/order_name 二选一。"""
    if not order_code and not order_name:
        return {"error": "请提供 order_code 或 order_name"}
    db = _db()
    try:
        order = _find_order(db, order_code, order_name)
        if not order:
            return {"error": "订单不存在"}
        data = order_to_dict(order)
        data = _clean(data)
        data["type"] = "sample" if isinstance(order, models.SampleOrder) else "formal"
        data["workflow_status_label"] = (
            WORKFLOW_LABELS.get(order.workflow_status, order.workflow_status)
            if order.workflow_status else None)
        return data
    finally:
        db.close()


# ── 工具 10：查订单操作轨迹 ─────────────────────────────────────────────


@mcp.tool()
def get_order_logs(order_code: str | None = None, order_name: str | None = None) -> list:
    """查某个订单从创建到现在的操作轨迹（创建、提交、推进、中止、恢复等）。order_code/order_name 二选一。"""
    if not order_code and not order_name:
        return [{"error": "请提供 order_code 或 order_name"}]
    db = _db()
    try:
        order = _find_order(db, order_code, order_name)
        if not order:
            return [{"error": "订单不存在"}]
        logs = db.scalars(select(models.OperationLog)
                          .where(models.OperationLog.entity_type == "order",
                                 models.OperationLog.entity_id == order.id)
                          .order_by(models.OperationLog.created_at.desc())).all()
        return [_log_item(log) for log in logs]
    finally:
        db.close()


# ── 工具 11：查任意记录的操作日志 ───────────────────────────────────────


@mcp.tool()
def get_entity_logs(entity_type: str, entity_id: str) -> list:
    """查任意记录的操作日志。entity_type 为 customer/demand/template/supplier/order；entity_id 为记录 ID。"""
    db = _db()
    try:
        logs = db.scalars(select(models.OperationLog)
                          .where(models.OperationLog.entity_type == entity_type,
                                 models.OperationLog.entity_id == entity_id)
                          .order_by(models.OperationLog.created_at.desc())).all()
        return [_log_item(log) for log in logs]
    finally:
        db.close()


# ── 写工具 1：创建客户 ──────────────────────────────────────────────────


@mcp.tool()
def create_customer(
    write_context: McpWriteContext,
    customer_name: str,
    company_name: str | None = None,
    contact_name: str | None = None,
    phone: str | None = None,
    wechat: str | None = None,
    address: str | None = None,
    industry: str | None = None,
    category: str | None = None,
    status: str | None = None,
    source: str | None = None,
    remark: str | None = None,
) -> dict:
    """创建新客户。写入前建议先用 search_customers 查重，避免重复创建。source 为客户来源（如 企微/会议）。"""
    _require_write()
    payload = {
        "customer_name": customer_name,
        "company_name": company_name,
        "contact_name": contact_name,
        "phone": phone,
        "wechat": wechat,
        "address": address,
        "industry": industry,
        "category": category,
        "status": status,
        "source": source,
        "remark": remark,
    }

    def action(db: Session, approval: VerifiedApproval) -> dict[str, Any]:
        customer = create_customer_service(
            db, approval.operator_name, name=customer_name,
            company_name=company_name, contact_name=contact_name, phone=phone,
            wechat=wechat, address=address, industry=industry, category=category,
            status=status, source=source, notes=remark,
        )
        return {"customer_id": customer.id, "code": customer.code, "name": customer.name}

    return execute_write(
        "create_customer", write_context, payload, action, target_prefix="customer:"
    )


# ── 写工具 2：更新客户 ──────────────────────────────────────────────────


@mcp.tool()
def update_customer(
    write_context: McpWriteContext,
    customer_id: str,
    customer_name: str | None = None,
    company_name: str | None = None,
    contact_name: str | None = None,
    phone: str | None = None,
    wechat: str | None = None,
    address: str | None = None,
    industry: str | None = None,
    category: str | None = None,
    status: str | None = None,
    source: str | None = None,
    remark: str | None = None,
) -> dict:
    """更新现有客户信息，仅更新传入的非空字段，不会重新创建客户。"""
    _require_write()
    payload = {
        "customer_id": customer_id,
        "customer_name": customer_name,
        "company_name": company_name,
        "contact_name": contact_name,
        "phone": phone,
        "wechat": wechat,
        "address": address,
        "industry": industry,
        "category": category,
        "status": status,
        "source": source,
        "remark": remark,
    }

    def action(db: Session, approval: VerifiedApproval) -> dict[str, Any]:
        customer = update_customer_service(
            db, customer_id, approval.operator_name,
            name=customer_name, company_name=company_name, contact_name=contact_name,
            phone=phone, wechat=wechat, address=address, industry=industry,
            category=category, status=status, source=source, notes=remark,
        )
        return {"customer_id": customer.id, "code": customer.code, "name": customer.name}

    return execute_write(
        "update_customer",
        write_context,
        payload,
        action,
        expected_target=f"customer:{customer_id}",
    )


# ── 写工具 3：创建订单草稿 ──────────────────────────────────────────────


@mcp.tool()
def create_order_draft(
    write_context: McpWriteContext,
    order_type: str,
    name: str,
    customer_id: str | None = None,
    delivery_date: str | None = None,
    delivery_address: str | None = None,
    settlement_period: str | None = None,
    settlement_method: str | None = None,
    notes: str | None = None,
    items: list[dict] | None = None,
) -> dict:
    """创建订单草稿（未提交）。order_type 为 sample/formal。items 每项支持 sku/product_name/规格/数量/单价等字段（如 cut_length、quantity_per_unit、unit_price）。"""
    _require_write()
    order_type = _strict_order_type(order_type)
    payload = {
        "order_type": order_type,
        "name": name,
        "customer_id": customer_id,
        "delivery_date": delivery_date,
        "delivery_address": delivery_address,
        "settlement_period": settlement_period,
        "settlement_method": settlement_method,
        "notes": notes,
        "items": items or [],
    }

    def action(db: Session, approval: VerifiedApproval) -> dict[str, Any]:
        order = create_order_draft_service(db, order_type, approval.operator_name, {
            "name": name, "customer_id": customer_id, "delivery_date": delivery_date,
            "delivery_address": delivery_address, "settlement_period": settlement_period,
            "settlement_method": settlement_method, "notes": notes, "items": items or [],
        })
        return {
            "order_id": order.id,
            "order_no": order.code,
            "type": order_type,
            "status": "draft",
            "version": order.version,
        }

    return execute_write(
        "create_order_draft",
        write_context,
        payload,
        action,
        target_prefix=f"{order_type.strip().lower()}:",
    )


# ── 写工具 4：更新订单草稿 ──────────────────────────────────────────────


@mcp.tool()
def update_order_draft(
    write_context: McpWriteContext,
    order_type: str,
    order_id: str,
    name: str | None = None,
    customer_id: str | None = None,
    delivery_date: str | None = None,
    delivery_address: str | None = None,
    settlement_period: str | None = None,
    settlement_method: str | None = None,
    notes: str | None = None,
    items: list[dict] | None = None,
) -> dict:
    """继续补充/修改订单草稿（已提交订单不可改）。仅更新传入的非空字段。"""
    _require_write()
    order_type = _strict_order_type(order_type)
    payload = {
        "order_type": order_type,
        "order_id": order_id,
        "name": name,
        "customer_id": customer_id,
        "delivery_date": delivery_date,
        "delivery_address": delivery_address,
        "settlement_period": settlement_period,
        "settlement_method": settlement_method,
        "notes": notes,
        "items": items,
    }

    def action(db: Session, approval: VerifiedApproval) -> dict[str, Any]:
        order = update_order_draft_service(
            db, order_type, order_id, approval.operator_name, {
            "name": name, "customer_id": customer_id, "delivery_date": delivery_date,
            "delivery_address": delivery_address, "settlement_period": settlement_period,
            "settlement_method": settlement_method, "notes": notes, "items": items,
        }, expected_version=approval.target_version or 0)
        return {
            "order_id": order.id,
            "order_no": order.code,
            "type": order_type,
            "status": "draft",
            "version": order.version,
        }

    return execute_write(
        "update_order_draft",
        write_context,
        payload,
        action,
        expected_target=f"{order_type.strip().lower()}:{order_id}",
    )


# ── 写工具 5：确认订单 ──────────────────────────────────────────────────


@mcp.tool()
def confirm_order(write_context: McpWriteContext, order_type: str, order_id: str) -> dict:
    """将订单草稿正式确认（提交）。幂等：已提交直接返回当前状态。注意：本工具只执行确认动作，不判断是否该确认。"""
    _require_write()
    order_type = _strict_order_type(order_type)
    payload = {"order_type": order_type, "order_id": order_id}

    def action(db: Session, approval: VerifiedApproval) -> dict[str, Any]:
        order = submit_order_service(
            db,
            order_type,
            order_id,
            approval.operator_name,
            approval.target_version or 0,
        )
        return {"order_id": order.id, "order_no": order.code,
                "type": order_type, "status": order.workflow_status,
                "is_submitted": True, "version": order.version}

    return execute_write(
        "confirm_order",
        write_context,
        payload,
        action,
        expected_target=f"{order_type.strip().lower()}:{order_id}",
    )


# ── 写工具 6：创建样品需求 ──────────────────────────────────────────────


@mcp.tool()
def create_sample_request(
    write_context: McpWriteContext,
    customer_id: str | None = None,
    sample_name: str | None = None,
    product_name: str | None = None,
    sku: str | None = None,
    quantity_per_unit: float | None = None,
    quantity_unit: str | None = None,
    unit_count: int | None = None,
    specification: str | None = None,
    requested_date: str | None = None,
    expected_delivery_date: str | None = None,
    testing_date: str | None = None,
    requirements: str | None = None,
    remark: str | None = None,
) -> dict:
    """创建样品/打样记录（落到样品订单草稿）。规格/测试/反馈等后续可用 update_sample 补充。"""
    _require_write()
    payload = {
        "customer_id": customer_id,
        "sample_name": sample_name,
        "product_name": product_name,
        "sku": sku,
        "quantity_per_unit": quantity_per_unit,
        "quantity_unit": quantity_unit,
        "unit_count": unit_count,
        "specification": specification,
        "requested_date": requested_date,
        "expected_delivery_date": expected_delivery_date,
        "testing_date": testing_date,
        "requirements": requirements,
        "remark": remark,
    }

    def action(db: Session, approval: VerifiedApproval) -> dict[str, Any]:
        note_parts = []
        if testing_date:
            note_parts.append(f"测试日期:{testing_date}")
        if requirements:
            note_parts.append(f"要求:{requirements}")
        if remark:
            note_parts.append(remark)
        order = create_order_draft_service(db, "sample", approval.operator_name, {
            "name": sample_name or product_name or "样品需求",
            "customer_id": customer_id,
            "delivery_date": expected_delivery_date or requested_date,
            "notes": "\n".join(note_parts) or None,
            "items": [{
                "product_name": product_name, "sku": sku,
                "quantity_per_unit": quantity_per_unit, "quantity_unit": quantity_unit,
                "unit_count": unit_count, "notes": specification,
            }] if (product_name or sku or quantity_per_unit is not None) else [],
        })
        return {
            "sample_id": order.id,
            "sample_no": order.code,
            "status": "draft",
            "version": order.version,
        }

    return execute_write(
        "create_sample_request", write_context, payload, action, target_prefix="sample:"
    )


# ── 写工具 7：更新样品 ──────────────────────────────────────────────────


@mcp.tool()
def update_sample(
    write_context: McpWriteContext,
    sample_id: str,
    status: str | None = None,
    final_specification: str | None = None,
    test_result: str | None = None,
    customer_feedback: str | None = None,
    remark: str | None = None,
) -> dict:
    """更新样品状态或信息。status 为流程状态（SAMPLE_COMMUNICATION/FACTORY_COMMUNICATION/SAMPLE_PRODUCING/SAMPLE_COMPLETED/SAMPLE_DELIVERY/PRODUCT_CONFIRMED）。测试结果/反馈写入备注。"""
    _require_write()
    payload = {
        "sample_id": sample_id,
        "status": status,
        "final_specification": final_specification,
        "test_result": test_result,
        "customer_feedback": customer_feedback,
        "remark": remark,
    }

    def action(db: Session, approval: VerifiedApproval) -> dict[str, Any]:
        sample = _get_sample(db, sample_id)
        if not sample:
            raise HTTPException(422, "ENTITY_REFERENCE_INVALID: 样品不存在或已删除")
        if status:
            update_business_status_service(
                db, "sample", sample_id, status, approval.operator_name, remark=remark
            )
        note_parts = []
        if final_specification:
            note_parts.append(f"最终规格:{final_specification}")
        if test_result:
            note_parts.append(f"测试结果:{test_result}")
        if customer_feedback:
            note_parts.append(f"客户反馈:{customer_feedback}")
        if note_parts:
            append_business_note_service(db, "sample", sample_id, "\n".join(note_parts),
                                         approval.operator_name, source="sample_update")
        db.flush()
        db.refresh(sample)
        return {"sample_id": sample.id, "sample_no": sample.code,
                "status": sample.workflow_status or "draft"}

    return execute_write(
        "update_sample",
        write_context,
        payload,
        action,
        expected_target=f"sample:{sample_id}",
    )


# ── 写工具 8：更新业务状态 ──────────────────────────────────────────────


@mcp.tool()
def update_business_status(
    write_context: McpWriteContext,
    entity_type: str,
    entity_id: str,
    status: str,
    remark: str | None = None,
) -> dict:
    """更新业务所处阶段。entity_type: sample/formal（订单流程状态）/customer/demand（业务状态）。"""
    _require_write()
    payload = {
        "entity_type": entity_type,
        "entity_id": entity_id,
        "status": status,
        "remark": remark,
    }

    def action(db: Session, approval: VerifiedApproval) -> dict[str, Any]:
        obj = update_business_status_service(
            db, entity_type, entity_id, status, approval.operator_name, remark
        )
        current = getattr(obj, "status", None) or getattr(obj, "workflow_status", None)
        return {"entity_type": entity_type, "entity_id": entity_id, "status": current}

    return execute_write(
        "update_business_status",
        write_context,
        payload,
        action,
        expected_target=f"{_canonical_business_entity_type(entity_type)}:{entity_id}",
    )


# ── 写工具 9：商务条件 ──────────────────────────────────────────────────


@mcp.tool()
def update_commercial_terms(
    write_context: McpWriteContext,
    customer_id: str | None = None,
    order_type: str | None = None,
    order_id: str | None = None,
    payment_terms: str | None = None,
    reconciliation_date: str | None = None,
    payment_date: str | None = None,
    credit_days: str | None = None,
    invoice_requirement: str | None = None,
    moq: str | None = None,
    quoted_price: str | None = None,
    target_price: str | None = None,
    remark: str | None = None,
) -> dict:
    """写入/更新商务条件（账期/对账日/付款日/信用天数/开票要求/MOQ/报价/目标价）。customer_id 或 order_id 至少一个。"""
    _require_write()
    if order_id:
        order_type = _strict_order_type(order_type)
    payload = {
        "customer_id": customer_id,
        "order_type": order_type,
        "order_id": order_id,
        "payment_terms": payment_terms,
        "reconciliation_date": reconciliation_date,
        "payment_date": payment_date,
        "credit_days": credit_days,
        "invoice_requirement": invoice_requirement,
        "moq": moq,
        "quoted_price": quoted_price,
        "target_price": target_price,
        "remark": remark,
    }

    def action(db: Session, approval: VerifiedApproval) -> dict[str, Any]:
        term = update_commercial_terms_service(
            db, approval.operator_name,
            customer_id=customer_id, order_type=order_type, order_id=order_id,
            payment_terms=payment_terms, reconciliation_date=reconciliation_date,
            payment_date=payment_date, credit_days=credit_days,
            invoice_requirement=invoice_requirement, moq=moq, quoted_price=quoted_price,
            target_price=target_price, remark=remark,
        )
        return {"term_id": term.id, "customer_id": term.customer_id, "order_id": term.order_id}

    expected_target = (
        f"{(order_type or '').strip().lower()}:{order_id}"
        if order_id
        else f"customer:{customer_id}"
    )
    return execute_write(
        "update_commercial_terms",
        write_context,
        payload,
        action,
        expected_target=expected_target,
    )


# ── 写工具 10：追加备注 ─────────────────────────────────────────────────


@mcp.tool()
def append_business_note(
    write_context: McpWriteContext,
    entity_type: str,
    entity_id: str,
    content: str,
    source: str | None = None,
    occurred_at: str | None = None,
) -> dict:
    """给业务对象追加一条沟通备注。entity_type: customer/demand/sample/formal。保留原始业务上下文。"""
    _require_write()
    payload = {
        "entity_type": entity_type,
        "entity_id": entity_id,
        "content": content,
        "source": source,
        "occurred_at": occurred_at,
    }

    def action(db: Session, approval: VerifiedApproval) -> dict[str, Any]:
        note = append_business_note_service(db, entity_type, entity_id, content,
                                            approval.operator_name, source, occurred_at)
        return {"note_id": note.id, "entity_type": note.entity_type,
                "entity_id": note.entity_id, "created_at": _serialize(note.created_at)}

    return execute_write(
        "append_business_note",
        write_context,
        payload,
        action,
        expected_target=f"{_canonical_business_entity_type(entity_type)}:{entity_id}",
    )


# ── 写工具 11：建立业务关联 ─────────────────────────────────────────────


@mcp.tool()
def link_business_entities(
    write_context: McpWriteContext,
    source_type: str,
    source_id: str,
    target_type: str,
    target_id: str,
    relation_type: str,
) -> dict:
    """建立业务对象关联。当前支持 source_type=sample、target_type=formal、relation_type=converted_to（样品订单→正式订单）。客户↔需求↔模板↔订单关系已由系统外键天然维护，无需单独调用。"""
    _require_write()
    payload = {
        "source_type": source_type,
        "source_id": source_id,
        "target_type": target_type,
        "target_id": target_id,
        "relation_type": relation_type,
    }

    def action(db: Session, approval: VerifiedApproval) -> dict[str, Any]:
        target = link_business_entities_service(
            db,
            source_type,
            source_id,
            target_type,
            target_id,
            relation_type,
            approval.operator_name,
        )
        return {
            "linked": True,
            "source_type": _canonical_business_entity_type(source_type),
            "source_id": source_id,
            "target_type": _canonical_business_entity_type(target_type),
            "target_id": target_id,
            "relation_type": relation_type,
            "version": target.version,
        }

    return execute_write(
        "link_business_entities",
        write_context,
        payload,
        action,
        expected_target=f"{_canonical_business_entity_type(target_type)}:{target_id}",
    )


# ── 写请求对账 ────────────────────────────────────────────────────────


@mcp.tool()
def get_mcp_write_request(
    request_id: str | None = None,
    external_entity_type: str | None = None,
    external_entity_id: str | None = None,
) -> dict:
    """按 Zimu request_id 回读写请求的身份、幂等状态与首次结果。"""
    _require_write()
    return get_write_request(request_id, external_entity_type, external_entity_id)


if __name__ == "__main__":
    settings.require_role("mcp")
    mcp.run(transport="streamable-http")
