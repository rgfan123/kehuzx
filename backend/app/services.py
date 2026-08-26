import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import HTTPException
from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app import models
from app.enums import FORMAL_FLOW, SAMPLE_FLOW

# ── Business Code ─────────────────────────────────────────────────────

def business_code(prefix: str, db: Session | None = None) -> str:
    """Generate business code like KH-260820-001."""
    today = datetime.utcnow().strftime("%y%m%d")
    date_part = f"{prefix}-{today}"

    max_seq = 0
    if db is not None:
        # Check committed records in database
        all_models = [
            models.Customer, models.CustomerDemand, models.SampleTemplate,
            models.Supplier, models.SampleOrder, models.FormalOrder,
        ]
        for model in all_models:
            codes = db.scalars(
                select(model.code).where(model.code.like(f"{date_part}-%"))
            ).all()
            for code in codes:
                try:
                    seq = int(code.split("-")[-1])
                    max_seq = max(max_seq, seq)
                except (ValueError, IndexError):
                    pass

        # Also check pending (uncommitted) objects in the current session
        for obj in db.new:
            if hasattr(obj, "code") and isinstance(getattr(obj, "code", None), str):
                code = obj.code
                if code.startswith(f"{date_part}-"):
                    try:
                        seq = int(code.split("-")[-1])
                        max_seq = max(max_seq, seq)
                    except (ValueError, IndexError):
                        pass

    seq = max_seq + 1
    return f"{date_part}-{seq:03d}"


# ── Page Query ────────────────────────────────────────────────────────

def page_query(db: Session, query: Select, page: int, page_size: int):
    page = max(page, 1)
    page_size = min(max(page_size, 1), 100)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    items = db.scalars(query.offset((page - 1) * page_size).limit(page_size)).all()
    return items, page, page_size, total


# ── Product Fields ────────────────────────────────────────────────────

PRODUCT_FIELD_NAMES = [
    "product_name", "raw_material_part", "product_category", "meat_grade", "variety",
    "goods_status", "manufacturer", "import_domestic", "origin", "execution_standard",
    "processing_method", "product_form", "fat_lean_ratio", "cut_length", "length_unit",
    "cut_width", "width_unit", "cut_thickness", "thickness_unit", "trimming_grade",
    "processing_details", "packaging_plan", "unit_price", "price_currency", "pricing_unit",
    "tax_included", "tax_rate", "delivery_fee",
]


def apply_product_fields(target: Any, source: Any) -> None:
    for field in PRODUCT_FIELD_NAMES:
        setattr(target, field, getattr(source, field, None))


# ── Logging Helpers ───────────────────────────────────────────────────

def _serialize_value(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, (int, float, bool, str)):
        return v
    return str(v)


def compute_changes(old_dict: dict, new_dict: dict, skip_keys: set[str] | None = None) -> dict | None:
    skip = skip_keys or set()
    skip.update({"id", "created_at", "updated_at", "deleted_at", "password_hash"})
    changes = {}
    all_keys = set(old_dict.keys()) | set(new_dict.keys())
    for key in all_keys:
        if key in skip:
            continue
        old_val = _serialize_value(old_dict.get(key))
        new_val = _serialize_value(new_dict.get(key))
        if old_val != new_val and new_val is not None:
            changes[key] = {"old": old_val, "new": new_val}
    if not changes:
        return None
    return {"changes": changes}


def save_log(
    db: Session,
    entity_type: str,
    entity_id: str,
    entity_name: str | None,
    action: str,
    operator: str,
    record_code: str | None = None,
    old_data: dict | None = None,
    new_data: dict | None = None,
) -> None:
    change_detail = None
    if old_data is not None or new_data is not None:
        change_detail = json.dumps(
            {"before": old_data or {}, "after": new_data or {}},
            ensure_ascii=False, default=str,
        )
    log = models.OperationLog(
        entity_type=entity_type,
        entity_id=entity_id,
        entity_name=entity_name,
        record_code=record_code,
        action=action,
        operator=operator,
        change_detail=change_detail,
    )
    db.add(log)


def model_to_dict(obj: Any, fields: list[str] | None = None) -> dict:
    if fields:
        return {f: getattr(obj, f, None) for f in fields}
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


# ── Order Item ────────────────────────────────────────────────────────

