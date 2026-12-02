import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import Product, ProductBlockingReason, ProductStatus
from src.models.moderation import ProcessedEvent
from src.services.event_publisher import EventPublisher


@dataclass
class ModerationDecision:
    idempotency_key: uuid.UUID
    product_id: uuid.UUID
    event_type: str  # "MODERATED" | "BLOCKED"
    hard_block: bool = False
    occurred_at: datetime | None = None
    blocking_reason_id: uuid.UUID | None = None
    blocking_reason_title: str | None = None
    blocking_reason_comment: str | None = None
    field_reports: list[dict] = field(default_factory=list)


@dataclass
class ApplyResult:
    duplicate: bool
    product_id: uuid.UUID
    status: str


class UnknownBlockingReasonError(ValueError):
    pass


class ModerationService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.event_publisher = EventPublisher(session)

    async def apply_event(self, decision: ModerationDecision) -> ApplyResult:
        # 1. Идемпотентность: уже обработанное событие не даёт побочных эффектов.
        cached = await self._get_processed(decision.idempotency_key)
        if cached is not None:
            return self._replay(cached, decision)

        processed = await self._claim_event(decision)
        if processed is None:
            cached = await self._get_processed(decision.idempotency_key)
            assert cached is not None
            return self._replay(cached, decision)

        product = await self._lock_product(decision.product_id)
        if product.status != ProductStatus.HARD_BLOCKED:
            if decision.event_type == "MODERATED":
                if not self._is_stale_decision(product, decision):
                    self._apply_moderated(product)
            elif decision.hard_block or not self._is_stale_decision(product, decision):
                await self._apply_blocked(product, decision)

        processed.result = {
            "product_id": str(product.id),
            "event_type": decision.event_type,
            "status": product.status.value,
        }
        await self.session.flush()

        return ApplyResult(
            duplicate=False,
            product_id=product.id,
            status=product.status.value,
        )

    @staticmethod
    def _is_stale_decision(product: Product, decision: ModerationDecision) -> bool:
        changed_at = product.moderation_changed_at
        occurred_at = decision.occurred_at
        if changed_at is None or occurred_at is None:
            return False
        if changed_at.tzinfo is None:
            changed_at = changed_at.replace(tzinfo=UTC)
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=UTC)
        return occurred_at < changed_at

    def _apply_moderated(self, product: Product) -> None:
        product.status = ProductStatus.MODERATED
        product.blocking_reason_id = None
        product.blocking_reason_title = None
        product.moderator_comment = None
        product.field_reports = []

    async def _apply_blocked(self, product: Product, decision: ModerationDecision) -> None:
        product.status = (
            ProductStatus.HARD_BLOCKED if decision.hard_block else ProductStatus.BLOCKED
        )
        product.blocking_reason_id = decision.blocking_reason_id
        reason_title = decision.blocking_reason_title
        if reason_title is None and decision.blocking_reason_id is not None:
            reason = await self.session.get(ProductBlockingReason, decision.blocking_reason_id)
            if reason is None:
                raise UnknownBlockingReasonError("blocking_reason_id was not found")
            reason_title = reason.title
        product.blocking_reason_title = reason_title
        product.moderator_comment = decision.blocking_reason_comment
        product.field_reports = [
            {
                "field_name": fr["field_name"],
                "sku_id": str(fr["sku_id"]) if fr.get("sku_id") else None,
                "comment": fr.get("comment"),
            }
            for fr in decision.field_reports
        ]

        await self.event_publisher.publish_product_blocked(
            product_id=product.id,
            reason=reason_title,
            idempotency_key=decision.idempotency_key,
        )

    async def _claim_event(self, decision: ModerationDecision) -> ProcessedEvent | None:
        dialect = self.session.get_bind().dialect.name
        insert = sqlite_insert if dialect == "sqlite" else postgresql_insert
        stmt = (
            insert(ProcessedEvent)
            .values(
                idempotency_key=decision.idempotency_key,
                event_type=decision.event_type,
                result={},
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(ProcessedEvent)
        )
        return await self.session.scalar(stmt)

    @staticmethod
    def _replay(cached: ProcessedEvent, decision: ModerationDecision) -> ApplyResult:
        return ApplyResult(
            duplicate=True,
            product_id=uuid.UUID(cached.result.get("product_id", str(decision.product_id))),
            status=cached.result.get("status", ""),
        )

    async def _lock_product(self, product_id: uuid.UUID) -> Product:
        stmt = (
            select(Product)
            .where(Product.id == product_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        result = await self.session.execute(stmt)
        product = result.scalar_one_or_none()
        if product is None:
            raise ValueError("Product not found")
        return product

    async def _get_processed(self, key: uuid.UUID) -> ProcessedEvent | None:
        stmt = select(ProcessedEvent).where(ProcessedEvent.idempotency_key == key)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()
