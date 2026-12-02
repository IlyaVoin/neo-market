"""Store SKU article and images and allow an unknown cost price."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "011"
down_revision = "010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("skus", sa.Column("article", sa.Text(), nullable=True))
    op.add_column(
        "skus",
        sa.Column("images", postgresql.JSONB(), server_default=sa.text("'[]'"), nullable=False),
    )
    op.execute("""
        UPDATE skus
        SET images = jsonb_build_array(jsonb_build_object('id', id, 'url', image, 'ordering', 0))
        WHERE image <> ''
    """)
    op.alter_column("skus", "cost_price", existing_type=sa.Integer(), nullable=True)
    op.alter_column("skus", "image", existing_type=sa.String(1000), type_=sa.Text())
    op.alter_column("sku_characteristics", "name", existing_type=sa.String(255), type_=sa.Text())


def downgrade() -> None:
    op.execute("UPDATE skus SET cost_price = 0 WHERE cost_price IS NULL")
    op.alter_column("skus", "cost_price", existing_type=sa.Integer(), nullable=False)
    op.alter_column("sku_characteristics", "name", existing_type=sa.Text(), type_=sa.String(255))
    op.alter_column("skus", "image", existing_type=sa.Text(), type_=sa.String(1000))
    op.drop_column("skus", "images")
    op.drop_column("skus", "article")