def copy_item_from_payload(
    item: models.SampleOrderItem | models.FormalOrderItem,
    payload: Any,
    template: models.SampleTemplate | None = None,
) -> None:
    apply_product_fields(item, payload)
    item.source_template_id = None
    if isinstance(item, models.FormalOrderItem):
        item.source_sample_order_id = None
    item.source_template_code = template.code if template else None
    item.source_template_name = template.name if template else getattr(payload, "source_template_name", None)
    item.supplier_id = payload.supplier_id
    item.quantity_per_unit = payload.quantity_per_unit
    item.quantity_unit = payload.quantity_unit
    item.unit_count = payload.unit_count
    if payload.total_quantity is not None:
        item.total_quantity = payload.total_quantity
    elif payload.quantity_per_unit is not None and payload.unit_count is not None:
        item.total_quantity = payload.quantity_per_unit * payload.unit_count
    else:
        item.total_quantity = None
    item.notes = payload.notes


def validate_submit(order: Any) -> None:
    if not order.customer_id:
        raise HTTPException(status_code=422, detail="提交订单前必须选择所属客户")
    if not order.items:
        raise HTTPException(status_code=422, detail="订单至少需要一条产品明细")
    if not order.delivery_date:
        raise HTTPException(status_code=422, detail="提交订单前必须填写交付时间")
    for item in order.items:
        if not item.product_name:
            raise HTTPException(status_code=422, detail="每条产品明细必须填写产品名")
        if item.quantity_per_unit is None or item.unit_count is None:
            raise HTTPException(status_code=422, detail="每条产品明细必须填写有效数量")


# ── Workflow ──────────────────────────────────────────────────────────

def require_order_type(order_type: str) -> str:
    normalized = (order_type or "").strip().lower()
    if normalized not in {"sample", "formal"}:
        raise HTTPException(422, "ORDER_TYPE_INVALID: order_type 必须是 sample 或 formal")
    return normalized


def require_customer_reference(db: Session, customer_id: str | None) -> None:
    if customer_id is None:
        return
    if not customer_id.strip():
        raise HTTPException(
            422,
            "ENTITY_REFERENCE_INVALID: Customer 必填且不能为空",
        )
    exists = db.scalar(select(models.Customer.id).where(
        models.Customer.id == customer_id,
        models.Customer.deleted_at.is_(None),
    ))
    if exists is None:
        raise HTTPException(
            422,
            "ENTITY_REFERENCE_INVALID: Customer 不存在或已删除",
        )


def require_business_entity(db: Session, entity_type: str, entity_id: str) -> Any:
    normalized = (entity_type or "").strip().lower()
    model_by_type = {
        "customer": models.Customer,
        "demand": models.CustomerDemand,
        "sample": models.SampleOrder,
        "formal": models.FormalOrder,
    }
    model = model_by_type.get(normalized)
    if model is None:
        raise HTTPException(422, "ENTITY_TYPE_INVALID: 不支持的业务实体类型")
    entity = db.scalar(select(model).where(
        model.id == entity_id,
        model.deleted_at.is_(None),
    ))
    if entity is None:
        raise HTTPException(422, "ENTITY_REFERENCE_INVALID: 业务实体不存在或已删除")
    return entity


def workflow_config(order_type: str):
    return SAMPLE_FLOW if require_order_type(order_type) == "sample" else FORMAL_FLOW


def advance_order(db: Session, order: Any, order_type: str, operator: str = "系统", notes: str | None = None) -> Any:
    if not order.is_submitted:
        raise HTTPException(status_code=409, detail="草稿订单不能推进流程，请先提交")
    if order.is_suspended:
        raise HTTPException(status_code=409, detail="已中止订单不能推进流程")
    flow = workflow_config(order_type)
    try:
        index = flow.index(order.workflow_status)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="订单流程状态无效") from exc
    if index >= len(flow) - 1:
        raise HTTPException(status_code=409, detail="订单已处于最终流程状态")
    old_status = order.workflow_status
    order.workflow_status = flow[index + 1].value
    order.version += 1
    db.add(models.OrderWorkflowLog(
        order_type=order_type, order_id=order.id, action="ADVANCE",
        from_status=old_status, to_status=order.workflow_status, operator=operator,
        notes=notes,
    ))
    new_data = {"workflow_status": order.workflow_status}
    if notes:
        new_data["notes"] = notes
    save_log(db, "order", order.id, order.name, "advance", operator,
             order.code, {"workflow_status": old_status}, new_data)
    return order


