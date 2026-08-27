import asyncio
import hashlib
import json
import time
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session as SqlAlchemySession

from app import mcp_server as mcp_server_module
from app import mcp_write as mcp_write_module
from app import models
from app.config import Settings
from app.database import SessionLocal
from app.enums import FORMAL_FLOW
from app.mcp_server import StaticServiceTokenVerifier, mcp


@pytest.fixture(scope="module")
def mcp_client():
    with TestClient(mcp.streamable_http_app()) as client:
        yield client


def _rpc_result(response):
    assert response.status_code == 200, response.text
    data_line = next(line for line in response.text.splitlines() if line.startswith("data: "))
    return json.loads(data_line.removeprefix("data: "))["result"]


def _list_tools(client: TestClient, token: str) -> set[str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    initialized = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "security-test", "version": "1"},
            },
        },
    )
    _rpc_result(initialized)
    headers["Mcp-Session-Id"] = initialized.headers["Mcp-Session-Id"]
    notification = client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert notification.status_code == 202, notification.text
    listed = client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )
    tools = _rpc_result(listed)["tools"]
    return {tool["name"] for tool in tools}


def _list_tool_definitions(client: TestClient, token: str) -> dict[str, dict]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    initialized = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "security-test", "version": "1"},
            },
        },
    )
    _rpc_result(initialized)
    headers["Mcp-Session-Id"] = initialized.headers["Mcp-Session-Id"]
    notification = client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert notification.status_code == 202, notification.text
    listed = client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )
    return {tool["name"]: tool for tool in _rpc_result(listed)["tools"]}


def _call_tool(client: TestClient, token: str, name: str, arguments: dict):
    arguments = _sign_write_arguments(name, arguments)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    initialized = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "security-test", "version": "1"},
            },
        },
    )
    _rpc_result(initialized)
    headers["Mcp-Session-Id"] = initialized.headers["Mcp-Session-Id"]
    notification = client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert notification.status_code == 202, notification.text
    called = client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    return _rpc_result(called)


def _sign_write_arguments(name: str, arguments: dict) -> dict:
    arguments = json.loads(json.dumps(arguments, ensure_ascii=False))
    context = arguments.get("write_context")
    if not context or context.get("approval_grant") != "AUTO_APPROVAL_GRANT_PLACEHOLDER_123456":
        return arguments

    def normalize(value):
        if isinstance(value, dict):
            return {
                key: normalize(item)
                for key, item in value.items()
                if key != "write_context" and item is not None
            }
        if isinstance(value, list):
            return [normalize(item) for item in value]
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value

    payload = normalize(arguments)
    if name == "create_order_draft" and "items" not in payload:
        payload["items"] = []
    draft_version = context.pop("_approval_draft_version", 1)
    target_version = context.pop("_approval_target_version", None)
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    context["approval_grant"] = jwt.encode(
        {
            "iss": "zimu",
            "aud": "kehuzx-mcp",
            "exp": int(time.time()) + 300,
            "approval_id": "approval-100",
            "operator_id": "operator-7",
            "operator_name": "张经理",
            "logical_target": context["logical_target"],
            "operation": name,
            "payload_hash": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            "draft_version": draft_version,
            "target_version": target_version,
            "request_id": context["request_id"],
            "idempotency_key": context["idempotency_key"],
        },
        "test-approval-signing-key-32-bytes",
        algorithm="HS256",
    )
    return arguments


def _write_context(
    step: str,
    logical_target: str,
    target_version: int | None = None,
    draft_version: int = 1,
) -> dict:
    return {
        "idempotency_key": f"journey-100-{step}",
        "request_id": f"request-100-{step}",
        "logical_target": logical_target,
        "approval_grant": "AUTO_APPROVAL_GRANT_PLACEHOLDER_123456",
        "_approval_draft_version": draft_version,
        "_approval_target_version": target_version,
    }


def _successful_write(client: TestClient, name: str, arguments: dict) -> dict:
    result = _call_tool(client, "test-write-token", name, arguments)
    assert result["isError"] is False, result
    payload = json.loads(result["content"][0]["text"])
    assert payload["status"] == "SUCCEEDED", payload
    return payload["result"]


def test_search_orders_exposes_customer_id_for_cross_system_attribution(mcp_client):
    with SessionLocal() as db:
        customer = models.Customer(code="C-001", name="华北餐饮")
        order = models.SampleOrder(code="SO-001", name="样品订单", customer=customer)
        db.add_all([customer, order])
        db.commit()
        customer_id = customer.id

    result = _call_tool(
        mcp_client,
        "test-read-token",
        "search_orders",
        {"type": "sample", "customer": "C-001"},
    )
    assert result["isError"] is False, result
    payload = json.loads(result["content"][0]["text"])
    assert payload["items"][0]["customer_id"] == customer_id
    assert payload["items"][0]["customer_name"] == "华北餐饮"


def test_mcp_rejects_unauthenticated_initialize(mcp_client):
    response = mcp_client.post(
        "/mcp",
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "security-test", "version": "1"},
            },
        },
    )

    assert response.status_code == 401


def test_mcp_tool_visibility_follows_service_scope(mcp_client):
    reader_tools = _list_tools(mcp_client, "test-read-token")
    followup_tools = _list_tools(mcp_client, "test-followup-read-token")
    writer_tools = _list_tools(mcp_client, "test-write-token")

    assert "search_customers" in reader_tools
    assert "create_customer" not in reader_tools
    assert followup_tools == {
        "search_customers",
        "get_customer_detail",
        "search_demands",
        "search_orders",
        "get_order_detail",
    }
    assert "create_customer" in writer_tools


def test_read_service_cannot_call_hidden_write_tool(mcp_client):
    result = _call_tool(
        mcp_client,
        "test-read-token",
        "create_customer",
        {"customer_name": "不应创建的客户"},
    )

    assert result["isError"] is True
    assert "无 Kehuzx 写权限" in result["content"][0]["text"]


def test_followup_service_cannot_call_unapproved_read_tool(mcp_client):
    result = _call_tool(
        mcp_client,
        "test-followup-read-token",
        "get_dashboard",
        {},
    )

    assert result["isError"] is True
    assert "客户跟进服务身份无此工具权限" in result["content"][0]["text"]


