"""Add fields and tables to support MCP write tools.

- customers.source
- customer_demands.status
- sample_order_items.sku / formal_order_items.sku
- business_notes table
- commercial_terms table

Revision ID: 0004
Revises: 0003
Create Date: 2026-08-25
"""

import sqlalchemy as sa

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # 1. customers.source
    customer_columns = {column["name"] for column in inspector.get_columns("customers")}
    if "source" not in customer_columns:
        with op.batch_alter_table("customers") as batch:
            batch.add_column(sa.Column("source", sa.String(50), nullable=True))

    # 2. customer_demands.status
    demand_columns = {
        column["name"] for column in inspector.get_columns("customer_demands")
    }
    if "status" not in demand_columns:
        with op.batch_alter_table("customer_demands") as batch:
            batch.add_column(sa.Column("status", sa.String(50), nullable=True))

    # 3. order item SKU (sample + formal)
    for table in ("sample_order_items", "formal_order_items"):
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "sku" not in columns:
            with op.batch_alter_table(table) as batch:
                batch.add_column(sa.Column("sku", sa.String(100), nullable=True))

    # 4. business_notes
    tables = set(inspector.get_table_names())
    if "business_notes" not in tables:
        op.create_table(
            "business_notes",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("entity_type", sa.String(30), nullable=False),
            sa.Column("entity_id", sa.String(36), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("source", sa.String(100), nullable=True),
            sa.Column("occurred_at", sa.DateTime(), nullable=True),
            sa.Column("operator", sa.String(100), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_business_notes_entity_type", "business_notes", ["entity_type"])
        op.create_index("ix_business_notes_entity_id", "business_notes", ["entity_id"])
        op.create_index("ix_business_notes_created_at", "business_notes", ["created_at"])

    # 5. commercial_terms
    if "commercial_terms" not in tables:
        op.create_table(
            "commercial_terms",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("customer_id", sa.String(36), nullable=True),
            sa.Column("order_type", sa.String(20), nullable=True),
            sa.Column("order_id", sa.String(36), nullable=True),
            sa.Column("payment_terms", sa.String(200), nullable=True),
            sa.Column("reconciliation_date", sa.String(50), nullable=True),
            sa.Column("payment_date", sa.String(50), nullable=True),
            sa.Column("credit_days", sa.String(50), nullable=True),
            sa.Column("invoice_requirement", sa.Text(), nullable=True),
            sa.Column("moq", sa.String(100), nullable=True),
            sa.Column("quoted_price", sa.String(100), nullable=True),
            sa.Column("target_price", sa.String(100), nullable=True),
            sa.Column("remark", sa.Text(), nullable=True),
            sa.Column("operator", sa.String(100), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_commercial_terms_customer_id", "commercial_terms", ["customer_id"])
        op.create_index("ix_commercial_terms_order_id", "commercial_terms", ["order_id"])
        op.create_index("ix_commercial_terms_created_at", "commercial_terms", ["created_at"])


def downgrade() -> None:
    op.drop_table("commercial_terms")
    op.drop_table("business_notes")

    for table in ("sample_order_items", "formal_order_items"):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("sku")
    with op.batch_alter_table("customer_demands") as batch:
        batch.drop_column("status")
    with op.batch_alter_table("customers") as batch:
        batch.drop_column("source")