def suspend_order(db: Session, order: Any, order_type: str, reason: str, operator: str = "系统") -> Any:
    if not order.is_submitted:
        raise HTTPException(status_code=409, detail="草稿订单不能中止")
    if order.is_suspended:
        raise HTTPException(status_code=409, detail="订单已处于中止状态")
    order.is_suspended = True
    order.suspended_reason = reason
    order.suspended_at = datetime.utcnow()
    order.status_before_suspension = order.workflow_status
    order.version += 1
    db.add(models.OrderWorkflowLog(
        order_type=order_type, order_id=order.id, action="SUSPEND",
        from_status=order.workflow_status, to_status=order.workflow_status,
        operator=operator, notes=reason,
    ))
    save_log(db, "order", order.id, order.name, "suspend", operator,
             order.code, None, {"suspended_reason": reason, "workflow_status": order.workflow_status})
    return order


def resume_order(db: Session, order: Any, order_type: str, operator: str = "系统") -> Any:
    if not order.is_suspended:
        raise HTTPException(status_code=409, detail="订单当前未中止")
    status_before = order.status_before_suspension
    order.is_suspended = False
    order.suspended_reason = None
    order.suspended_at = None
    order.workflow_status = status_before
    order.status_before_suspension = None
    order.version += 1
    db.add(models.OrderWorkflowLog(
        order_type=order_type, order_id=order.id, action="RESUME",
        from_status=status_before, to_status=status_before, operator=operator,
    ))
    save_log(db, "order", order.id, order.name, "resume", operator, order.code)
    return order


def rollback_order(db: Session, order: Any, order_type: str, target_status: str, operator: str = "系统", notes: str | None = None) -> Any:
    """打回：把已中止订单回退到指定流程阶段（不晚于中止前状态）。"""
    if not order.is_suspended:
        raise HTTPException(status_code=409, detail="订单当前未中止，不能打回")
    flow = workflow_config(order_type)
    if target_status not in flow:
        raise HTTPException(status_code=409, detail="无效的目标流程状态")
    before = order.status_before_suspension
    before_index = flow.index(before) if before in flow else -1
    target_index = flow.index(target_status)
    if before_index >= 0 and target_index > before_index:
        raise HTTPException(status_code=409, detail="打回目标不能晚于中止前的流程状态")
    old_status = order.workflow_status
    order.workflow_status = target_status
    order.is_suspended = False
    order.suspended_reason = None
    order.suspended_at = None
    order.status_before_suspension = None
    order.version += 1
    db.add(models.OrderWorkflowLog(
        order_type=order_type, order_id=order.id, action="ROLLBACK",
        from_status=old_status, to_status=target_status, operator=operator,
        notes=notes,
    ))
    new_data = {"workflow_status": target_status, "is_suspended": False}
    if notes:
        new_data["notes"] = notes
    save_log(db, "order", order.id, order.name, "rollback", operator, order.code,
             {"workflow_status": old_status, "is_suspended": True}, new_data)
    return order


def load_template(db: Session, template_id: str | None, customer_id: str | None = None):
    if not template_id:
        return None
    template = db.scalar(select(models.SampleTemplate).where(
        models.SampleTemplate.id == template_id, models.SampleTemplate.deleted_at.is_(None)
    ))
    if not template:
        raise HTTPException(status_code=404, detail="来源样品模板不存在")
    if customer_id and template.customer_id != customer_id:
        raise HTTPException(status_code=400, detail="只能导入当前订单所属客户的样品模板")
    return template


def make_order_item(db: Session, payload: Any, item_type: str, customer_id: str | None = None):
    template = load_template(db, payload.source_template_id, customer_id)
    if template:
        merged = payload.model_copy()
        for field in type(payload).model_fields:
            if field in {"source_template_id", "source_template_name", "supplier_id",
                         "quantity_per_unit", "quantity_unit", "unit_count",
                         "total_quantity", "notes"}:
                continue
            if getattr(merged, field, None) is None:
                setattr(merged, field, getattr(template, field, None))
        payload = merged
    item = models.SampleOrderItem() if item_type == "sample" else models.FormalOrderItem()
    copy_item_from_payload(item, payload, template)
    return item


