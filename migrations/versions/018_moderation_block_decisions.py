"""Keep all ticket reasons and upgrade pending blocking events for B2B."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "018"
down_revision = "017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "product_moderation",
        sa.Column("blocking_reason_ids", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
    op.execute("""
        UPDATE product_moderation
        SET blocking_reason_ids = jsonb_build_array(blocking_reason_id)
        WHERE blocking_reason_id IS NOT NULL
    """)
    op.execute("""
        UPDATE outbox_events AS event
        SET target_url = regexp_replace(
                event.target_url, '/api/v1/events/moderation$', '/api/v1/moderation/events'
            ),
            payload = jsonb_build_object(
                'idempotency_key', event.payload->'idempotency_key',
                'product_id', event.payload->'product_id',
                'event_type', 'BLOCKED',
                'hard_block', event.payload->'hard_block',
                'blocking_reason_id', event.payload->'blocking_reason'->'id',
                'moderator_comment', event.payload->'blocking_reason'->'comment',
                'occurred_at', event.payload->'date',
                'field_reports', COALESCE((
                    SELECT jsonb_agg(report || jsonb_build_object(
                        'comment', COALESCE(report->>'comment', '')
                    ) ORDER BY position)
                    FROM jsonb_array_elements(event.payload->'field_reports')
                        WITH ORDINALITY AS reports(report, position)
                ), '[]'::jsonb)
            )
        WHERE event.event_type = 'moderation.blocked'
          AND event.processed_at IS NULL
          AND event.target_url LIKE '%/api/v1/events/moderation'
    """)


def downgrade() -> None:
    op.execute("""
        UPDATE outbox_events AS event
        SET target_url = regexp_replace(
                event.target_url, '/api/v1/moderation/events$', '/api/v1/events/moderation'
            ),
            payload = jsonb_build_object(
                'idempotency_key', event.payload->'idempotency_key',
                'product_id', event.payload->'product_id',
                'status', 'BLOCKED',
                'hard_block', event.payload->'hard_block',
                'blocking_reason', jsonb_build_object(
                    'id', event.payload->'blocking_reason_id',
                    'title', reason.title,
                    'comment', event.payload->'moderator_comment'
                ),
                'date', event.payload->'occurred_at',
                'field_reports', event.payload->'field_reports'
            )
        FROM product_blocking_reasons AS reason
        WHERE event.event_type = 'moderation.blocked'
          AND event.processed_at IS NULL
          AND event.target_url LIKE '%/api/v1/moderation/events'
          AND reason.id::text = event.payload->>'blocking_reason_id'
    """)
    op.drop_column("product_moderation", "blocking_reason_ids")
