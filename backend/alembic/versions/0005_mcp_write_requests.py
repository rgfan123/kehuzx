"""Persist authenticated MCP write requests and their idempotent results.

Revision ID: 0005
Revises: 0004
Create Date: 2026-08-26
"""

import sqlalchemy as sa

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = inspector.get_table_names()
    if "commercial_terms" in tables:
        duplicate_order = bind.execute(sa.text("""
            SELECT order_type, order_id, count(*) AS duplicate_count
            FROM commercial_terms
            WHERE order_id IS NOT NULL
            GROUP BY order_type, order_id
            HAVING count(*) > 1
            LIMIT 1
        """)).mappings().first()
        if duplicate_order is not None:
            raise RuntimeError(
                "commercial_terms has duplicate order-scoped rows; "
                "reconcile them before upgrading to 0005"
            )
        duplicate_customer = bind.execute(sa.text("""
            SELECT customer_id, count(*) AS duplicate_count
            FROM commercial_terms
            WHERE order_id IS NULL AND customer_id IS NOT NULL
            GROUP BY customer_id
            HAVING count(*) > 1
            LIMIT 1
        """)).mappings().first()
        if duplicate_customer is not None:
            raise RuntimeError(
                "commercial_terms has duplicate customer-default rows; "
                "reconcile them before upgrading to 0005"
            )
        indexes = {index["name"] for index in inspector.get_indexes("commercial_terms")}
        if "uq_commercial_terms_order" not in indexes:
            op.create_index(
                "uq_commercial_terms_order",
                "commercial_terms",
                ["order_type", "order_id"],
                unique=True,
                sqlite_where=sa.text("order_id IS NOT NULL"),
                postgresql_where=sa.text("order_id IS NOT NULL"),
            )
        if "uq_commercial_terms_customer_default" not in indexes:
            op.create_index(
                "uq_commercial_terms_customer_default",
                "commercial_terms",
                ["customer_id"],
                unique=True,
                sqlite_where=sa.text("order_id IS NULL AND customer_id IS NOT NULL"),
                postgresql_where=sa.text("order_id IS NULL AND customer_id IS NOT NULL"),
            )
    if "mcp_write_requests" in tables:
        return
    op.create_table(
        "mcp_write_requests",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("operation", sa.String(100), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("logical_target", sa.String(200), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("request_id", sa.String(128), nullable=False),
        sa.Column("approval_id", sa.String(128), nullable=False),
        sa.Column("approval_draft_version", sa.Integer(), nullable=False),
        sa.Column("expected_target_version", sa.Integer(), nullable=True),
        sa.Column("operator_id", sa.String(128), nullable=False),
        sa.Column("operator_name", sa.String(100), nullable=False),
        sa.Column("client_id", sa.String(100), nullable=False),
        sa.Column("status", sa.String(40), nullable=False),
        sa.Column("result_json", sa.JSON(), nullable=True),
        sa.Column("external_entity_type", sa.String(40), nullable=True),
        sa.Column("external_entity_id", sa.String(128), nullable=True),
        sa.Column("error_code", sa.String(100), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("operation", "idempotency_key", name="uq_mcp_write_operation_key"),
        sa.UniqueConstraint("request_id", name="uq_mcp_write_request_id"),
    )
    op.create_index("ix_mcp_write_requests_operation", "mcp_write_requests", ["operation"])
    op.create_index(
        "ix_mcp_write_requests_logical_target",
        "mcp_write_requests",
        ["logical_target"],
    )
    op.create_index("ix_mcp_write_requests_request_id", "mcp_write_requests", ["request_id"])
    op.create_index("ix_mcp_write_requests_approval_id", "mcp_write_requests", ["approval_id"])
    op.create_index("ix_mcp_write_requests_operator_id", "mcp_write_requests", ["operator_id"])
    op.create_index("ix_mcp_write_requests_status", "mcp_write_requests", ["status"])
    op.create_index(
        "ix_mcp_write_requests_external_entity_type",
        "mcp_write_requests",
        ["external_entity_type"],
    )
    op.create_index(
        "ix_mcp_write_requests_external_entity_id",
        "mcp_write_requests",
        ["external_entity_id"],
    )
    op.create_index("ix_mcp_write_requests_created_at", "mcp_write_requests", ["created_at"])


def downgrade() -> None:
    op.drop_table("mcp_write_requests")
    indexes = {
        index["name"]
        for index in sa.inspect(op.get_bind()).get_indexes("commercial_terms")
    }
    if "uq_commercial_terms_customer_default" in indexes:
        op.drop_index("uq_commercial_terms_customer_default", table_name="commercial_terms")
    if "uq_commercial_terms_order" in indexes:
        op.drop_index("uq_commercial_terms_order", table_name="commercial_terms")