def update_order_from_payload(db: Session, order: Any, payload: Any, order_type: str) -> Any:
    for field in [
        "name", "customer_id", "delivery_date", "delivery_address", "delivery_lead_time",
        "delivery_cycle", "settlement_period", "settlement_method", "settlement_amount", "notes",
    ]:
        setattr(order, field, getattr(payload, field))
    if payload.items is not None:
        order.items.clear()
        order.items.extend(make_order_item(db, item, order_type, payload.customer_id) for item in payload.items)
    return order


def order_to_dict(order: Any) -> dict[str, Any]:
    customer_name = order.customer.name if order.customer else None
    items = []
    for item in order.items:
        product_fields = {
            field: getattr(item, field) for field in PRODUCT_FIELD_NAMES
        }
        items.append({
            "id": item.id,
            "product_name": item.product_name,
            "source_template_id": item.source_template_id,
            "source_template_code": item.source_template_code,
            "source_template_name": item.source_template_name,
            "supplier_id": item.supplier_id,
            "source_sample_order_id": getattr(item, "source_sample_order_id", None),
            "supplier_name": item.supplier.name if item.supplier else "本公司供应",
            "quantity_per_unit": item.quantity_per_unit,
            "quantity_unit": item.quantity_unit,
            "unit_count": item.unit_count,
            "total_quantity": item.total_quantity,
            "unit_price": item.unit_price,
            "pricing_unit": item.pricing_unit,
            "notes": item.notes,
            **product_fields,
        })
    return {
        "id": order.id, "code": order.code, "name": order.name,
        "customer_id": order.customer_id, "customer_name": customer_name,
        "is_submitted": order.is_submitted, "workflow_status": order.workflow_status,
        "delivery_date": order.delivery_date, "delivery_address": order.delivery_address,
        "delivery_lead_time": order.delivery_lead_time, "delivery_cycle": order.delivery_cycle,
        "settlement_period": order.settlement_period, "settlement_method": order.settlement_method,
        "settlement_amount": order.settlement_amount, "notes": order.notes,
        "is_suspended": order.is_suspended, "suspended_reason": order.suspended_reason,
        "version": order.version, "created_at": order.created_at,
        "updated_at": order.updated_at, "items": items,
    }


# ── Settlement Amount Calculator ──────────────────────────────────────

def calc_settlement_amount(items: list, delivery_fee: Any = None) -> Decimal:
    """Auto-calculate settlement amount: sum of (unit_price * total_quantity) + delivery_fee."""
    total = Decimal("0")
    for item in items:
        price = getattr(item, "unit_price", None) or Decimal("0")
        qty = getattr(item, "total_quantity", None) or Decimal("0")
        total += price * qty
    if delivery_fee is not None:
        total += Decimal(str(delivery_fee))
    return total


# ── MCP 写操作 Service（供 MCP 工具复用，不经过 REST）────────────────────

ORDER_HEADER_FIELDS = [
    "name", "customer_id", "delivery_date", "delivery_address", "delivery_lead_time",
    "delivery_cycle", "settlement_period", "settlement_method", "settlement_amount", "notes",
]


def _to_decimal(v: Any) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise HTTPException(422, "PAYLOAD_INVALID: 数值格式无效") from exc


def _to_date(v: Any) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v))
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, "PAYLOAD_INVALID: 日期格式无效") from exc


def _to_datetime(v: Any) -> datetime | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, "PAYLOAD_INVALID: 日期时间格式无效") from exc


def _get_order_service(
    db: Session, order_type: str, order_id: str, *, for_update: bool = False
) -> Any:
    order_type = require_order_type(order_type)
    model = models.SampleOrder if order_type == "sample" else models.FormalOrder
    query = select(model).where(model.id == order_id, model.deleted_at.is_(None))
    if for_update:
        query = query.with_for_update()
    order = db.scalar(query)
    if not order:
        raise HTTPException(422, "ENTITY_REFERENCE_INVALID: 订单不存在或已删除")
    return order


def _apply_order_header(order: Any, data: dict) -> None:
    for field in ORDER_HEADER_FIELDS:
        if field not in data:
            continue
        value = data[field]
        if field == "delivery_date":
            value = _to_date(value)
        elif field == "settlement_amount":
            value = _to_decimal(value)
        setattr(order, field, value)


