"""Change cut length/width/thickness from Numeric to String (support ranges like "6-8").

Revision ID: 0003
Revises: 0002
Create Date: 2026-08-24
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

# ProductFieldsMixin appears in these four tables.
TABLES = ["customer_demands", "sample_templates", "sample_order_items", "formal_order_items"]
FIELDS = ["cut_length", "cut_width", "cut_thickness"]


def upgrade() -> None:
    for table in TABLES:
        # Convert numeric values to their text representation first, then swap type.
        for field in FIELDS:
            op.execute(
                f"UPDATE {table} SET {field} = CAST({field} AS TEXT) "
                f"WHERE {field} IS NOT NULL AND {field} != ''"
            )
        with op.batch_alter_table(table) as batch:
            for field in FIELDS:
                batch.alter_column(
                    field,
                    existing_type=sa.Numeric(12, 3),
                    type_=sa.String(50),
                    existing_nullable=True,
                )


def downgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            for field in FIELDS:
                batch.alter_column(
                    field,
                    existing_type=sa.String(50),
                    type_=sa.Numeric(12, 3),
                    existing_nullable=True,
                )
        for field in FIELDS:
            op.execute(
                f"UPDATE {table} SET {field} = CAST({field} AS REAL) "
                f"WHERE {field} IS NOT NULL AND {field} != ''"
            )