def test_create_customer_replay_returns_first_persisted_result(mcp_client):
    write_context = _write_context("followup-42", "customer:followup-42")
    write_context["idempotency_key"] = "followup-42-customer"
    write_context["request_id"] = "zimu-request-42"
    arguments = {
        "write_context": write_context,
        "customer_name": "幂等客户",
        "source": "Zimu Business Follow-up",
    }

    first = _call_tool(mcp_client, "test-write-token", "create_customer", arguments)
    replay = _call_tool(mcp_client, "test-write-token", "create_customer", arguments)

    assert first["isError"] is False
    assert replay["isError"] is False
    first_payload = json.loads(first["content"][0]["text"])
    replay_payload = json.loads(replay["content"][0]["text"])
    assert replay_payload == first_payload
    assert first_payload["status"] == "SUCCEEDED"
    assert first_payload["result"]["name"] == "幂等客户"


def test_create_customer_rejects_idempotency_key_payload_conflict(mcp_client):
    context = _write_context("followup-43", "customer:followup-43")
    context["idempotency_key"] = "followup-43-customer"
    context["request_id"] = "zimu-request-43"
    first = _call_tool(
        mcp_client,
        "test-write-token",
        "create_customer",
        {"write_context": context, "customer_name": "首次客户"},
    )
    conflict = _call_tool(
        mcp_client,
        "test-write-token",
        "create_customer",
        {"write_context": context, "customer_name": "冲突客户"},
    )

    assert first["isError"] is False
    assert conflict["isError"] is True
    assert "IDEMPOTENCY_CONFLICT" in conflict["content"][0]["text"]


def test_approval_grant_cannot_be_reused_for_a_different_payload(mcp_client):
    arguments = _sign_write_arguments(
        "create_customer",
        {
            "write_context": _write_context(
                "approval-payload-binding", "customer:approval-payload-binding"
            ),
            "customer_name": "审批绑定客户",
        },
    )
    changed_arguments = json.loads(json.dumps(arguments, ensure_ascii=False))
    changed_arguments["customer_name"] = "被篡改的客户"

    result = _call_tool(
        mcp_client,
        "test-write-token",
        "create_customer",
        changed_arguments,
    )

    assert result["isError"] is True
    assert "APPROVAL_GRANT_INVALID" in result["content"][0]["text"]


def test_approval_distinguishes_omitted_items_from_clear_all_items(mcp_client):
    customer = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("items-binding-customer", "customer:items-binding"),
            "customer_name": "明细审批客户",
        },
    )
    order = _successful_write(
        mcp_client,
        "create_order_draft",
        {
            "write_context": _write_context("items-binding-order", "formal:items-binding"),
            "order_type": "formal",
            "name": "明细审批订单",
            "customer_id": customer["customer_id"],
            "items": [{"product_name": "牛肉", "quantity_per_unit": 1, "unit_count": 1}],
        },
    )
    arguments = _sign_write_arguments(
        "update_order_draft",
        {
            "write_context": _write_context(
                "items-binding-update", f"formal:{order['order_id']}", order["version"]
            ),
            "order_type": "formal",
            "order_id": order["order_id"],
            "notes": "只改备注",
        },
    )
    arguments["items"] = []

    result = _call_tool(mcp_client, "test-write-token", "update_order_draft", arguments)

    assert result["isError"] is True
    assert "APPROVAL_GRANT_INVALID" in result["content"][0]["text"]


def test_every_write_tool_requires_attributed_write_context(mcp_client):
    tools = _list_tool_definitions(mcp_client, "test-write-token")
    write_tools = {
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
    }

    for name in write_tools:
        assert "write_context" in tools[name]["inputSchema"]["required"], name


def test_full_write_journey_is_attributed_and_idempotent(mcp_client):
    customer = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("customer-create", "customer:journey-100"),
            "customer_name": "旅程客户",
        },
    )
    _successful_write(
        mcp_client,
        "update_customer",
        {
            "write_context": _write_context(
                "customer-update", f"customer:{customer['customer_id']}"
            ),
            "customer_id": customer["customer_id"],
            "status": "合作中",
        },
    )
    sample = _successful_write(
        mcp_client,
        "create_sample_request",
        {
            "write_context": _write_context("sample-create", "sample:journey-100"),
            "customer_id": customer["customer_id"],
            "sample_name": "旅程样品",
            "product_name": "牛肩切片",
            "quantity_per_unit": 1,
            "unit_count": 2,
            "expected_delivery_date": "2026-09-10",
        },
    )
    _successful_write(
        mcp_client,
        "update_sample",
        {
            "write_context": _write_context("sample-update", f"sample:{sample['sample_id']}"),
            "sample_id": sample["sample_id"],
            "test_result": "符合要求",
        },
    )
    formal = _successful_write(
        mcp_client,
        "create_order_draft",
        {
            "write_context": _write_context("formal-create", "formal:journey-100"),
            "order_type": "formal",
            "name": "旅程正式订单",
            "customer_id": customer["customer_id"],
            "delivery_date": "2026-09-12",
            "items": [
                {
                    "product_name": "牛肩切片",
                    "quantity_per_unit": 1,
                    "unit_count": 2,
                }
            ],
        },
    )
    updated_formal = _successful_write(
        mcp_client,
        "update_order_draft",
        {
            "write_context": _write_context(
                "formal-update", f"formal:{formal['order_id']}", formal["version"]
            ),
            "order_type": "formal",
            "order_id": formal["order_id"],
            "notes": "来源于已确认跟进",
        },
    )
    linked_formal = _successful_write(
        mcp_client,
        "link_business_entities",
        {
            "write_context": _write_context("sample-link", f"formal:{formal['order_id']}"),
            "source_type": "sample",
            "source_id": sample["sample_id"],
            "target_type": "formal",
            "target_id": formal["order_id"],
            "relation_type": "converted_to",
        },
    )
    _successful_write(
        mcp_client,
        "update_commercial_terms",
        {
            "write_context": _write_context("formal-terms", f"formal:{formal['order_id']}"),
            "order_type": "formal",
            "order_id": formal["order_id"],
            "payment_terms": "月结 30 天",
        },
    )
    _successful_write(
        mcp_client,
        "append_business_note",
        {
            "write_context": _write_context("formal-note", f"formal:{formal['order_id']}"),
            "entity_type": "formal",
            "entity_id": formal["order_id"],
            "content": "Zimu Approval approval-100",
        },
    )
    _successful_write(
        mcp_client,
        "confirm_order",
        {
            "write_context": _write_context(
                "formal-confirm",
                f"formal:{formal['order_id']}",
                linked_formal["version"],
            ),
            "order_type": "formal",
            "order_id": formal["order_id"],
        },
    )
    _successful_write(
        mcp_client,
        "update_business_status",
        {
            "write_context": _write_context(
                "customer-status", f"customer:{customer['customer_id']}"
            ),
            "entity_type": "customer",
            "entity_id": customer["customer_id"],
            "status": "合作中",
        },
    )
    logs = _call_tool(
        mcp_client,
        "test-read-token",
        "get_entity_logs",
        {"entity_type": "order", "entity_id": formal["order_id"]},
    )
    assert logs["isError"] is False
    log_items = [json.loads(block["text"]) for block in logs["content"]]
    assert {item["operator"] for item in log_items} == {"张经理"}