def _apply_item_fields(item: Any, data: dict) -> None:
    # 产品规格字段
    for field in PRODUCT_FIELD_NAMES:
        if field in data and data[field] is not None:
            value = data[field]
            if field in ("unit_price", "tax_rate", "delivery_fee"):
                value = _to_decimal(value)
            setattr(item, field, value)
    # 订单明细特有字段
    if data.get("sku") is not None:
        item.sku = data["sku"]
    if data.get("supplier_id") is not None:
        item.supplier_id = data["supplier_id"]
    if data.get("quantity_unit") is not None:
        item.quantity_unit = data["quantity_unit"]
    if data.get("notes") is not None:
        item.notes = data["notes"]
    quantity_per_unit = _to_decimal(data.get("quantity_per_unit"))
    try:
        unit_count = int(data["unit_count"]) if data.get("unit_count") is not None else None
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, "PAYLOAD_INVALID: 件数格式无效") from exc
    total_quantity = _to_decimal(data.get("total_quantity"))
    item.quantity_per_unit = quantity_per_unit
    item.unit_count = unit_count
    item.total_quantity = total_quantity
    if item.total_quantity is None and quantity_per_unit is not None and unit_count is not None:
        item.total_quantity = quantity_per_unit * unit_count


def _require_order_item_references(db: Session, data: dict) -> None:
    supplier_id = data.get("supplier_id")
    if supplier_id is None:
        return
    supplier = db.scalar(select(models.Supplier.id).where(
        models.Supplier.id == supplier_id,
        models.Supplier.deleted_at.is_(None),
    ))
    if supplier is None:
        raise HTTPException(422, "ENTITY_REFERENCE_INVALID: 供应商不存在或已删除")


def _build_order_item(db: Session, order_type: str, data: dict) -> Any:
    order_type = require_order_type(order_type)
    _require_order_item_references(db, data)
    item = models.SampleOrderItem() if order_type == "sample" else models.FormalOrderItem()
    _apply_item_fields(item, data)
    return item


def create_customer_service(db: Session, operator: str, *, name: str, **fields: Any) -> models.Customer:
    """创建客户（MCP 写工具用）。name 必填，其余按 Customer 字段可选传入。"""
    name = (name or "").strip()
    if not name:
        raise HTTPException(422, "客户名称必填")
    customer = models.Customer(code=business_code("KH", db), name=name)
    for key, value in fields.items():
        if value is not None and hasattr(customer, key):
            setattr(customer, key, value)
    db.add(customer)
    db.flush()
    save_log(db, "customer", customer.id, customer.name, "create",
             operator, customer.code, None, model_to_dict(customer))
    return customer


def update_customer_service(db: Session, customer_id: str, operator: str, **fields: Any) -> models.Customer:
    """更新客户（MCP 写工具用）。仅更新传入的非空字段。"""
    customer = db.scalar(select(models.Customer).where(
        models.Customer.id == customer_id, models.Customer.deleted_at.is_(None)))
    if not customer:
        raise HTTPException(404, "客户不存在")
    old_data = model_to_dict(customer)
    for key, value in fields.items():
        if value is not None and hasattr(customer, key):
            setattr(customer, key, value)
    new_data = model_to_dict(customer)
    save_log(db, "customer", customer.id, customer.name, "update",
             operator, customer.code, old_data, new_data)
    return customer


def create_order_draft_service(db: Session, order_type: str, operator: str, data: dict) -> Any:
    """创建订单草稿（is_submitted=False）。order_type 为 sample/formal。"""
    order_type = require_order_type(order_type)
    model = models.SampleOrder if order_type == "sample" else models.FormalOrder
    prefix = "SO" if order_type == "sample" else "FO"
    name = (data.get("name") or "").strip()
    if not name:
        raise HTTPException(422, "订单名称必填")
    require_customer_reference(db, data.get("customer_id"))
    order = model(code=business_code(prefix, db))
    _apply_order_header(order, data)
    for item_data in data.get("items") or []:
        order.items.append(_build_order_item(db, order_type, item_data))
    db.add(order)
    db.flush()
    save_log(db, "order", order.id, order.name, "create", operator, order.code,
             None, {"name": order.name, "customer_id": order.customer_id})
    return order


