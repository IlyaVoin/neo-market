import asyncio
import logging
from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.database import async_session_maker
from src.models import OutboxEvent
from src.services.event_publisher import (
    B2B_EVENT_PATH,
    B2B_MODERATION_EVENT_PATH,
    MODERATION_BLOCKED_EVENT,
    PRODUCT_APPROVED_EVENT,
    PRODUCT_BLOCKED_EVENT,
    SKU_OUT_OF_STOCK_EVENT,
)

logger = logging.getLogger(__name__)


_IS_B2C_EVENT = OutboxEvent.event_type.in_((PRODUCT_BLOCKED_EVENT, SKU_OUT_OF_STOCK_EVENT))


async def deliver_moderation_events(session: AsyncSession, client: httpx.AsyncClient) -> None:
    await _deliver_events(session, client, B2B_EVENT_PATH, ~_IS_B2C_EVENT)


async def deliver_b2c_events(session: AsyncSession, client: httpx.AsyncClient) -> None:
    await _deliver_events(session, client, B2B_EVENT_PATH, _IS_B2C_EVENT)


async def deliver_b2b_decisions(session: AsyncSession, client: httpx.AsyncClient) -> None:
    await _deliver_events(
        session,
        client,
        B2B_MODERATION_EVENT_PATH,
        OutboxEvent.event_type.in_((PRODUCT_APPROVED_EVENT, MODERATION_BLOCKED_EVENT)),
    )


async def _deliver_events(
    session: AsyncSession, client: httpx.AsyncClient, path, event_filter
) -> None:
    earlier = aliased(OutboxEvent)
    has_earlier_event = (
        select(earlier.id)
        .where(
            earlier.aggregate_id == OutboxEvent.aggregate_id,
            earlier.processed_at.is_(None),
            earlier.target_url == OutboxEvent.target_url,
            (earlier.created_at < OutboxEvent.created_at)
            | ((earlier.created_at == OutboxEvent.created_at) & (earlier.id < OutboxEvent.id)),
        )
        .exists()
    )
    stmt = (
        select(OutboxEvent)
        .where(
            OutboxEvent.processed_at.is_(None),
            OutboxEvent.target_url.endswith(path),
            event_filter,
            ~has_earlier_event,
        )
        .order_by(OutboxEvent.retry_count, OutboxEvent.created_at)
        .limit(10)
        .with_for_update(skip_locked=True)
    )
    for event in await session.scalars(stmt):
        try:
            response = await client.post(
                event.target_url,
                json=event.payload,
                headers={"X-Service-Key": event.service_key},
            )
            # Both receivers document 409 as a duplicate of an already accepted event.
            if response.status_code != 409 or path == B2B_MODERATION_EVENT_PATH:
                response.raise_for_status()
        except httpx.HTTPError as exc:
            event.retry_count += 1
            logger.warning("Outbox event %s delivery failed: %s", event.id, exc)
        else:
            event.processed_at = datetime.now(UTC)

    await session.commit()


async def run_outbox(deliver_events) -> None:
    async with httpx.AsyncClient(timeout=5) as client:
        while True:
            try:
                async with async_session_maker() as session:
                    await deliver_events(session, client)
            except Exception:
                logger.exception("Outbox processing failed")
            await asyncio.sleep(2)