def test_order_write_rejects_unknown_order_type_before_persisting(mcp_client):
    result = _call_tool(
        mcp_client,
        "test-write-token",
        "create_order_draft",
        {
            "write_context": _write_context("invalid-type", "invoice:invalid-type"),
            "order_type": "invoice",
            "name": "不应创建的订单",
        },
    )

    assert result["isError"] is True
    assert "ORDER_TYPE_INVALID" in result["content"][0]["text"]


def test_formal_order_status_cannot_skip_workflow_steps(mcp_client):
    customer = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("jump-customer", "customer:jump-test"),
            "customer_name": "状态门禁客户",
        },
    )
    formal = _successful_write(
        mcp_client,
        "create_order_draft",
        {
            "write_context": _write_context("jump-create", "formal:jump-test"),
            "order_type": "formal",
            "name": "状态门禁订单",
            "customer_id": customer["customer_id"],
            "delivery_date": "2026-09-20",
            "items": [
                {
                    "product_name": "牛肉",
                    "quantity_per_unit": 1,
                    "unit_count": 1,
                }
            ],
        },
    )
    _successful_write(
        mcp_client,
        "confirm_order",
        {
            "write_context": _write_context(
                "jump-confirm", f"formal:{formal['order_id']}", formal["version"]
            ),
            "order_type": "formal",
            "order_id": formal["order_id"],
        },
    )

    jumped = _call_tool(
        mcp_client,
        "test-write-token",
        "update_business_status",
        {
            "write_context": _write_context("jump-final", f"formal:{formal['order_id']}"),
            "entity_type": "formal",
            "entity_id": formal["order_id"],
            "status": "DELIVERED_TO_CUSTOMER",
        },
    )

    assert jumped["isError"] is True
    assert "STATUS_TRANSITION_INVALID" in jumped["content"][0]["text"]


def test_writer_can_read_back_attributed_request_result(mcp_client):
    write_context = _write_context("readback-create", "customer:readback")
    created = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": write_context,
            "customer_name": "对账客户",
        },
    )

    writer_tools = _list_tools(mcp_client, "test-write-token")
    reader_tools = _list_tools(mcp_client, "test-read-token")
    assert "get_mcp_write_request" in writer_tools
    assert "get_mcp_write_request" not in reader_tools

    readback = _call_tool(
        mcp_client,
        "test-write-token",
        "get_mcp_write_request",
        {"request_id": write_context["request_id"]},
    )

    assert readback["isError"] is False
    payload = json.loads(readback["content"][0]["text"])
    assert payload["status"] == "SUCCEEDED"
    assert payload["approval_id"] == "approval-100"
    assert payload["operator_id"] == "operator-7"
    assert payload["operator_name"] == "张经理"
    assert payload["payload_hash"]
    assert payload["result"]["customer_id"] == created["customer_id"]

    entity_readback = _call_tool(
        mcp_client,
        "test-write-token",
        "get_mcp_write_request",
        {
            "external_entity_type": "customer",
            "external_entity_id": created["customer_id"],
        },
    )
    entity_payload = json.loads(entity_readback["content"][0]["text"])
    assert entity_payload["request_id"] == write_context["request_id"]


def test_business_rejection_is_failed_and_requires_a_new_authorized_request(mcp_client):
    customer = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("retry-customer", "customer:retry-test"),
            "customer_name": "重试客户",
        },
    )
    draft_context = _write_context("retry-create", "formal:retry-test")
    formal = _successful_write(
        mcp_client,
        "create_order_draft",
        {
            "write_context": draft_context,
            "order_type": "formal",
            "name": "待补齐订单",
            "customer_id": customer["customer_id"],
        },
    )
    confirm_context = _write_context(
        "retry-confirm", f"formal:{formal['order_id']}", formal["version"]
    )
    confirm_arguments = {
        "write_context": confirm_context,
        "order_type": "formal",
        "order_id": formal["order_id"],
    }

    failed = _call_tool(
        mcp_client,
        "test-write-token",
        "confirm_order",
        confirm_arguments,
    )
    assert failed["isError"] is True

    readback = _call_tool(
        mcp_client,
        "test-write-token",
        "get_mcp_write_request",
        {"request_id": confirm_context["request_id"]},
    )
    failed_request = json.loads(readback["content"][0]["text"])
    assert failed_request["status"] == "FAILED"

    entity_readback = _call_tool(
        mcp_client,
        "test-write-token",
        "get_mcp_write_request",
        {"external_entity_type": "formal", "external_entity_id": formal["order_id"]},
    )
    failed_by_entity = json.loads(entity_readback["content"][0]["text"])
    assert failed_by_entity["request_id"] == confirm_context["request_id"]
    assert failed_by_entity["status"] == "FAILED"

    draft_readback = _call_tool(
        mcp_client,
        "test-write-token",
        "get_mcp_write_request",
        {"request_id": draft_context["request_id"]},
    )
    draft_request = json.loads(draft_readback["content"][0]["text"])
    assert draft_request["status"] == "SUCCEEDED"
    assert draft_request["result"]["order_id"] == formal["order_id"]

    completed_draft = _successful_write(
        mcp_client,
        "update_order_draft",
        {
            "write_context": _write_context(
                "retry-complete", f"formal:{formal['order_id']}", formal["version"]
            ),
            "order_type": "formal",
            "order_id": formal["order_id"],
            "delivery_date": "2026-09-22",
            "items": [
                {
                    "product_name": "牛肉",
                    "quantity_per_unit": 1,
                    "unit_count": 1,
                }
            ],
        },
    )
    rejected_replay = _call_tool(
        mcp_client,
        "test-write-token",
        "confirm_order",
        confirm_arguments,
    )
    assert rejected_replay["isError"] is False
    rejected_payload = json.loads(rejected_replay["content"][0]["text"])
    assert rejected_payload["status"] == "FAILED"

    retried = _successful_write(
        mcp_client,
        "confirm_order",
        {
            "write_context": _write_context(
                "retry-confirm-after-fix",
                f"formal:{formal['order_id']}",
                completed_draft["version"],
            ),
            "order_type": "formal",
            "order_id": formal["order_id"],
        },
    )
    assert retried["is_submitted"] is True