def update_order_draft_service(
    db: Session,
    order_type: str,
    order_id: str,
    operator: str,
    patch: dict,
    expected_version: int,
) -> Any:
    """更新订单草稿。已提交订单拒绝按草稿编辑。"""
    order_type = require_order_type(order_type)
    order = _get_order_service(db, order_type, order_id, for_update=True)
    if order.is_submitted:
        raise HTTPException(409, "已提交订单不能按草稿编辑")
    if order.version != expected_version:
        raise HTTPException(
            409,
            f"ORDER_VERSION_CONFLICT: 审批目标版本 {expected_version}，当前版本 {order.version}",
        )
    if patch.get("customer_id") is not None:
        require_customer_reference(db, patch["customer_id"])
    old_data = {"name": order.name, "customer_id": order.customer_id,
                "delivery_date": str(order.delivery_date) if order.delivery_date else None}
    _apply_order_header(order, {k: v for k, v in patch.items() if k in ORDER_HEADER_FIELDS and v is not None})
    if "items" in patch and patch["items"] is not None:
        order.items.clear()
        for item_data in patch["items"]:
            order.items.append(_build_order_item(db, order_type, item_data))
    order.version += 1
    new_data = {"name": order.name, "customer_id": order.customer_id,
                "delivery_date": str(order.delivery_date) if order.delivery_date else None}
    save_log(db, "order", order.id, order.name, "update", operator, order.code, old_data, new_data)
    return order


def submit_order_service(
    db: Session,
    order_type: str,
    order_id: str,
    operator: str,
    expected_version: int,
) -> Any:
    """确认指定草稿版本；已提交或版本漂移必须重新审批。"""
    order_type = require_order_type(order_type)
    order = _get_order_service(db, order_type, order_id, for_update=True)
    if order.is_submitted:
        raise HTTPException(409, "ORDER_ALREADY_SUBMITTED: 订单已由其他确认请求提交")
    if order.version != expected_version:
        raise HTTPException(
            409,
            f"ORDER_VERSION_CONFLICT: 审批版本 {expected_version}，当前版本 {order.version}",
        )
    validate_submit(order)
    if not order.settlement_amount or order.settlement_amount == 0:
        order.settlement_amount = calc_settlement_amount(order.items)
    order.is_submitted = True
    order.workflow_status = workflow_config(order_type)[0].value
    order.version += 1
    db.add(models.OrderWorkflowLog(
        order_type=order_type, order_id=order.id, action="SUBMIT",
        to_status=order.workflow_status, operator=operator))
    save_log(db, "order", order.id, order.name, "submit", operator, order.code,
             {"is_submitted": False}, {"is_submitted": True, "workflow_status": order.workflow_status})
    return order


def update_business_status_service(db: Session, entity_type: str, entity_id: str,
                                   status: str, operator: str, remark: str | None = None) -> Any:
    """更新业务状态。entity_type: sample/formal/customer/demand。"""
    t = (entity_type or "").lower()
    if t in ("sample", "sample_order", "formal", "formal_order", "order"):
        order_type = "sample" if t.startswith("sample") else "formal"
        order = _get_order_service(db, order_type, entity_id, for_update=True)
        if not order.is_submitted:
            raise HTTPException(409, "草稿订单不能更新流程状态，请先确认")
        if order.is_suspended:
            raise HTTPException(409, "已中止订单不能推进流程")
        valid = [s.value for s in workflow_config(order_type)]
        if status not in valid:
            raise HTTPException(409, f"无效状态，允许值：{valid}")
        old_status = order.workflow_status
        if status == old_status:
            return order
        current_index = valid.index(old_status) if old_status in valid else -1
        target_index = valid.index(status)
        if current_index < 0 or target_index != current_index + 1:
            raise HTTPException(
                409,
                "STATUS_TRANSITION_INVALID: 订单状态只能推进到下一合法阶段",
            )
        order.workflow_status = status
        order.version += 1
        db.add(models.OrderWorkflowLog(
            order_type=order_type, order_id=order.id, action="STATUS_CHANGE",
            from_status=old_status, to_status=status, operator=operator, notes=remark))
        save_log(db, "order", order.id, order.name, "status_change", operator, order.code,
                 {"workflow_status": old_status}, {"workflow_status": status})
        return order
    if t == "customer":
        obj = db.scalar(select(models.Customer).where(
            models.Customer.id == entity_id, models.Customer.deleted_at.is_(None)))
        if not obj:
            raise HTTPException(404, "客户不存在")
        old_status = obj.status
        obj.status = status
        save_log(db, "customer", obj.id, obj.name, "status_change", operator, obj.code,
                 {"status": old_status}, {"status": status})
        return obj
    if t in ("demand", "customer_demand", "customer_requirement"):
        obj = db.scalar(select(models.CustomerDemand).where(
            models.CustomerDemand.id == entity_id, models.CustomerDemand.deleted_at.is_(None)))
        if not obj:
            raise HTTPException(404, "需求不存在")
        old_status = obj.status
        obj.status = status
        save_log(db, "demand", obj.id, obj.name, "status_change", operator, obj.code,
                 {"status": old_status}, {"status": status})
        return obj
    raise HTTPException(422, "entity_type 必须是 sample/formal/customer/demand")


