import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from fastapi import HTTPException
from jose import JWTError, jwt
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, update
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session

from app import models
from app.config import settings
from app.database import SessionLocal


class McpWriteContext(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=128)
    request_id: str = Field(min_length=8, max_length=128)
    logical_target: str = Field(min_length=3, max_length=200)
    approval_grant: str = Field(min_length=32)


class VerifiedApproval(BaseModel):
    approval_id: str = Field(min_length=1, max_length=128)
    operator_id: str = Field(min_length=1, max_length=128)
    operator_name: str = Field(min_length=1, max_length=100)
    logical_target: str = Field(min_length=3, max_length=200)
    operation: str = Field(min_length=1, max_length=100)
    payload_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    draft_version: int = Field(ge=1)
    target_version: int | None = Field(default=None, ge=1)
    request_id: str = Field(min_length=8, max_length=128)
    idempotency_key: str = Field(min_length=8, max_length=128)
    exp: int

    @field_validator("approval_id", "operator_id", "operator_name")
    @classmethod
    def validate_identity(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("approval identity must not be blank")
        return trimmed


class WriteRequestStatus(StrEnum):
    IN_PROGRESS = "IN_PROGRESS"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"


WriteAction = Callable[[Session, VerifiedApproval], dict[str, Any]]


@dataclass(frozen=True)
class WriteClaim:
    request_id: str | None = None
    response: dict[str, Any] | None = None


def verify_approval_grant(
    context: McpWriteContext,
    operation: str,
    payload_hash: str,
) -> VerifiedApproval:
    signing_key = settings.mcp_approval_signing_key
    if not signing_key:
        raise ToolError("APPROVAL_GRANT_INVALID: 未配置 Approval grant 验签密钥")
    try:
        claims = jwt.decode(
            context.approval_grant,
            signing_key,
            algorithms=["HS256"],
            audience="kehuzx-mcp",
            issuer="zimu",
        )
        approval = VerifiedApproval.model_validate(claims)
    except (JWTError, ValueError) as exc:
        raise ToolError("APPROVAL_GRANT_INVALID: Approval grant 无效或已过期") from exc
    if approval.logical_target != context.logical_target:
        raise ToolError("APPROVAL_GRANT_INVALID: Approval grant 与逻辑目标不一致")
    if (
        approval.operation != operation
        or approval.payload_hash != payload_hash
        or approval.request_id != context.request_id
        or approval.idempotency_key != context.idempotency_key
    ):
        raise ToolError("APPROVAL_GRANT_INVALID: Approval grant 与操作或 payload 不一致")
    return approval


def _payload_hash(payload: dict[str, Any]) -> str:
    def normalize(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items() if item is not None}
        if isinstance(value, list):
            return [normalize(item) for item in value]
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value

    normalized = normalize(payload)
    canonical = json.dumps(
        normalized,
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


def _require_writer() -> str:
    access_token = get_access_token()
    if access_token is None or "kehuzx:write" not in access_token.scopes:
        raise ToolError("当前服务身份无 Kehuzx 写权限")
    return access_token.client_id


def _validate_existing(
    request: models.McpWriteRequest,
    context: McpWriteContext,
    payload_hash: str,
) -> None:
    if request.payload_hash != payload_hash or request.logical_target != context.logical_target:
        raise ToolError("IDEMPOTENCY_CONFLICT: 同一幂等键对应了不同 payload 或逻辑目标")


def _handle_existing(
    db: Session,
    request: models.McpWriteRequest,
    context: McpWriteContext,
    payload_hash: str,
) -> WriteClaim:
    _validate_existing(request, context, payload_hash)
    terminal = {
        WriteRequestStatus.SUCCEEDED,
        WriteRequestStatus.FAILED,
        WriteRequestStatus.RECONCILIATION_REQUIRED,
    }
    if request.status in terminal:
        return WriteClaim(response=_envelope(request))
    if request.status == WriteRequestStatus.IN_PROGRESS:
        stale_before = datetime.utcnow() - timedelta(
            seconds=settings.mcp_write_in_progress_timeout_seconds
        )
        if request.updated_at <= stale_before:
            reconciled = db.scalar(
                update(models.McpWriteRequest)
                .where(
                    models.McpWriteRequest.id == request.id,
                    models.McpWriteRequest.status == WriteRequestStatus.IN_PROGRESS,
                    models.McpWriteRequest.updated_at <= stale_before,
                )
                .values(
                    status=WriteRequestStatus.RECONCILIATION_REQUIRED,
                    error_code="STALE_IN_PROGRESS",
                    error_message="写请求可能已提交，必须先按请求或实体回读",
                )
                .returning(models.McpWriteRequest.id)
            )
            if reconciled is None:
                db.rollback()
                db.expire_all()
                return WriteClaim(
                    response=_envelope(db.get(models.McpWriteRequest, request.id))
                )
            db.commit()
            db.expire_all()
            request = db.get(models.McpWriteRequest, request.id)
        return WriteClaim(response=_envelope(request))
    claimed = db.scalar(
        update(models.McpWriteRequest)
        .where(
            models.McpWriteRequest.id == request.id,
            models.McpWriteRequest.status == WriteRequestStatus.FAILED_RETRYABLE,
        )
        .values(
            status=WriteRequestStatus.IN_PROGRESS,
            error_code=None,
            error_message=None,
        )
        .returning(models.McpWriteRequest.id)
    )
    if claimed is None:
        db.rollback()
        return WriteClaim(response=_envelope(db.get(models.McpWriteRequest, request.id)))
    db.commit()
    return WriteClaim(request_id=claimed)


def _validate_existing_identity(
    request: models.McpWriteRequest,
    approval: VerifiedApproval,
    client_id: str,
) -> None:
    if (
        request.request_id != approval.request_id
        or request.approval_id != approval.approval_id
        or request.approval_draft_version != approval.draft_version
        or request.expected_target_version != approval.target_version
        or request.operator_id != approval.operator_id
        or request.operator_name != approval.operator_name
        or request.client_id != client_id
    ):
        raise ToolError("APPROVAL_CONTEXT_CONFLICT: 重放身份与首次请求不一致")


def _acquire_write(
    operation: str,
    context: McpWriteContext,
    payload_hash: str,
    approval: VerifiedApproval,
    client_id: str,
    external_entity: tuple[str, str] | None,
) -> WriteClaim:
    with SessionLocal() as db:
        owner = db.scalar(
            select(models.McpWriteRequest).where(
                models.McpWriteRequest.request_id == context.request_id,
            )
        )
        if owner is not None and (
            owner.operation != operation or owner.idempotency_key != context.idempotency_key
        ):
            raise ToolError("REQUEST_ID_CONFLICT: request_id 已属于另一个写操作或幂等键")
        existing = db.scalar(
            select(models.McpWriteRequest).where(
                models.McpWriteRequest.operation == operation,
                models.McpWriteRequest.idempotency_key == context.idempotency_key,
            )
        )
        if existing is not None:
            _validate_existing_identity(existing, approval, client_id)
            return _handle_existing(db, existing, context, payload_hash)
        request = models.McpWriteRequest(
            operation=operation,
            idempotency_key=context.idempotency_key,
            logical_target=context.logical_target,
            payload_hash=payload_hash,
            request_id=context.request_id,
            approval_id=approval.approval_id,
            approval_draft_version=approval.draft_version,
            expected_target_version=approval.target_version,
            operator_id=approval.operator_id,
            operator_name=approval.operator_name,
            client_id=client_id,
            status=WriteRequestStatus.IN_PROGRESS,
            external_entity_type=external_entity[0] if external_entity else None,
            external_entity_id=external_entity[1] if external_entity else None,
        )
        db.add(request)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return _acquire_write(
                operation,
                context,
                payload_hash,
                approval,
                client_id,
                external_entity,
            )
        return WriteClaim(request_id=request.id)


def _external_entity(result: dict[str, Any], logical_target: str) -> tuple[str | None, str | None]:
    target_type, separator, target_id = logical_target.partition(":")
    if separator and target_id in {
        str(value) for key, value in result.items() if key.endswith("_id") and value is not None
    }:
        return target_type, target_id
    if result.get("entity_type") is not None and result.get("entity_id") is not None:
        return str(result["entity_type"]), str(result["entity_id"])
    if result.get("target_type") is not None and result.get("target_id") is not None:
        return str(result["target_type"]), str(result["target_id"])
    candidates = (
        ("customer", "customer_id"),
        ("sample", "sample_id"),
        (str(result.get("type") or "order"), "order_id"),
        ("commercial_terms", "term_id"),
        ("business_note", "note_id"),
    )
    for entity_type, key in candidates:
        if result.get(key) is not None:
            return entity_type, str(result[key])
    return None, None


def _mark_failure(request_id: str, status: WriteRequestStatus, exc: Exception) -> bool:
    if isinstance(exc, HTTPException):
        error_code = f"HTTP_{exc.status_code}"
        error_message = str(exc.detail)
    else:
        error_code = type(exc).__name__
        error_message = "写请求在提交前失败，可安全重试"
    with SessionLocal() as db:
        result = db.execute(
            update(models.McpWriteRequest)
            .where(
                models.McpWriteRequest.id == request_id,
                models.McpWriteRequest.status == WriteRequestStatus.IN_PROGRESS,
            )
            .values(
                status=status,
                error_code=error_code,
                error_message=error_message,
            )
        )
        db.commit()
        return result.rowcount == 1


def _recover_failure(
    db: Session,
    request_id: str,
    status: WriteRequestStatus,
    exc: Exception,
) -> bool:
    try:
        db.rollback()
    except Exception:
        pass
    try:
        return _mark_failure(request_id, status, exc)
    except Exception:
        return False


def _resolve_commit_uncertainty(request_id: str) -> dict[str, Any]:
    try:
        with SessionLocal() as db:
            request = db.get(models.McpWriteRequest, request_id)
            if request is not None and request.status == WriteRequestStatus.SUCCEEDED:
                return _envelope(request)
            if request is not None:
                request.status = WriteRequestStatus.RECONCILIATION_REQUIRED
                request.error_code = "COMMIT_OUTCOME_UNKNOWN"
                request.error_message = "提交结果不确定，必须先按请求或实体回读"
                db.commit()
                return _envelope(request)
    except Exception as exc:
        raise ToolError("COMMIT_OUTCOME_UNKNOWN: 提交与回读均失败，禁止重放") from exc
    raise ToolError("COMMIT_OUTCOME_UNKNOWN: 写请求记录丢失，禁止重放")


def _perform_write(
    request_id: str,
    approval: VerifiedApproval,
    action: WriteAction,
    logical_target: str,
) -> dict[str, Any]:
    with SessionLocal() as db:
        request = db.get(models.McpWriteRequest, request_id)
        try:
            result = action(db, approval)
        except HTTPException as exc:
            if not _recover_failure(db, request_id, WriteRequestStatus.FAILED, exc):
                raise ToolError(
                    f"WRITE_RECOVERY_UNCERTAIN: 按 request_id={approval.request_id} 对账"
                ) from exc
            raise
        except Exception as exc:
            if not _recover_failure(db, request_id, WriteRequestStatus.FAILED_RETRYABLE, exc):
                raise ToolError(
                    f"WRITE_RECOVERY_UNCERTAIN: 按 request_id={approval.request_id} 对账"
                ) from exc
            raise ToolError(
                f"WRITE_FAILED_RETRYABLE: 技术故障，可按 request_id={approval.request_id} 重试"
            ) from exc
        request.status = WriteRequestStatus.SUCCEEDED
        request.result_json = result
        request.external_entity_type, request.external_entity_id = _external_entity(
            result, logical_target
        )
        request.error_code = None
        request.error_message = None
        try:
            db.commit()
        except IntegrityError as exc:
            rejection = HTTPException(409, "DATABASE_CONFLICT_RETRYABLE: 数据库冲突已明确回滚")
            if not _recover_failure(
                db, request_id, WriteRequestStatus.FAILED_RETRYABLE, rejection
            ):
                raise ToolError(
                    f"WRITE_RECOVERY_UNCERTAIN: 按 request_id={approval.request_id} 对账"
                ) from exc
            raise ToolError("DATABASE_CONFLICT_RETRYABLE: 数据库冲突已明确回滚") from exc
        except DataError as exc:
            rejection = HTTPException(422, "DATABASE_WRITE_REJECTED: 数据库明确拒绝写入")
            if not _recover_failure(db, request_id, WriteRequestStatus.FAILED, rejection):
                raise ToolError(
                    f"WRITE_RECOVERY_UNCERTAIN: 按 request_id={approval.request_id} 对账"
                ) from exc
            raise ToolError("DATABASE_WRITE_REJECTED: 数据库明确拒绝写入") from exc
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            return _resolve_commit_uncertainty(request_id)
        return _envelope(request)


def execute_write(
    operation: str,
    context: McpWriteContext,
    payload: dict[str, Any],
    action: WriteAction,
    *,
    expected_target: str | None = None,
    target_prefix: str | None = None,
) -> dict[str, Any]:
    client_id = _require_writer()
    payload_hash = _payload_hash(payload)
    approval = verify_approval_grant(context, operation, payload_hash)
    if operation in {"update_order_draft", "confirm_order"} and approval.target_version is None:
        raise ToolError("APPROVAL_GRANT_INVALID: 订单写入必须绑定 target_version")
    if expected_target is not None and context.logical_target != expected_target:
        raise ToolError("APPROVAL_GRANT_INVALID: logical target 与工具参数不一致")
    if target_prefix is not None and not context.logical_target.startswith(target_prefix):
        raise ToolError("APPROVAL_GRANT_INVALID: logical target 类型与工具不一致")
    claim = _acquire_write(
        operation,
        context,
        payload_hash,
        approval,
        client_id,
        tuple(expected_target.split(":", 1)) if expected_target else None,
    )
    if claim.response is not None:
        return claim.response
    return _perform_write(claim.request_id, approval, action, context.logical_target)


def get_write_request(
    request_id: str | None = None,
    external_entity_type: str | None = None,
    external_entity_id: str | None = None,
) -> dict[str, Any]:
    if not request_id and not (external_entity_type and external_entity_id):
        raise ToolError("MCP_WRITE_REQUEST_LOOKUP_INVALID: 请提供 request_id 或实体类型与 ID")
    with SessionLocal() as db:
        query = select(models.McpWriteRequest)
        if request_id:
            query = query.where(models.McpWriteRequest.request_id == request_id)
        else:
            query = query.where(
                models.McpWriteRequest.external_entity_type == external_entity_type,
                models.McpWriteRequest.external_entity_id == external_entity_id,
            ).order_by(models.McpWriteRequest.created_at.desc())
        request = db.scalar(query)
        if request is None:
            raise ToolError("MCP_WRITE_REQUEST_NOT_FOUND: 写请求不存在")
        return {
            "operation": request.operation,
            "idempotency_key": request.idempotency_key,
            "logical_target": request.logical_target,
            "payload_hash": request.payload_hash,
            "request_id": request.request_id,
            "approval_id": request.approval_id,
            "approval_draft_version": request.approval_draft_version,
            "expected_target_version": request.expected_target_version,
            "operator_id": request.operator_id,
            "operator_name": request.operator_name,
            "client_id": request.client_id,
            "status": request.status,
            "result": request.result_json,
            "external_entity_type": request.external_entity_type,
            "external_entity_id": request.external_entity_id,
            "error_code": request.error_code,
            "error_message": request.error_message,
            "created_at": request.created_at.isoformat(),
            "updated_at": request.updated_at.isoformat(),
        }