def test_request_id_cannot_be_reused_for_another_write(mcp_client):
    first_context = _write_context("request-reuse-first", "customer:request-reuse")
    _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": first_context,
            "customer_name": "请求一",
        },
    )
    second_context = _write_context("request-reuse-second", "customer:request-reuse-2")
    second_context["request_id"] = first_context["request_id"]

    conflict = _call_tool(
        mcp_client,
        "test-write-token",
        "create_customer",
        {
            "write_context": second_context,
            "customer_name": "请求二",
        },
    )

    assert conflict["isError"] is True
    assert "REQUEST_ID_CONFLICT" in conflict["content"][0]["text"]


def test_idempotency_replay_requires_the_original_request_id(mcp_client):
    first_context = _write_context("idem-request-first", "customer:idem-request")
    arguments = {
        "write_context": first_context,
        "customer_name": "幂等请求客户",
    }
    _successful_write(mcp_client, "create_customer", arguments)
    second_context = _write_context("idem-request-second", "customer:idem-request")
    second_context["idempotency_key"] = first_context["idempotency_key"]

    conflict = _call_tool(
        mcp_client,
        "test-write-token",
        "create_customer",
        {"write_context": second_context, "customer_name": "幂等请求客户"},
    )

    assert conflict["isError"] is True
    assert "APPROVAL_CONTEXT_CONFLICT" in conflict["content"][0]["text"]


def test_order_write_rejects_missing_customer_reference(mcp_client):
    result = _call_tool(
        mcp_client,
        "test-write-token",
        "create_order_draft",
        {
            "write_context": _write_context("missing-customer", "formal:missing-customer"),
            "order_type": "formal",
            "name": "引用不存在客户的订单",
            "customer_id": "missing-customer-id",
        },
    )

    assert result["isError"] is True
    assert "ENTITY_REFERENCE_INVALID" in result["content"][0]["text"]


def test_sample_request_requires_an_active_customer_without_partial_business_writes(
    mcp_client,
):
    tools = _list_tool_definitions(mcp_client, "test-write-token")
    assert "customer_id" in tools["create_sample_request"]["inputSchema"]["required"]

    omitted = _call_tool(
        mcp_client,
        "test-write-token",
        "create_sample_request",
        {
            "write_context": _write_context(
                "sample-customer-omitted", "sample:customer-omitted"
            ),
            "sample_name": "缺少客户的样品",
        },
    )
    assert omitted["isError"] is True
    assert "customer_id" in omitted["content"][0]["text"]

    with SessionLocal() as db:
        deleted_customer = models.Customer(code="KH-DELETED", name="已删除客户")
        db.add(deleted_customer)
        db.flush()
        deleted_customer.deleted_at = datetime.utcnow()
        db.commit()
        deleted_customer_id = deleted_customer.id

    cases = [
        ("empty", ""),
        ("blank", "   "),
        ("missing", "missing-customer-id"),
        ("deleted", deleted_customer_id),
    ]
    for suffix, customer_id in cases:
        with SessionLocal() as db:
            counts_before = (
                db.query(models.SampleOrder).count(),
                db.query(models.SampleOrderItem).count(),
                db.query(models.OperationLog).count(),
            )

        result = _call_tool(
            mcp_client,
            "test-write-token",
            "create_sample_request",
            {
                "write_context": _write_context(
                    f"sample-customer-{suffix}", f"sample:customer-{suffix}"
                ),
                "customer_id": customer_id,
                "sample_name": "无效客户的样品",
            },
        )

        assert result["isError"] is True
        assert "ENTITY_REFERENCE_INVALID" in result["content"][0]["text"]
        with SessionLocal() as db:
            assert (
                db.query(models.SampleOrder).count(),
                db.query(models.SampleOrderItem).count(),
                db.query(models.OperationLog).count(),
            ) == counts_before


def test_malformed_business_values_are_permanent_payload_rejections(mcp_client):
    context = _write_context("invalid-date", "formal:invalid-date")
    result = _call_tool(
        mcp_client,
        "test-write-token",
        "create_order_draft",
        {
            "write_context": context,
            "order_type": "formal",
            "name": "日期无效订单",
            "delivery_date": "not-a-date",
        },
    )

    assert result["isError"] is True
    assert "PAYLOAD_INVALID" in result["content"][0]["text"]
    readback = _call_tool(
        mcp_client,
        "test-write-token",
        "get_mcp_write_request",
        {"request_id": context["request_id"]},
    )
    assert json.loads(readback["content"][0]["text"])["status"] == "FAILED"

    customer = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("invalid-time-customer", "customer:invalid-time"),
            "customer_name": "时间格式客户",
        },
    )
    note_context = _write_context(
        "invalid-time-note", f"customer:{customer['customer_id']}"
    )
    note = _call_tool(
        mcp_client,
        "test-write-token",
        "append_business_note",
        {
            "write_context": note_context,
            "entity_type": "customer",
            "entity_id": customer["customer_id"],
            "content": "无效时间不能重试",
            "occurred_at": "not-a-time",
        },
    )
    assert note["isError"] is True
    assert "PAYLOAD_INVALID" in note["content"][0]["text"]


def test_production_configuration_rejects_repository_default_secrets():
    with pytest.raises(ValidationError, match="production secrets"):
        Settings(
            _env_file=None,
            app_environment="production",
            secret_key="khzx-dev-secret-change-in-production-2026",
            mcp_read_token="r" * 32,
            mcp_followup_read_token="f" * 32,
            mcp_write_token="w" * 32,
            mcp_approval_signing_key="a" * 32,
        )


