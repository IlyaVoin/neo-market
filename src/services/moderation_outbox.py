import asyncio
import logging
from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.database import async_session_maker
from src.models import OutboxEvent
from src.services.event_publisher import MODERATION_EVENT_PATH

logger = logging.getLogger(__name__)


async def deliver_moderation_events(session: AsyncSession, client: httpx.AsyncClient) -> None:
    earlier = aliased(OutboxEvent)
    has_earlier_event = (
        select(earlier.id)
        .where(
            earlier.aggregate_id == OutboxEvent.aggregate_id,
            earlier.processed_at.is_(None),
            earlier.target_url.endswith(MODERATION_EVENT_PATH),
            (earlier.created_at < OutboxEvent.created_at)
            | ((earlier.created_at == OutboxEvent.created_at) & (earlier.id < OutboxEvent.id)),
        )
        .exists()
    )
    stmt = (
        select(OutboxEvent)
        .where(
            OutboxEvent.processed_at.is_(None),
            OutboxEvent.target_url.endswith(MODERATION_EVENT_PATH),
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
            # Moderation documents 409 as a duplicate of an already accepted event.
            if response.status_code != 409:
                response.raise_for_status()
        except httpx.HTTPError as exc:
            event.retry_count += 1
            logger.warning("Moderation event %s delivery failed: %s", event.id, exc)
        else:
            event.processed_at = datetime.now(UTC)

    await session.commit()


async def run_moderation_outbox() -> None:
    async with httpx.AsyncClient(timeout=5) as client:
        while True:
            try:
                async with async_session_maker() as session:
                    await deliver_moderation_events(session, client)
            except Exception:
                logger.exception("Moderation outbox processing failed")
            await asyncio.sleep(2)
