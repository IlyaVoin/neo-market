"""Allow product slugs of any length as specified by OpenAPI."""

import sqlalchemy as sa
from alembic import op

revision = "010"
down_revision = "009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "products", "slug", existing_type=sa.String(255), type_=sa.Text(), existing_nullable=True
    )


def downgrade() -> None:
    op.alter_column(
        "products", "slug", existing_type=sa.Text(), type_=sa.String(255), existing_nullable=True
    )
