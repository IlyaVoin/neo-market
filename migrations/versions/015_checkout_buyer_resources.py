"""Store buyer delivery options and immutable checkout snapshots."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "015"
down_revision = "014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("buyer_addresses", "buyer_payment_methods"):
        op.create_table(
            table,
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("buyer_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("details", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index(f"ix_{table}_buyer_id", table, ["buyer_id"])
    op.add_column("orders", sa.Column("address_snapshot", sa.JSON()))
    op.add_column("orders", sa.Column("payment_method_snapshot", sa.JSON()))
    op.add_column("orders", sa.Column("comment", sa.Text()))


def downgrade() -> None:
    op.drop_column("orders", "comment")
    op.drop_column("orders", "payment_method_snapshot")
    op.drop_column("orders", "address_snapshot")
    for table in ("buyer_payment_methods", "buyer_addresses"):
        op.drop_index(f"ix_{table}_buyer_id", table_name=table)
        op.drop_table(table)
