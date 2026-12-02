"""Update pending product blocking events to the B2C receiver contract."""

from alembic import op

revision = "013"
down_revision = "012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE outbox_events
        SET target_url = regexp_replace(target_url, '/api/v1/events/product$', '/api/v1/b2b/events'),
            payload = jsonb_build_object(
                'event_type', 'PRODUCT_BLOCKED',
                'idempotency_key', payload->'idempotency_key',
                'occurred_at', payload->'date',
                'payload', jsonb_build_object('product_id', payload->'product_id')
            )
        WHERE event_type = 'product.product_blocked'
          AND processed_at IS NULL
          AND target_url LIKE '%/api/v1/events/product'
    """)


def downgrade() -> None:
    op.execute("""
        UPDATE outbox_events AS event
        SET target_url = regexp_replace(event.target_url, '/api/v1/b2b/events$', '/api/v1/events/product'),
            payload = jsonb_build_object(
                'event', 'PRODUCT_BLOCKED',
                'idempotency_key', event.payload->'idempotency_key',
                'date', event.payload->'occurred_at',
                'product_id', event.payload->'payload'->'product_id',
                'sku_ids', COALESCE(
                    (SELECT jsonb_agg(skus.id ORDER BY skus.id)
                     FROM skus WHERE skus.product_id = event.aggregate_id),
                    '[]'::jsonb
                )
            )
        WHERE event.event_type = 'product.product_blocked'
          AND event.processed_at IS NULL
          AND event.target_url LIKE '%/api/v1/b2b/events'
    """)