def test_production_bootstrap_rejects_the_shipped_placeholder_password():
    with pytest.raises(ValidationError, match="one-time strong credentials"):
        Settings(
            _env_file=None,
            app_environment="production",
            app_role="bootstrap",
            bootstrap_admin_username="admin",
            bootstrap_admin_password="replace_with_one_time_random_20_plus_characters",
        )


@pytest.mark.parametrize(
    ("values", "secret"),
    [
        ({"database_password": "VERY-SECRET-DATABASE"}, "VERY-SECRET-DATABASE"),
        (
            {
                "app_environment": "production",
                "app_role": "bootstrap",
                "bootstrap_admin_username": "admin",
                "bootstrap_admin_password": "VERY-SECRET-BOOT",
            },
            "VERY-SECRET-BOOT",
        ),
        (
            {
                "app_environment": "production",
                "app_role": "api",
                "secret_key": "VERY-SECRET-APP",
            },
            "VERY-SECRET-APP",
        ),
    ],
)
def test_configuration_errors_never_echo_secret_inputs(values, secret):
    with pytest.raises(ValidationError) as failure:
        Settings(_env_file=None, **values)

    assert secret not in str(failure.value)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("secret_key", "mcp_read_token"),
        ("secret_key", "mcp_followup_read_token"),
        ("secret_key", "mcp_write_token"),
        ("secret_key", "mcp_approval_signing_key"),
        ("mcp_read_token", "mcp_write_token"),
        ("mcp_read_token", "mcp_followup_read_token"),
        ("mcp_read_token", "mcp_approval_signing_key"),
        ("mcp_followup_read_token", "mcp_write_token"),
        ("mcp_followup_read_token", "mcp_approval_signing_key"),
        ("mcp_write_token", "mcp_approval_signing_key"),
    ],
)
def test_production_configuration_rejects_every_secret_collision(left, right):
    values = {
        "secret_key": "s" * 32,
        "mcp_read_token": "r" * 32,
        "mcp_followup_read_token": "f" * 32,
        "mcp_write_token": "w" * 32,
        "mcp_approval_signing_key": "a" * 32,
    }
    values[right] = values[left]

    with pytest.raises(ValidationError, match="production secrets"):
        Settings(_env_file=None, app_environment="production", **values)


def test_stale_in_progress_write_requires_reconciliation_before_replay(mcp_client):
    write_context = _write_context("stale-write", "customer:stale-write")
    arguments = {
        "write_context": write_context,
        "customer_name": "需对账客户",
    }
    _successful_write(mcp_client, "create_customer", arguments)
    with SessionLocal() as db:
        request = db.scalar(
            select(models.McpWriteRequest).where(
                models.McpWriteRequest.request_id == write_context["request_id"],
            )
        )
        request.status = "IN_PROGRESS"
        request.result_json = None
        request.updated_at = datetime.utcnow() - timedelta(minutes=5)
        db.commit()

    replay = _call_tool(
        mcp_client,
        "test-write-token",
        "create_customer",
        arguments,
    )

    assert replay["isError"] is False
    payload = json.loads(replay["content"][0]["text"])
    assert payload["status"] == "RECONCILIATION_REQUIRED"
    assert payload["result"] is None


def test_stale_reconciliation_cas_preserves_a_concurrent_success(mcp_client):
    context = _write_context("stale-cas", "customer:stale-cas")
    _successful_write(
        mcp_client,
        "create_customer",
        {"write_context": context, "customer_name": "并发成功客户"},
    )
    with SessionLocal() as stale_db:
        stale_request = stale_db.scalar(
            select(models.McpWriteRequest).where(
                models.McpWriteRequest.request_id == context["request_id"]
            )
        )
        stale_request.status = "IN_PROGRESS"
        stale_request.result_json = None
        stale_request.updated_at = datetime.utcnow() - timedelta(minutes=5)
        stale_db.commit()

        with SessionLocal() as winner_db:
            winner = winner_db.get(models.McpWriteRequest, stale_request.id)
            winner.status = "SUCCEEDED"
            winner.result_json = {"customer_id": "winner"}
            winner_db.commit()

        claim = mcp_write_module._handle_existing(
            stale_db,
            stale_request,
            mcp_write_module.McpWriteContext.model_validate(context),
            stale_request.payload_hash,
        )

    assert claim.response["status"] == "SUCCEEDED"
    assert claim.response["result"] == {"customer_id": "winner"}


