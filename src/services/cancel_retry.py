import asyncio
import logging

from src.database import async_session_maker
from src.services.order_service import OrderService

logger = logging.getLogger(__name__)


async def run_cancel_retry() -> None:
    while True:
        try:
            async with async_session_maker() as session:
                await OrderService(session).retry_pending_cancellations()
                await session.commit()
        except Exception:
            logger.exception("Pending order cancellation retry failed")
        await asyncio.sleep(2)
