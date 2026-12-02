"""Update pending SKU stock events to the B2C receiver contract."""

from alembic import op

revision = "012"
down_revision = "011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE outbox_events
        SET target_url = regexp_replace(target_url, '/api/v1/events/inventory$', '/api/v1/b2b/events'),
            payload = jsonb_build_object(
                'event_type', 'SKU_OUT_OF_STOCK',
                'idempotency_key', payload->'idempotency_key',
                'occurred_at', payload->'date',
                'payload', jsonb_build_object(
                    'sku_id', payload->'sku_id',
                    'product_id', payload->'product_id',
                    'available_quantity', 0
                )
            )
        WHERE event_type = 'sku.out_of_stock'
          AND processed_at IS NULL
          AND target_url LIKE '%/api/v1/events/inventory'
    """)


def downgrade() -> None:
    op.execute("""
        UPDATE outbox_events
        SET target_url = regexp_replace(target_url, '/api/v1/b2b/events$', '/api/v1/events/inventory'),
            payload = jsonb_build_object(
                'event', 'SKU_OUT_OF_STOCK',
                'idempotency_key', payload->'idempotency_key',
                'date', payload->'occurred_at',
                'sku_id', payload->'payload'->'sku_id',
                'product_id', payload->'payload'->'product_id'
            )
        WHERE event_type = 'sku.out_of_stock'
          AND processed_at IS NULL
          AND target_url LIKE '%/api/v1/b2b/events'
    """)