def test_retryable_technical_failure_can_replay_the_same_authorized_request(
    mcp_client,
    monkeypatch,
):
    real_create = mcp_server_module.create_customer_service
    attempts = 0

    def fail_once(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary database fault password=super-secret")
        return real_create(*args, **kwargs)

    monkeypatch.setattr(mcp_server_module, "create_customer_service", fail_once)
    context = _write_context("retryable-fault", "customer:retryable-fault")
    arguments = {
        "write_context": context,
        "customer_name": "技术故障重试客户",
    }

    failed = _call_tool(mcp_client, "test-write-token", "create_customer", arguments)
    assert failed["isError"] is True
    assert "super-secret" not in failed["content"][0]["text"]
    assert "WRITE_FAILED_RETRYABLE" in failed["content"][0]["text"]
    readback = _call_tool(
        mcp_client,
        "test-write-token",
        "get_mcp_write_request",
        {"request_id": context["request_id"]},
    )
    assert json.loads(readback["content"][0]["text"])["status"] == "FAILED_RETRYABLE"

    replay = _call_tool(mcp_client, "test-write-token", "create_customer", arguments)
    replay_payload = json.loads(replay["content"][0]["text"])
    assert replay["isError"] is False
    assert replay_payload["status"] == "SUCCEEDED"
    assert replay_payload["result"]["name"] == "技术故障重试客户"


def test_failure_recovery_cas_miss_is_sanitized_and_left_for_reconciliation(
    mcp_client, monkeypatch
):
    def fail_action(*args, **kwargs):
        raise RuntimeError("action password=action-secret")

    def lose_recovery_race(*args, **kwargs):
        return False

    monkeypatch.setattr(mcp_server_module, "create_customer_service", fail_action)
    monkeypatch.setattr("app.mcp_write._mark_failure", lose_recovery_race)
    context = _write_context("recovery-failure", "customer:recovery-failure")

    result = _call_tool(
        mcp_client,
        "test-write-token",
        "create_customer",
        {"write_context": context, "customer_name": "恢复失败客户"},
    )

    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "WRITE_RECOVERY_UNCERTAIN" in text
    assert "action-secret" not in text


def test_commercial_terms_have_one_current_row_per_logical_target():
    with SessionLocal() as db:
        db.add_all(
            [
                models.CommercialTerms(
                    order_type="formal",
                    order_id="same-order",
                    operator="operator-1",
                ),
                models.CommercialTerms(
                    order_type="formal",
                    order_id="same-order",
                    operator="operator-2",
                ),
            ]
        )
        with pytest.raises(IntegrityError):
            db.commit()


def test_commit_ack_loss_reads_back_committed_success(mcp_client, monkeypatch):
    real_commit = SqlAlchemySession.commit
    injected = False

    def commit_then_lose_ack(session):
        nonlocal injected
        committing_success = any(
            isinstance(item, models.McpWriteRequest) and item.status == "SUCCEEDED"
            for item in session.dirty
        )
        if committing_success and not injected:
            injected = True
            real_commit(session)
            raise RuntimeError("commit acknowledgement lost")
        return real_commit(session)

    monkeypatch.setattr(SqlAlchemySession, "commit", commit_then_lose_ack)
    context = _write_context("commit-ack-loss", "customer:commit-ack-loss")

    result = _call_tool(
        mcp_client,
        "test-write-token",
        "create_customer",
        {"write_context": context, "customer_name": "提交回读客户"},
    )

    assert injected is True
    assert result["isError"] is False
    payload = json.loads(result["content"][0]["text"])
    assert payload["status"] == "SUCCEEDED"
    readback = _call_tool(
        mcp_client,
        "test-write-token",
        "get_mcp_write_request",
        {"request_id": context["request_id"]},
    )
    assert json.loads(readback["content"][0]["text"])["status"] == "SUCCEEDED"


def test_definite_commit_constraint_rejection_is_failed_not_reconciliation(mcp_client, monkeypatch):
    real_commit = SqlAlchemySession.commit
    injected = False

    def reject_success_commit(session):
        nonlocal injected
        committing_success = any(
            isinstance(item, models.McpWriteRequest) and item.status == "SUCCEEDED"
            for item in session.dirty
        )
        if committing_success and not injected:
            injected = True
            raise DataError(
                "INSERT INTO secret_table(password)",
                {"password": "must-not-leak"},
                Exception("constraint rejected"),
            )
        return real_commit(session)

    monkeypatch.setattr(SqlAlchemySession, "commit", reject_success_commit)
    context = _write_context("commit-rejected", "customer:commit-rejected")

    result = _call_tool(
        mcp_client,
        "test-write-token",
        "create_customer",
        {"write_context": context, "customer_name": "约束拒绝客户"},
    )

    assert injected is True
    assert result["isError"] is True
    assert "DATABASE_WRITE_REJECTED" in result["content"][0]["text"]
    assert "must-not-leak" not in result["content"][0]["text"]
    readback = _call_tool(
        mcp_client,
        "test-write-token",
        "get_mcp_write_request",
        {"request_id": context["request_id"]},
    )
    payload = json.loads(readback["content"][0]["text"])
    assert payload["status"] == "FAILED"
    assert payload["error_code"] == "HTTP_422"


def test_forged_approval_grant_cannot_attribute_a_write(mcp_client):
    context = _write_context("forged-approval", "customer:forged-approval")
    context["approval_grant"] = jwt.encode(
        {
            "iss": "zimu",
            "aud": "kehuzx-mcp",
            "exp": int(time.time()) + 300,
            "approval_id": "forged-approval",
            "operator_id": "forged-operator",
            "operator_name": "冒充审批人",
            "logical_target": "customer:forged-approval",
        },
        "wrong-signing-key-that-is-not-trusted",
        algorithm="HS256",
    )

    result = _call_tool(
        mcp_client,
        "test-write-token",
        "create_customer",
        {"write_context": context, "customer_name": "不应创建"},
    )

    assert result["isError"] is True
    assert "APPROVAL_GRANT_INVALID" in result["content"][0]["text"]


@pytest.mark.parametrize(
    ("claim_name", "claim_value"),
    [
        ("approval_id", "   "),
        ("operator_id", "\t"),
        ("operator_name", "  "),
        ("approval_id", "a" * 129),
        ("operator_id", "o" * 129),
        ("operator_name", "n" * 101),
    ],
)
def test_approval_identity_claims_reject_blank_or_oversized_values(
    mcp_client, claim_name, claim_value
):
    step = f"invalid-identity-{claim_name}-{len(claim_value)}"
    arguments = _sign_write_arguments(
        "create_customer",
        {
            "write_context": _write_context(step, f"customer:{step}"),
            "customer_name": "不应创建的客户",
        },
    )
    claims = jwt.get_unverified_claims(arguments["write_context"]["approval_grant"])
    claims[claim_name] = claim_value
    arguments["write_context"]["approval_grant"] = jwt.encode(
        claims,
        "test-approval-signing-key-32-bytes",
        algorithm="HS256",
    )

    result = _call_tool(mcp_client, "test-write-token", "create_customer", arguments)

    assert result["isError"] is True
    assert "APPROVAL_GRANT_INVALID" in result["content"][0]["text"]


def test_write_tools_reject_missing_business_entity_references(mcp_client):
    cases = [
        (
            "create_order_draft",
            {
                "write_context": _write_context("missing-supplier", "formal:missing-supplier"),
                "order_type": "formal",
                "name": "引用不存在供应商的订单",
                "items": [{"product_name": "牛肉", "supplier_id": "missing-supplier"}],
            },
        ),
        (
            "update_sample",
            {
                "write_context": _write_context("missing-sample", "sample:missing-sample"),
                "sample_id": "missing-sample",
                "test_result": "不会落库",
            },
        ),
        (
            "append_business_note",
            {
                "write_context": _write_context("missing-note", "formal:missing-formal"),
                "entity_type": "formal",
                "entity_id": "missing-formal",
                "content": "不会形成孤儿备注",
            },
        ),
        (
            "update_commercial_terms",
            {
                "write_context": _write_context("missing-terms", "formal:missing-formal"),
                "order_type": "formal",
                "order_id": "missing-formal",
                "payment_terms": "不会形成孤儿商务条件",
            },
        ),
        (
            "link_business_entities",
            {
                "write_context": _write_context("missing-link", "formal:missing-formal"),
                "source_type": "sample",
                "source_id": "missing-sample",
                "target_type": "formal",
                "target_id": "missing-formal",
                "relation_type": "converted_to",
            },
        ),
    ]

    for tool_name, arguments in cases:
        result = _call_tool(mcp_client, "test-write-token", tool_name, arguments)
        assert result["isError"] is True, tool_name
        assert "ENTITY_REFERENCE_INVALID" in result["content"][0]["text"], tool_name


def test_commercial_terms_reject_customer_order_mismatch(mcp_client):
    first_customer = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("terms-owner", "customer:terms-owner"),
            "customer_name": "订单所属客户",
        },
    )
    other_customer = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("terms-other", "customer:terms-other"),
            "customer_name": "不相关客户",
        },
    )
    formal = _successful_write(
        mcp_client,
        "create_order_draft",
        {
            "write_context": _write_context("terms-order", "formal:terms-order"),
            "order_type": "formal",
            "name": "商务条件归属订单",
            "customer_id": first_customer["customer_id"],
        },
    )

    result = _call_tool(
        mcp_client,
        "test-write-token",
        "update_commercial_terms",
        {
            "write_context": _write_context("terms-mismatch", f"formal:{formal['order_id']}"),
            "customer_id": other_customer["customer_id"],
            "order_type": "formal",
            "order_id": formal["order_id"],
            "payment_terms": "月结 30 天",
        },
    )

    assert result["isError"] is True
    assert "ENTITY_REFERENCE_INVALID" in result["content"][0]["text"]


