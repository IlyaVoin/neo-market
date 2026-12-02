import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.config import settings
from src.models import SKU, OutboxEvent, Product

B2B_EVENT_PATH = "/api/v1/b2b/events"
B2B_MODERATION_EVENT_PATH = "/api/v1/moderation/events"
PRODUCT_APPROVED_EVENT = "moderation.moderated"
MODERATION_BLOCKED_EVENT = "moderation.blocked"
SKU_OUT_OF_STOCK_EVENT = "sku.out_of_stock"
PRODUCT_BLOCKED_EVENT = "product.product_blocked"


class EventPublisher:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def moderation_snapshot(self, product_id: uuid.UUID) -> dict:
        stmt = (
            select(Product)
            .where(Product.id == product_id)
            .options(
                selectinload(Product.images),
                selectinload(Product.characteristics),
                selectinload(Product.skus).selectinload(SKU.characteristics),
            )
            .execution_options(populate_existing=True)
        )
        product = (await self.session.scalars(stmt)).one()
        return {
            "title": product.title,
            "description": product.description,
            "category_id": str(product.category_id),
            "slug": product.slug,
            "moderation_revision": product.moderation_revision,
            "images": [{"url": image.url, "ordering": image.ordering} for image in product.images],
            "characteristics": [
                {"name": char.name, "value": char.value} for char in product.characteristics
            ],
            "skus": [
                {
                    "id": str(sku.id),
                    "name": sku.name,
                    "article": sku.article,
                    "price": sku.price,
                    "discount": sku.discount,
                    "images": sku.image_payload(),
                    "characteristics": [
                        {"name": char.name, "value": char.value} for char in sku.characteristics
                    ],
                }
                for sku in sorted(product.skus, key=lambda sku: sku.id)
            ],
        }

    async def publish_moderation_event(
        self,
        event_type: str,
        product: Product,
        *,
        before: dict | None = None,
    ) -> None:
        occurred_at = datetime.now(UTC)
        if event_type == "EDITED":
            product.moderation_revision += 1
            product.moderation_changed_at = occurred_at
            await self.session.flush()
        payload = {
            "product_id": str(product.id),
            "seller_id": str(product.seller_id),
            "category_id": str(product.category_id),
            "json_after": await self.moderation_snapshot(product.id),
        }
        if before is not None:
            payload["json_before"] = before

        self.session.add(
            OutboxEvent(
                event_type=f"product.{event_type.lower()}",
                aggregate_id=product.id,
                payload={
                    "event_type": f"PRODUCT_{event_type}",
                    "idempotency_key": str(uuid.uuid4()),
                    "occurred_at": occurred_at.isoformat(),
                    "payload": payload,
                },
                service_key=settings.b2b_to_mod_key,
                target_url=f"{settings.moderation_service_url.rstrip('/')}{B2B_EVENT_PATH}",
            )
        )

    async def publish_moderated_to_b2b(
        self,
        product_id: uuid.UUID,
        idempotency_key: uuid.UUID,
        moderator_id: uuid.UUID,
        comment: str | None,
        decided_at: datetime,
    ) -> None:
        self.session.add(
            OutboxEvent(
                event_type=PRODUCT_APPROVED_EVENT,
                aggregate_id=product_id,
                payload={
                    "idempotency_key": str(idempotency_key),
                    "product_id": str(product_id),
                    "event_type": "MODERATED",
                    "moderator_id": str(moderator_id),
                    "moderator_comment": comment,
                    "occurred_at": decided_at.isoformat(),
                },
                service_key=settings.mod_to_b2b_key,
                target_url=f"{settings.b2b_service_url.rstrip('/')}{B2B_MODERATION_EVENT_PATH}",
            )
        )

    async def publish_blocked_to_b2b(
        self,
        product_id: uuid.UUID,
        idempotency_key: uuid.UUID,
        moderator_id: uuid.UUID,
        reason_id: uuid.UUID,
        hard_block: bool,
        comment: str | None,
        field_reports: list[dict],
        decided_at: datetime,
    ) -> None:
        self.session.add(
            OutboxEvent(
                event_type=MODERATION_BLOCKED_EVENT,
                aggregate_id=product_id,
                payload={
                    "idempotency_key": str(idempotency_key),
                    "product_id": str(product_id),
                    "event_type": "BLOCKED",
                    "moderator_id": str(moderator_id),
                    "moderator_comment": comment,
                    "blocking_reason_id": str(reason_id),
                    "hard_block": hard_block,
                    "field_reports": field_reports,
                    "occurred_at": decided_at.isoformat(),
                },
                service_key=settings.mod_to_b2b_key,
                target_url=f"{settings.b2b_service_url.rstrip('/')}{B2B_MODERATION_EVENT_PATH}",
            )
        )

    async def publish_product_blocked(
        self,
        product_id: uuid.UUID,
        reason: str | None,
        idempotency_key: uuid.UUID,
    ) -> None:
        self.session.add(
            OutboxEvent(
                event_type=PRODUCT_BLOCKED_EVENT,
                aggregate_id=product_id,
                payload={
                    "event_type": "PRODUCT_BLOCKED",
                    "idempotency_key": str(idempotency_key),
                    "occurred_at": datetime.now(UTC).isoformat(),
                    "payload": {"product_id": str(product_id), "reason": reason},
                },
                service_key=settings.b2b_to_b2c_key,
                target_url=f"{settings.b2c_service_url.rstrip('/')}{B2B_EVENT_PATH}",
            )
        )

    async def publish_sku_out_of_stock(
        self,
        sku_id: uuid.UUID,
        product_id: uuid.UUID,
        idempotency_key: uuid.UUID | None = None,
    ) -> None:
        if idempotency_key is None:
            idempotency_key = uuid.uuid4()

        payload = {
            "idempotency_key": str(idempotency_key),
            "event_type": "SKU_OUT_OF_STOCK",
            "occurred_at": datetime.now(UTC).isoformat(),
            "payload": {
                "sku_id": str(sku_id),
                "product_id": str(product_id),
                "available_quantity": 0,
            },
        }

        event = OutboxEvent(
            event_type=SKU_OUT_OF_STOCK_EVENT,
            aggregate_id=sku_id,
            payload=payload,
            service_key=settings.b2b_to_b2c_key,
            target_url=f"{settings.b2c_service_url.rstrip('/')}{B2B_EVENT_PATH}",
        )
        self.session.add(event)
