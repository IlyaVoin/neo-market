"""Add buyer credentials and retain cart positions when a SKU disappears."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "014"
down_revision = "013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "buyers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("email", sa.String(254), unique=True, nullable=False),
        sa.Column("first_name", sa.String(100), nullable=False),
        sa.Column("last_name", sa.String(100), nullable=True),
        sa.Column("phone", sa.String(16), nullable=True),
        sa.Column("password_salt", sa.LargeBinary(16), nullable=False),
        sa.Column("password_digest", sa.LargeBinary(64), nullable=False),
    )
    op.add_column("cart_items", sa.Column("product_id", postgresql.UUID(as_uuid=True)))
    op.execute("""
        UPDATE cart_items
        SET product_id = skus.product_id
        FROM skus
        WHERE cart_items.sku_id = skus.id
    """)
    op.alter_column("cart_items", "product_id", nullable=False)
    op.drop_constraint("cart_items_sku_id_fkey", "cart_items", type_="foreignkey")


def downgrade() -> None:
    op.execute(
        "DELETE FROM cart_items WHERE NOT EXISTS (SELECT 1 FROM skus WHERE skus.id = cart_items.sku_id)"
    )
    op.create_foreign_key(
        "cart_items_sku_id_fkey", "cart_items", "skus", ["sku_id"], ["id"], ondelete="CASCADE"
    )
    op.drop_column("cart_items", "product_id")
    op.drop_table("buyers")
