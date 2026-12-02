import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import (
    SKU,
    Product,
    ProductBlockingReason,
    ProductModeration,
    ProductStatus,
)
from src.models.enums import ModerationStatus
from src.models.moderation import ProcessedEvent
from src.schemas.moderation import (
    DeclineRequest,
    IncomingB2BEvent,
    IncomingProductEvent,
    QueueClaimRequest,
    TicketResponse,
)
from src.services.event_publisher import EventPublisher


class ModerationCardNotFoundError(Exception):
    """Карточка модерации не найдена → 404."""


class NotAssignedError(Exception):
    """Карточка закреплена за другим модератором → 403."""


class ApproveConflictError(Exception):
    """Статус/условия не допускают approve → 409."""


class BlockingReasonNotFoundError(Exception):
    """Причина блокировки не найдена → 400."""


class DuplicateProductEventError(Exception):
    """Дубль CREATED для существующей карточки → 400."""


class CardNotFoundError(Exception):
    """Карточка не найдена при EDITED → 400."""


CLAIM_TTL = timedelta(minutes=30)


class ModerationApprovalService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.event_publisher = EventPublisher(session)

    async def _get_card(
        self, product_id: uuid.UUID, *, lock: bool = False
    ) -> ProductModeration | None:
        stmt = (
            select(ProductModeration)
            .where(ProductModeration.product_id == product_id)
            .execution_options(populate_existing=True)
        )
        if lock:
            stmt = stmt.with_for_update()
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def _product_sku_count(self, product_id: uuid.UUID) -> int:
        stmt = select(func.count(SKU.id)).where(SKU.product_id == product_id)
        result = await self.session.execute(stmt)
        return int(result.scalar_one())

    async def _lock_product(self, product_id: uuid.UUID) -> Product | None:
        stmt = (
            select(Product)
            .where(Product.id == product_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return await self.session.scalar(stmt)

    @staticmethod
    def _claimed_at(card: ProductModeration) -> datetime | None:
        if card.claimed_at is None:
            return None
        return (
            card.claimed_at.replace(tzinfo=UTC)
            if card.claimed_at.tzinfo is None
            else card.claimed_at
        )

    async def ticket_response(self, card: ProductModeration) -> TicketResponse:
        product = await self.session.get(Product, card.product_id)
        if product is None:
            raise ModerationCardNotFoundError("Product not found")
        claimed_at = self._claimed_at(card)
        expires_at = (
            claimed_at + CLAIM_TTL
            if claimed_at and card.status == ModerationStatus.IN_REVIEW
            else None
        )
        return TicketResponse(
            id=card.id,
            product_id=card.product_id,
            seller_id=product.seller_id,
            category_id=product.category_id,
            kind=card.kind,
            status="APPROVED" if card.status == ModerationStatus.MODERATED else card.status.value,
            queue_priority=card.queue_priority,
            assigned_moderator_id=card.moderator_id,
            claimed_at=claimed_at,
            claim_expires_at=expires_at,
            decision_at=card.date_moderation,
            created_at=card.created_at,
            updated_at=card.updated_at,
        )

    async def claim_ticket(
        self, moderator_id: uuid.UUID, request: QueueClaimRequest
    ) -> ProductModeration | None:
        now = datetime.now(UTC)
        eligible = or_(
            ProductModeration.status == ModerationStatus.PENDING,
            and_(
                ProductModeration.status == ModerationStatus.IN_REVIEW,
                ProductModeration.claimed_at <= now - CLAIM_TTL,
            ),
        )
        filters = [
            eligible,
            ProductModeration.product_revision == Product.moderation_revision,
            Product.deleted.is_(False),
            Product.status != ProductStatus.HARD_BLOCKED,
        ]
        if request.queue_priority is not None:
            filters.append(ProductModeration.queue_priority == request.queue_priority)
        if request.category_ids is not None:
            filters.append(Product.category_id.in_(request.category_ids))
        candidate = (
            select(ProductModeration.id)
            .join(Product, Product.id == ProductModeration.product_id)
            .where(*filters)
            .order_by(
                ProductModeration.queue_priority, ProductModeration.created_at, ProductModeration.id
            )
            .limit(1)
            .with_for_update(of=ProductModeration, skip_locked=True)
        )
        ticket_id = await self.session.scalar(candidate)
        if ticket_id is None:
            return None
        return await self.session.scalar(
            update(ProductModeration)
            .where(ProductModeration.id == ticket_id, eligible)
            .values(status=ModerationStatus.IN_REVIEW, moderator_id=moderator_id, claimed_at=now)
            .returning(ProductModeration)
            .execution_options(populate_existing=True)
        )

    async def approve_ticket(
        self,
        ticket_id: uuid.UUID,
        moderator_id: uuid.UUID,
        comment: str | None,
    ) -> ProductModeration:
        product_id = await self.session.scalar(
            select(ProductModeration.product_id).where(ProductModeration.id == ticket_id)
        )
        if product_id is None:
            raise ModerationCardNotFoundError("Ticket not found")
        return await self.approve_product(product_id, moderator_id, comment)

    async def approve_product(
        self,
        product_id: uuid.UUID,
        moderator_id: uuid.UUID,
        comment: str | None = None,
    ) -> ProductModeration:
        product = await self._lock_product(product_id)
        card = await self._get_card(product_id, lock=True)
        if card is None or product is None or product.deleted:
            raise ModerationCardNotFoundError("Product not found in moderation queue")
        if (
            card.status == ModerationStatus.HARD_BLOCKED
            or product.status == ProductStatus.HARD_BLOCKED
        ):
            raise ApproveConflictError("Product is permanently blocked")
        if card.status != ModerationStatus.IN_REVIEW:
            raise ApproveConflictError("Product is not in review status")
        if card.moderator_id != moderator_id:
            raise NotAssignedError("This moderation card is not assigned to you")
        claimed_at = self._claimed_at(card)
        if claimed_at is not None and claimed_at + CLAIM_TTL <= datetime.now(UTC):
            raise ApproveConflictError("Ticket claim expired")
        if card.product_revision != product.moderation_revision:
            raise ApproveConflictError("Product changed during review")
        if await self._product_sku_count(product_id) == 0:
            raise ApproveConflictError("Product has no SKUs, cannot approve")

        decided_at = datetime.now(UTC)
        event_key = uuid.uuid4()
        claim = (
            update(ProductModeration)
            .where(
                ProductModeration.id == card.id,
                ProductModeration.status == ModerationStatus.IN_REVIEW,
                ProductModeration.moderator_id == moderator_id,
                ProductModeration.product_revision == product.moderation_revision,
                select(Product.id)
                .where(
                    Product.id == product_id,
                    Product.moderation_revision == product.moderation_revision,
                )
                .exists(),
            )
            .values(
                status=ModerationStatus.MODERATED,
                date_moderation=decided_at,
                moderator_comment=comment,
                blocking_reason_id=None,
                field_reports=[],
                event_idempotency_key=event_key,
            )
            .returning(ProductModeration)
            .execution_options(populate_existing=True)
        )
        card = await self.session.scalar(claim)
        if card is None:
            raise ApproveConflictError("Product changed during review")

        await self.event_publisher.publish_moderated_to_b2b(
            product_id,
            event_key,
            moderator_id,
            comment,
            decided_at,
        )
        await self.session.flush()
        return card

    async def _get_reason(self, reason_id: uuid.UUID) -> ProductBlockingReason | None:
        stmt = select(ProductBlockingReason).where(ProductBlockingReason.id == reason_id)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def decline_product(
        self,
        product_id: uuid.UUID,
        moderator_id: uuid.UUID,
        request: DeclineRequest,
    ) -> ProductModeration:
        product = await self._lock_product(product_id)
        card = await self._get_card(product_id, lock=True)
        if card is None:
            raise ModerationCardNotFoundError("Product not found in moderation queue")

        if card.status == ModerationStatus.HARD_BLOCKED:
            raise ApproveConflictError("Product is permanently blocked")
        if card.status != ModerationStatus.IN_REVIEW:
            raise ApproveConflictError("Product is not in review status")
        if card.moderator_id != moderator_id:
            raise NotAssignedError("This moderation card is not assigned to you")

        reason = await self._get_reason(request.blocking_reason_id)
        if reason is None:
            raise BlockingReasonNotFoundError("Blocking reason not found")

        hard_block = reason.hard_block
        card.status = ModerationStatus.HARD_BLOCKED if hard_block else ModerationStatus.BLOCKED
        card.date_moderation = datetime.now(UTC)
        card.moderator_comment = request.moderator_comment
        card.blocking_reason_id = reason.id
        card.field_reports = [fr.model_dump(mode="json") for fr in request.field_reports]

        if card.event_idempotency_key is None:
            card.event_idempotency_key = uuid.uuid4()
        await self.session.flush()

        await self.event_publisher.publish_blocked_to_b2b(
            product_id=product_id,
            idempotency_key=card.event_idempotency_key,
            hard_block=hard_block,
            blocking_reason={
                "id": str(reason.id),
                "title": reason.title,
                "comment": request.moderator_comment,
            },
            field_reports=card.field_reports,
        )

        # B2B в этом монорепо — тот же процесс: применяем эффект события.
        if product is not None:
            product.status = ProductStatus.HARD_BLOCKED if hard_block else ProductStatus.BLOCKED
            product.blocking_reason_id = reason.id
            product.blocking_reason_title = reason.title
            product.moderator_comment = request.moderator_comment
            product.field_reports = card.field_reports

        await self.session.flush()
        return card

    async def receive_published_product_event(self, event: IncomingB2BEvent) -> None:
        dialect = self.session.get_bind().dialect.name
        insert = sqlite_insert if dialect == "sqlite" else postgresql_insert
        claim = (
            insert(ProcessedEvent)
            .values(
                idempotency_key=event.idempotency_key,
                sender_service="b2b",
                event_type=event.event_type,
                result={},
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(ProcessedEvent.id)
        )
        if await self.session.scalar(claim) is None:
            raise DuplicateProductEventError("Product event already processed")
        payload = event.payload
        await self._apply_product_event(
            payload.product_id,
            event.event_type.removeprefix("PRODUCT_"),
            snapshot_after=payload.json_after,
            snapshot_before=payload.json_before,
            priority=payload.queue_priority,
            published=True,
        )

    async def handle_b2b_product_event(self, event: IncomingProductEvent) -> str:
        return await self._apply_product_event(event.product_id, event.event)

    async def _apply_product_event(
        self,
        product_id: uuid.UUID,
        event_type: str,
        *,
        snapshot_after: dict | None = None,
        snapshot_before: dict | None = None,
        priority: int | None = None,
        published: bool = False,
    ) -> str:
        product = await self._lock_product(product_id)
        card = await self._get_card(product_id, lock=True)

        if event_type == "DELETED":
            if card is not None:
                await self.session.delete(card)
                await self.session.flush()
            return "deleted"

        if (card is not None and card.status == ModerationStatus.HARD_BLOCKED) or (
            product is not None and product.status == ProductStatus.HARD_BLOCKED
        ):
            return "ignored"
        if published and (product is None or product.deleted):
            raise CardNotFoundError("Product not found in B2B")

        revision = (snapshot_after or {}).get("moderation_revision")
        if isinstance(revision, int) and card is not None and revision <= card.product_revision:
            return "ignored"
        if card is not None and event_type == "CREATED":
            raise DuplicateProductEventError("Duplicate CREATED for product")
        if card is None and event_type == "EDITED" and not published:
            raise CardNotFoundError("Product not found in moderation queue")

        created = card is None
        if card is None:
            card = ProductModeration(product_id=product_id)
            self.session.add(card)
        card.status = ModerationStatus.PENDING
        card.kind = "CREATE" if event_type == "CREATED" else "EDIT"
        if priority is not None:
            card.queue_priority = priority
        card.product_revision = (
            revision
            if isinstance(revision, int)
            else (product.moderation_revision if product is not None else 0)
        )
        card.json_before = snapshot_before
        card.json_after = snapshot_after
        card.moderator_id = None
        card.claimed_at = None
        card.date_moderation = None
        card.moderator_comment = None
        card.event_idempotency_key = None
        card.field_reports = []
        await self.session.flush()
        return "created" if created else "updated"