def append_business_note_service(db: Session, entity_type: str, entity_id: str, content: str,
                                 operator: str, source: str | None = None,
                                 occurred_at: Any = None) -> models.BusinessNote:
    """追加一条业务沟通备注。"""
    content = (content or "").strip()
    if not content:
        raise HTTPException(422, "备注内容必填")
    require_business_entity(db, entity_type, entity_id)
    note = models.BusinessNote(
        entity_type=entity_type, entity_id=entity_id, content=content,
        source=source, occurred_at=_to_datetime(occurred_at), operator=operator,
    )
    db.add(note)
    db.flush()
    return note


def update_commercial_terms_service(db: Session, operator: str, *, customer_id: str | None = None,
                                    order_type: str | None = None, order_id: str | None = None,
                                    **fields: Any) -> models.CommercialTerms:
    """写入/更新商务条件。按 (customer_id, order_id) 维护一条当前记录。"""
    if not customer_id and not order_id:
        raise HTTPException(422, "customer_id 或 order_id 至少提供一个")
    if customer_id:
        require_customer_reference(db, customer_id)
    order = None
    if order_id:
        order_type = require_order_type(order_type)
        order = _get_order_service(db, order_type, order_id)
    if customer_id and order is not None and order.customer_id != customer_id:
        raise HTTPException(
            422,
            "ENTITY_REFERENCE_INVALID: 订单不属于指定客户",
        )
    if order is not None:
        customer_id = order.customer_id
        query = select(models.CommercialTerms).where(
            models.CommercialTerms.order_type == order_type,
            models.CommercialTerms.order_id == order_id,
        )
    else:
        query = select(models.CommercialTerms).where(
            models.CommercialTerms.customer_id == customer_id,
            models.CommercialTerms.order_id.is_(None),
        )
    query = query.order_by(models.CommercialTerms.created_at.desc())
    term = db.scalar(query.with_for_update())
    if not term:
        term = models.CommercialTerms(customer_id=customer_id, order_type=order_type, order_id=order_id)
        db.add(term)
    for key, value in fields.items():
        if value is not None and hasattr(term, key):
            setattr(term, key, value)
    term.operator = operator
    db.flush()
    return term


def link_business_entities_service(db: Session, source_type: str, source_id: str, target_type: str,
                                   target_id: str, relation_type: str, operator: str) -> Any:
    """建立业务关联。当前支持：样品订单 → 正式订单（converted_to）。"""
    s = (source_type or "").lower()
    t = (target_type or "").lower()
    r = (relation_type or "").lower()
    if s in ("sample", "sample_order") and t in ("formal", "formal_order") and r in ("converted_to", "source"):
        sample = _get_order_service(db, "sample", source_id, for_update=True)
        formal = _get_order_service(db, "formal", target_id, for_update=True)
        if formal.is_submitted:
            raise HTTPException(409, "已提交正式订单不能修改来源关联")
        if sample.customer_id is None or formal.customer_id is None \
                or sample.customer_id != formal.customer_id:
            raise HTTPException(422, "ENTITY_REFERENCE_INVALID: 样品与正式订单客户不一致")
        formal.source_sample_order_id = source_id
        formal.version += 1
        save_log(db, "order", formal.id, formal.name, "link", operator, formal.code,
                 None, {"source_sample_order_id": source_id})
        return formal
    raise HTTPException(400, "该关联类型暂不支持（客户↔需求↔模板↔订单等关系已由系统外键天然维护）")
