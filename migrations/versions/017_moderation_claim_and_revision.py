"""Store ticket claims and product revisions, and upgrade pending approvals."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "017"
down_revision = "016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "products",
        sa.Column("moderation_revision", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("products", sa.Column("moderation_changed_at", sa.DateTime(timezone=True)))
    op.add_column(
        "product_moderation",
        sa.Column("kind", sa.String(10), nullable=False, server_default="CREATE"),
    )
    op.add_column(
        "product_moderation",
        sa.Column("queue_priority", sa.Integer(), nullable=False, server_default="3"),
    )
    op.add_column(
        "product_moderation",
        sa.Column("product_revision", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("product_moderation", sa.Column("claimed_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE product_moderation SET claimed_at = updated_at WHERE status = 'IN_REVIEW'")
    op.add_column("product_moderation", sa.Column("json_before", postgresql.JSONB()))
    op.add_column("product_moderation", sa.Column("json_after", postgresql.JSONB()))
    op.execute("""
        UPDATE outbox_events
        SET target_url = regexp_replace(target_url, '/api/v1/events/moderation$', '/api/v1/moderation/events'),
            payload = (payload - 'status' - 'date') || jsonb_build_object(
                'event_type', 'MODERATED',
                'occurred_at', payload->'date'
            )
        WHERE event_type = 'moderation.moderated'
          AND processed_at IS NULL
          AND target_url LIKE '%/api/v1/events/moderation'
    """)


def downgrade() -> None:
    op.execute("""
        UPDATE outbox_events
        SET target_url = regexp_replace(target_url, '/api/v1/moderation/events$', '/api/v1/events/moderation'),
            payload = jsonb_build_object(
                'idempotency_key', payload->'idempotency_key',
                'product_id', payload->'product_id',
                'status', 'MODERATED',
                'date', payload->'occurred_at'
            )
        WHERE event_type = 'moderation.moderated'
          AND processed_at IS NULL
          AND target_url LIKE '%/api/v1/moderation/events'
    """)
    for column in (
        "json_after",
        "json_before",
        "claimed_at",
        "product_revision",
        "queue_priority",
        "kind",
    ):
        op.drop_column("product_moderation", column)
    op.drop_column("products", "moderation_changed_at")
    op.drop_column("products", "moderation_revision")
