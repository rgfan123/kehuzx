import hashlib
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models
from app.config import settings
from app.database import SessionLocal


class McpWriteContext(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=128)
    request_id: str = Field(min_length=8, max_length=128)
    approval_id: str = Field(min_length=3, max_length=128)
    operator_id: str = Field(min_length=3, max_length=128)
    operator_name: str = Field(min_length=1, max_length=100)
    logical_target: str = Field(min_length=3, max_length=200)


def _payload_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _envelope(request: models.McpWriteRequest) -> dict[str, Any]:
    return {
        "status": request.status,
        "request_id": request.request_id,
        "idempotency_key": request.idempotency_key,
        "result": request.result_json,
        "error_code": request.error_code,
        "error_message": request.error_message,
    }


def execute_write(
    operation: str,
    context: McpWriteContext,
    payload: dict[str, Any],
    action: Callable[[Session], dict[str, Any]],
) -> dict[str, Any]:
    access_token = get_access_token()
    if access_token is None or "kehuzx:write" not in access_token.scopes:
        raise ToolError("当前服务身份无 Kehuzx 写权限")

    payload_hash = _payload_hash(payload)
    with SessionLocal() as db:
        request_id_owner = db.scalar(select(models.McpWriteRequest).where(
            models.McpWriteRequest.request_id == context.request_id,
        ))
        if request_id_owner is not None and (
            request_id_owner.operation != operation
            or request_id_owner.idempotency_key != context.idempotency_key
        ):
            raise ToolError(
                "REQUEST_ID_CONFLICT: request_id 已属于另一个写操作或幂等键"
            )
        existing = db.scalar(select(models.McpWriteRequest).where(
            models.McpWriteRequest.operation == operation,
            models.McpWriteRequest.idempotency_key == context.idempotency_key,
        ))
        if existing is not None:
            if (
                existing.payload_hash != payload_hash
                or existing.logical_target != context.logical_target
            ):
                raise ToolError(
                    "IDEMPOTENCY_CONFLICT: 同一幂等键对应了不同 payload 或逻辑目标"
                )
            if existing.status == "SUCCEEDED":
                return _envelope(existing)
            if existing.status == "IN_PROGRESS":
                stale_before = datetime.utcnow() - timedelta(
                    seconds=settings.mcp_write_in_progress_timeout_seconds
                )
                if existing.updated_at <= stale_before:
                    existing.status = "RECONCILIATION_REQUIRED"
                    existing.error_code = "STALE_IN_PROGRESS"
                    existing.error_message = "写请求可能已提交，必须先按请求或实体回读"
                    db.commit()
                return _envelope(existing)
            if existing.status == "RECONCILIATION_REQUIRED":
                return _envelope(existing)
            existing.status = "IN_PROGRESS"
            existing.error_code = None
            existing.error_message = None
            db.commit()
            request_id = existing.id
        else:
            request = models.McpWriteRequest(
                operation=operation,
                idempotency_key=context.idempotency_key,
                logical_target=context.logical_target,
                payload_hash=payload_hash,
                request_id=context.request_id,
                approval_id=context.approval_id,
                operator_id=context.operator_id,
                operator_name=context.operator_name,
                client_id=access_token.client_id,
                status="IN_PROGRESS",
            )
            db.add(request)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                return execute_write(operation, context, payload, action)
            request_id = request.id

    try:
        with SessionLocal() as db:
            request = db.get(models.McpWriteRequest, request_id)
            result = action(db)
            request.status = "SUCCEEDED"
            request.result_json = result
            request.error_code = None
            request.error_message = None
            db.commit()
            return _envelope(request)
    except Exception as exc:
        if isinstance(exc, HTTPException):
            error_code = f"HTTP_{exc.status_code}"
            error_message = str(exc.detail)
        else:
            error_code = type(exc).__name__
            error_message = "写请求在提交前失败，可在修复输入后安全重试"
        with SessionLocal() as db:
            request = db.get(models.McpWriteRequest, request_id)
            if request is not None:
                request.status = "FAILED_RETRYABLE"
                request.error_code = error_code
                request.error_message = error_message
                db.commit()
        raise


def get_write_request(request_id: str) -> dict[str, Any]:
    with SessionLocal() as db:
        request = db.scalar(select(models.McpWriteRequest).where(
            models.McpWriteRequest.request_id == request_id,
        ))
        if request is None:
            raise ToolError("MCP_WRITE_REQUEST_NOT_FOUND: 写请求不存在")
        return {
            "operation": request.operation,
            "idempotency_key": request.idempotency_key,
            "logical_target": request.logical_target,
            "payload_hash": request.payload_hash,
            "request_id": request.request_id,
            "approval_id": request.approval_id,
            "operator_id": request.operator_id,
            "operator_name": request.operator_name,
            "client_id": request.client_id,
            "status": request.status,
            "result": request.result_json,
            "error_code": request.error_code,
            "error_message": request.error_message,
            "created_at": request.created_at.isoformat(),
            "updated_at": request.updated_at.isoformat(),
        }