def test_order_terms_use_one_identity_with_or_without_explicit_customer(mcp_client):
    customer = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("terms-canonical-customer", "customer:terms-canonical"),
            "customer_name": "商务条件统一键客户",
        },
    )
    formal = _successful_write(
        mcp_client,
        "create_order_draft",
        {
            "write_context": _write_context("terms-canonical-order", "formal:terms-canonical"),
            "order_type": "formal",
            "name": "商务条件统一键订单",
            "customer_id": customer["customer_id"],
        },
    )
    first = _successful_write(
        mcp_client,
        "update_commercial_terms",
        {
            "write_context": _write_context(
                "terms-canonical-first", f"formal:{formal['order_id']}"
            ),
            "order_type": "formal",
            "order_id": formal["order_id"],
            "payment_terms": "月结 30 天",
        },
    )
    second = _successful_write(
        mcp_client,
        "update_commercial_terms",
        {
            "write_context": _write_context(
                "terms-canonical-second", f"formal:{formal['order_id']}"
            ),
            "customer_id": customer["customer_id"],
            "order_type": "formal",
            "order_id": formal["order_id"],
            "payment_terms": "月结 45 天",
        },
    )

    assert second["term_id"] == first["term_id"]
    with SessionLocal() as db:
        terms = list(
            db.scalars(
                select(models.CommercialTerms).where(
                    models.CommercialTerms.order_type == "formal",
                    models.CommercialTerms.order_id == formal["order_id"],
                )
            )
        )
        assert len(terms) == 1
        assert terms[0].payment_terms == "月结 45 天"


def test_confirm_order_requires_the_approved_draft_version(mcp_client):
    customer = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("version-customer", "customer:version-customer"),
            "customer_name": "版本围栏客户",
        },
    )
    order = _successful_write(
        mcp_client,
        "create_order_draft",
        {
            "write_context": _write_context("version-order", "formal:version-order"),
            "order_type": "formal",
            "name": "版本围栏订单",
            "customer_id": customer["customer_id"],
            "delivery_date": "2026-09-30",
            "items": [{"product_name": "牛肉", "quantity_per_unit": 1, "unit_count": 1}],
        },
    )
    updated = _successful_write(
        mcp_client,
        "update_order_draft",
        {
            "write_context": _write_context(
                "version-update", f"formal:{order['order_id']}", order["version"]
            ),
            "order_type": "formal",
            "order_id": order["order_id"],
            "notes": "审批后发生变化",
        },
    )

    stale = _call_tool(
        mcp_client,
        "test-write-token",
        "confirm_order",
        {
            "write_context": _write_context(
                "version-stale-confirm", f"formal:{order['order_id']}", order["version"]
            ),
            "order_type": "formal",
            "order_id": order["order_id"],
        },
    )
    assert stale["isError"] is True
    assert "ORDER_VERSION_CONFLICT" in stale["content"][0]["text"]

    confirmed = _successful_write(
        mcp_client,
        "confirm_order",
        {
            "write_context": _write_context(
                "version-current-confirm",
                f"formal:{order['order_id']}",
                updated["version"],
                draft_version=7,
            ),
            "order_type": "formal",
            "order_id": order["order_id"],
        },
    )
    already_submitted = _call_tool(
        mcp_client,
        "test-write-token",
        "confirm_order",
        {
            "write_context": _write_context(
                "version-second-confirm",
                f"formal:{order['order_id']}",
                confirmed["version"],
            ),
            "order_type": "formal",
            "order_id": order["order_id"],
        },
    )
    assert already_submitted["isError"] is True
    assert "ORDER_ALREADY_SUBMITTED" in already_submitted["content"][0]["text"]

    confirmed_readback = _call_tool(
        mcp_client,
        "test-write-token",
        "get_mcp_write_request",
        {"request_id": "request-100-version-current-confirm"},
    )
    approval_versions = json.loads(confirmed_readback["content"][0]["text"])
    assert approval_versions["approval_draft_version"] == 7
    assert approval_versions["expected_target_version"] == updated["version"]


