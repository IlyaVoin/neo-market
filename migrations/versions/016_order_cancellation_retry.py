"""Store cancellation reasons and durable retry scheduling."""

import sqlalchemy as sa
from alembic import op

revision = "016"
down_revision = "015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("cancel_reason", sa.String(500)))
    op.add_column(
        "orders",
        sa.Column("cancel_retry_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("orders", sa.Column("cancel_retry_at", sa.DateTime(timezone=True)))
    op.create_index("ix_orders_cancel_retry", "orders", ["status", "cancel_retry_at"])


def downgrade() -> None:
    op.drop_index("ix_orders_cancel_retry", table_name="orders")
    op.drop_column("orders", "cancel_retry_at")
    op.drop_column("orders", "cancel_retry_attempts")
    op.drop_column("orders", "cancel_reason")
