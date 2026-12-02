import re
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
    BlockDecisionRequest,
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


async def is_product_hard_blocked(session: AsyncSession, product: Product) -> bool:
    if product.status == ProductStatus.HARD_BLOCKED:
        return True
    stmt = select(ProductModeration.id).where(
        ProductModeration.product_id == product.id,
        ProductModeration.status == ModerationStatus.HARD_BLOCKED,
    )
    return await session.scalar(stmt) is not None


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
        product_id = await self._product_id_for_ticket(ticket_id)
        return await self.approve_product(product_id, moderator_id, comment)

    async def _product_id_for_ticket(self, ticket_id: uuid.UUID) -> uuid.UUID:
        product_id = await self.session.scalar(
            select(ProductModeration.product_id).where(ProductModeration.id == ticket_id)
        )
        if product_id is None:
            raise ModerationCardNotFoundError("Ticket not found")
        return product_id

    async def _require_assigned_review(
        self,
        product_id: uuid.UUID,
        moderator_id: uuid.UUID,
    ) -> tuple[Product, ProductModeration]:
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
        return product, card

    async def approve_product(
        self,
        product_id: uuid.UUID,
        moderator_id: uuid.UUID,
        comment: str | None = None,
    ) -> ProductModeration:
        product, card = await self._require_assigned_review(product_id, moderator_id)
        if await self._product_sku_count(product_id) == 0:
            raise ApproveConflictError("Product has no SKUs, cannot approve")

        decided_at = datetime.now(UTC)
        event_key = uuid.uuid4()
        card = await self._write_decision(
            product,
            card,
            moderator_id,
            status=ModerationStatus.MODERATED,
            date_moderation=decided_at,
            moderator_comment=comment,
            blocking_reason_id=None,
            blocking_reason_ids=[],
            field_reports=[],
            event_idempotency_key=event_key,
        )

        await self.event_publisher.publish_moderated_to_b2b(
            product_id,
            event_key,
            moderator_id,
            comment,
            decided_at,
        )
        await self.session.flush()
        return card

    async def block_ticket(
        self,
        ticket_id: uuid.UUID,
        moderator_id: uuid.UUID,
        request: BlockDecisionRequest,
    ) -> ProductModeration:
        product_id = await self._product_id_for_ticket(ticket_id)
        reports = [report.model_dump(mode="json") for report in request.field_reports]
        return await self._block_product(
            product_id,
            moderator_id,
            request.blocking_reason_ids,
            request.comment,
            reports,
        )

    async def decline_product(
        self,
        product_id: uuid.UUID,
        moderator_id: uuid.UUID,
        request: DeclineRequest,
    ) -> ProductModeration:
        return await self._block_product(
            product_id,
            moderator_id,
            [request.blocking_reason_id],
            request.moderator_comment,
            [report.model_dump(mode="json") for report in request.field_reports],
        )

    @staticmethod
    def _reports_for_b2b(card: ProductModeration, reports: list[dict]) -> list[dict]:
        snapshot_skus = (card.json_after or {}).get("skus", [])
        mapped = []
        for report in reports:
            if "field_path" not in report:
                mapped.append(report | {"comment": report.get("comment") or ""})
                continue

            path = report["field_path"]
            sku_id = None
            match = re.match(r"(?:\$\.)?skus\[([0-9]{1,9})\]", path)
            if match and isinstance(snapshot_skus, list) and int(match[1]) < len(snapshot_skus):
                snapshot = snapshot_skus[int(match[1])]
                if isinstance(snapshot, dict):
                    try:
                        sku_id = str(uuid.UUID(str(snapshot.get("id"))))
                    except ValueError:
                        pass
            mapped.append({"field_name": path, "sku_id": sku_id, "comment": report["message"]})
        return mapped

    async def _block_product(
        self,
        product_id: uuid.UUID,
        moderator_id: uuid.UUID,
        reason_ids: list[uuid.UUID],
        comment: str | None,
        reports: list[dict],
    ) -> ProductModeration:
        product, card = await self._require_assigned_review(product_id, moderator_id)
        unique_ids = list(dict.fromkeys(reason_ids))
        stmt = select(ProductBlockingReason).where(ProductBlockingReason.id.in_(unique_ids))
        reasons = {reason.id: reason for reason in await self.session.scalars(stmt)}
        if len(reasons) != len(unique_ids):
            raise BlockingReasonNotFoundError("Blocking reason not found")

        ordered_reasons = [reasons[reason_id] for reason_id in unique_ids]
        primary_reason = next(
            (reason for reason in ordered_reasons if reason.hard_block),
            ordered_reasons[0],
        )
        hard_block = primary_reason.hard_block
        decided_at = datetime.now(UTC)
        event_key = uuid.uuid4()
        b2b_reports = self._reports_for_b2b(card, reports)
        card = await self._write_decision(
            product,
            card,
            moderator_id,
            status=ModerationStatus.HARD_BLOCKED if hard_block else ModerationStatus.BLOCKED,
            date_moderation=decided_at,
            moderator_comment=comment,
            blocking_reason_id=primary_reason.id,
            blocking_reason_ids=[str(reason_id) for reason_id in unique_ids],
            field_reports=reports,
            event_idempotency_key=event_key,
        )

        await self.event_publisher.publish_blocked_to_b2b(
            product_id=product_id,
            idempotency_key=event_key,
            moderator_id=moderator_id,
            reason_id=primary_reason.id,
            hard_block=hard_block,
            comment=comment,
            field_reports=b2b_reports,
            decided_at=decided_at,
        )
        await self.session.flush()
        return card

    async def _write_decision(
        self,
        product: Product,
        card: ProductModeration,
        moderator_id: uuid.UUID,
        **values,
    ) -> ProductModeration:
        stmt = (
            update(ProductModeration)
            .where(
                ProductModeration.id == card.id,
                ProductModeration.status == ModerationStatus.IN_REVIEW,
                ProductModeration.moderator_id == moderator_id,
                ProductModeration.product_revision == product.moderation_revision,
                select(Product.id)
                .where(
                    Product.id == product.id,
                    Product.moderation_revision == product.moderation_revision,
                )
                .exists(),
            )
            .values(**values)
            .returning(ProductModeration)
            .execution_options(populate_existing=True)
        )
        decided = await self.session.scalar(stmt)
        if decided is None:
            raise ApproveConflictError("Product changed during review")
        return decided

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