def test_rest_draft_edit_invalidates_an_older_mcp_confirmation_grant(mcp_client, client):
    customer = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("rest-fence-customer", "customer:rest-fence"),
            "customer_name": "REST 版本围栏客户",
        },
    )
    order = _successful_write(
        mcp_client,
        "create_order_draft",
        {
            "write_context": _write_context("rest-fence-order", "formal:rest-fence"),
            "order_type": "formal",
            "name": "REST 版本围栏订单",
            "customer_id": customer["customer_id"],
            "delivery_date": "2026-10-02",
            "items": [{"product_name": "牛肉", "quantity_per_unit": 1, "unit_count": 1}],
        },
    )

    edited = client.put(
        f"/api/formal-orders/{order['order_id']}",
        json={
            "name": "REST 已修改订单",
            "customer_id": customer["customer_id"],
            "delivery_date": "2026-10-02",
            "notes": "此修改必须推进 Kehuzx order.version",
            "items": [{"product_name": "牛肉", "quantity_per_unit": 1, "unit_count": 1}],
        },
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["version"] == order["version"] + 1

    stale = _call_tool(
        mcp_client,
        "test-write-token",
        "confirm_order",
        {
            "write_context": _write_context(
                "rest-fence-confirm",
                f"formal:{order['order_id']}",
                order["version"],
                draft_version=9,
            ),
            "order_type": "formal",
            "order_id": order["order_id"],
        },
    )

    assert stale["isError"] is True
    assert "ORDER_VERSION_CONFLICT" in stale["content"][0]["text"]


def test_sample_link_invalidates_an_older_mcp_confirmation_grant(mcp_client):
    customer = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("link-fence-customer", "customer:link-fence"),
            "customer_name": "来源版本围栏客户",
        },
    )
    sample = _successful_write(
        mcp_client,
        "create_sample_request",
        {
            "write_context": _write_context("link-fence-sample", "sample:link-fence"),
            "customer_id": customer["customer_id"],
            "sample_name": "来源版本围栏样品",
        },
    )
    formal = _successful_write(
        mcp_client,
        "create_order_draft",
        {
            "write_context": _write_context("link-fence-formal", "formal:link-fence"),
            "order_type": "formal",
            "name": "来源版本围栏订单",
            "customer_id": customer["customer_id"],
            "delivery_date": "2026-10-03",
            "items": [{"product_name": "牛肉", "quantity_per_unit": 1, "unit_count": 1}],
        },
    )
    linked = _successful_write(
        mcp_client,
        "link_business_entities",
        {
            "write_context": _write_context("link-fence-link", f"formal:{formal['order_id']}"),
            "source_type": "sample",
            "source_id": sample["sample_id"],
            "target_type": "formal",
            "target_id": formal["order_id"],
            "relation_type": "converted_to",
        },
    )
    assert linked["version"] == formal["version"] + 1

    stale = _call_tool(
        mcp_client,
        "test-write-token",
        "confirm_order",
        {
            "write_context": _write_context(
                "link-fence-confirm",
                f"formal:{formal['order_id']}",
                formal["version"],
            ),
            "order_type": "formal",
            "order_id": formal["order_id"],
        },
    )
    assert stale["isError"] is True
    assert "ORDER_VERSION_CONFLICT" in stale["content"][0]["text"]


def test_suspended_order_cannot_advance_through_generic_status_tool(mcp_client):
    customer = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("suspend-customer", "customer:suspend-customer"),
            "customer_name": "中止流程客户",
        },
    )
    order = _successful_write(
        mcp_client,
        "create_order_draft",
        {
            "write_context": _write_context("suspend-order", "formal:suspend-order"),
            "order_type": "formal",
            "name": "中止流程订单",
            "customer_id": customer["customer_id"],
            "delivery_date": "2026-10-01",
            "items": [{"product_name": "牛肉", "quantity_per_unit": 1, "unit_count": 1}],
        },
    )
    _successful_write(
        mcp_client,
        "confirm_order",
        {
            "write_context": _write_context(
                "suspend-confirm", f"formal:{order['order_id']}", order["version"]
            ),
            "order_type": "formal",
            "order_id": order["order_id"],
        },
    )
    with SessionLocal() as db:
        persisted = db.get(models.FormalOrder, order["order_id"])
        persisted.is_suspended = True
        persisted.status_before_suspension = persisted.workflow_status
        db.commit()

    result = _call_tool(
        mcp_client,
        "test-write-token",
        "update_business_status",
        {
            "write_context": _write_context("suspend-advance", f"formal:{order['order_id']}"),
            "entity_type": "formal",
            "entity_id": order["order_id"],
            "status": FORMAL_FLOW[1].value,
        },
    )

    assert result["isError"] is True
    assert "已中止订单不能推进流程" in result["content"][0]["text"]


def test_sample_link_rejects_cross_customer_provenance(mcp_client):
    first = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("link-first-customer", "customer:link-first"),
            "customer_name": "样品客户",
        },
    )
    second = _successful_write(
        mcp_client,
        "create_customer",
        {
            "write_context": _write_context("link-second-customer", "customer:link-second"),
            "customer_name": "正式单客户",
        },
    )
    sample = _successful_write(
        mcp_client,
        "create_sample_request",
        {
            "write_context": _write_context("link-sample", "sample:link-sample"),
            "customer_id": first["customer_id"],
            "sample_name": "跨客户样品",
        },
    )
    formal = _successful_write(
        mcp_client,
        "create_order_draft",
        {
            "write_context": _write_context("link-formal", "formal:link-formal"),
            "order_type": "formal",
            "name": "跨客户正式单",
            "customer_id": second["customer_id"],
        },
    )

    result = _call_tool(
        mcp_client,
        "test-write-token",
        "link_business_entities",
        {
            "write_context": _write_context("link-cross-customer", f"formal:{formal['order_id']}"),
            "source_type": "sample",
            "source_id": sample["sample_id"],
            "target_type": "formal",
            "target_id": formal["order_id"],
            "relation_type": "converted_to",
        },
    )

    assert result["isError"] is True
    assert "ENTITY_REFERENCE_INVALID" in result["content"][0]["text"]


def test_rotated_service_tokens_reject_the_previous_credentials():
    verifier = StaticServiceTokenVerifier(
        "new-read-token", "new-write-token", "new-followup-read-token"
    )

    assert asyncio.run(verifier.verify_token("test-read-token")) is None
    assert asyncio.run(verifier.verify_token("test-write-token")) is None
    assert asyncio.run(verifier.verify_token("new-read-token")).scopes == ["kehuzx:read"]
    assert asyncio.run(verifier.verify_token("new-followup-read-token")).scopes == [
        "kehuzx:read",
        "kehuzx:followup-read",
    ]
    assert asyncio.run(verifier.verify_token("new-write-token")).scopes == [
        "kehuzx:read",
        "kehuzx:write",
    ]
