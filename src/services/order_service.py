import hashlib
import json
import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import attributes, selectinload

from src.config import settings
from src.models import BuyerAddress, BuyerPaymentMethod, Order
from src.models.enums import OrderStatus
from src.models.order import OrderItem
from src.schemas.buyer_checkout import AddressResponse, PaymentMethodResponse
from src.schemas.cart import CartValidationIssue, CartValidationResponse
from src.schemas.order import FailedItem, OrderCreateRequest, OrderSnapshotItem
from src.services.b2b_client import B2BClient
from src.services.cart_service import CartIdentity, CartService
from src.services.inventory_service import InventoryService

logger = logging.getLogger(__name__)

CANCELLABLE_STATUSES = (
    OrderStatus.CREATED,
    OrderStatus.PAID,
    OrderStatus.ASSEMBLING,
    OrderStatus.DELIVERING,
)


class EmptyCartError(Exception):
    """items пуст → 400 INVALID_REQUEST."""


class CheckoutOptionNotFoundError(ValueError):
    pass


class CartChangedError(Exception):
    def __init__(self, result: CartValidationResponse):
        self.result = result
        super().__init__("cart snapshot does not match")


class ReserveFailedError(Exception):
    """Не удалось зарезервировать (all-or-nothing) → 409 RESERVE_FAILED."""

    def __init__(self, failed_items: list[FailedItem]):
        self.failed_items = failed_items
        super().__init__("reserve failed")


class BodyMismatchError(Exception):
    """Тот же idempotency_key, но другое тело → 409."""


class B2BUnavailableError(Exception):
    """B2B недоступен → 503 B2B_UNAVAILABLE."""


class OrderNotFoundError(Exception):
    """Заказ не найден или чужой → 404 ORDER_NOT_FOUND."""


class CancelNotAllowedError(Exception):
    """Статус не допускает отмену → 409 CANCEL_NOT_ALLOWED."""

    def __init__(self, current_status: str):
        self.current_status = current_status
        super().__init__(f"cancel not allowed in status {current_status}")


class OrderService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.b2b = B2BClient(session)
        self.inventory = InventoryService(session)
        self.cart = CartService(session)

    @staticmethod
    def _fingerprint(payload: OrderCreateRequest) -> str:
        canonical = json.dumps(
            payload.model_dump(mode="json", exclude_unset=True),
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    async def _get_by_key(self, idempotency_key: uuid.UUID) -> Order | None:
        stmt = (
            select(Order)
            .where(Order.idempotency_key == idempotency_key)
            .options(selectinload(Order.items))
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def _find_replay(
        self, key: uuid.UUID, buyer_id: uuid.UUID, fingerprint: str
    ) -> Order | None:
        existing = await self._get_by_key(key)
        if existing is not None and (
            existing.buyer_id != buyer_id or existing.idempotency_fingerprint != fingerprint
        ):
            raise BodyMismatchError("Idempotency-Key is already in use")
        return existing

    async def _claim_order(
        self,
        key: uuid.UUID,
        buyer_id: uuid.UUID,
        fingerprint: str,
    ) -> Order | None:
        dialect = self.session.get_bind().dialect.name
        insert = sqlite_insert if dialect == "sqlite" else postgresql_insert
        stmt = (
            insert(Order)
            .values(
                buyer_id=buyer_id,
                status=OrderStatus.CREATED,
                idempotency_key=key,
                idempotency_fingerprint=fingerprint,
                total_amount=0,
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(Order)
        )
        order = await self.session.scalar(stmt)
        if order is not None:
            attributes.set_committed_value(order, "items", [])
        return order

    async def _checkout_options(
        self,
        buyer_id: uuid.UUID,
        payload: OrderCreateRequest,
    ) -> tuple[AddressResponse, PaymentMethodResponse]:
        address = await self.session.scalar(
            select(BuyerAddress).where(
                BuyerAddress.id == payload.address_id,
                BuyerAddress.buyer_id == buyer_id,
            )
        )
        if address is None:
            raise CheckoutOptionNotFoundError("Delivery address was not found")
        payment = await self.session.scalar(
            select(BuyerPaymentMethod).where(
                BuyerPaymentMethod.id == payload.payment_method_id,
                BuyerPaymentMethod.buyer_id == buyer_id,
            )
        )
        if payment is None:
            raise CheckoutOptionNotFoundError("Payment method was not found")
        return (
            AddressResponse(id=address.id, created_at=address.created_at, **address.details),
            PaymentMethodResponse(id=payment.id, created_at=payment.created_at, **payment.details),
        )

    async def _sku_snapshots(self, sku_ids):
        try:
            return await self.b2b.get_skus_batch(sku_ids)
        except (DBAPIError, SQLAlchemyTimeoutError) as exc:
            raise B2BUnavailableError("B2B checkout query failed") from exc

    def _check_snapshot(self, expected: list[OrderSnapshotItem], items, snapshots) -> None:
        cart = self.cart.build_cart(items, snapshots)
        result = self.cart.validate_view(cart)
        actual = {item.sku_id: item for item in cart.items}
        seen = set()
        changes = []
        for item in expected:
            current = actual.get(item.sku_id)
            current_quantity = current.quantity if current is not None else 0
            repeated = item.sku_id in seen
            seen.add(item.sku_id)
            if repeated or item.quantity != current_quantity:
                changes.append(
                    CartValidationIssue(
                        sku_id=item.sku_id,
                        type="QUANTITY_REDUCED",
                        message="Количество в корзине изменилось",
                        old_value=item.quantity,
                        new_value=current_quantity,
                    )
                )
            elif current is not None and current.unit_price != item.unit_price:
                changes.append(
                    CartValidationIssue(
                        sku_id=item.sku_id,
                        type="PRICE_CHANGED",
                        message="Цена изменилась",
                        old_value=item.unit_price,
                        new_value=current.unit_price,
                    )
                )
        for sku_id, current in actual.items():
            if sku_id not in seen:
                changes.append(
                    CartValidationIssue(
                        sku_id=sku_id,
                        type="QUANTITY_REDUCED",
                        message="Состав корзины изменился",
                        old_value=0,
                        new_value=current.quantity,
                    )
                )
        if changes:
            result.is_valid = False
            result.issues.extend(changes)
            raise CartChangedError(result)

    @staticmethod
    def _item_failure(item, snapshot) -> FailedItem | None:
        if snapshot is None:
            return FailedItem(sku_id=item.sku_id, reason="SKU_NOT_FOUND")
        if snapshot.product_deleted:
            return FailedItem(sku_id=item.sku_id, reason="PRODUCT_DELETED")
        if snapshot.product_status != "MODERATED":
            return FailedItem(sku_id=item.sku_id, reason="PRODUCT_BLOCKED")
        if snapshot.active_quantity < item.quantity:
            return FailedItem(
                sku_id=item.sku_id,
                requested=item.quantity,
                available=snapshot.active_quantity,
                reason="OUT_OF_STOCK" if snapshot.active_quantity == 0 else "INSUFFICIENT_STOCK",
            )
        return None

    async def create_order(
        self,
        buyer_id: uuid.UUID,
        payload: OrderCreateRequest,
        idempotency_key: uuid.UUID,
    ) -> tuple[Order, bool]:
        fingerprint = self._fingerprint(payload)
        existing = await self._find_replay(idempotency_key, buyer_id, fingerprint)
        if existing is not None:
            return existing, False

        order = await self._claim_order(idempotency_key, buyer_id, fingerprint)
        if order is None:
            existing = await self._find_replay(idempotency_key, buyer_id, fingerprint)
            assert existing is not None
            return existing, False

        if settings.b2b_unavailable:
            raise B2BUnavailableError("B2B is unavailable")

        address, payment = await self._checkout_options(buyer_id, payload)
        items = await self.cart.get_items(CartIdentity(user_id=buyer_id), for_update=True)
        if not items and payload.items_snapshot is None:
            raise EmptyCartError("Cart is empty")

        sku_ids = [item.sku_id for item in items]
        snapshots = await self._sku_snapshots(sku_ids)
        if payload.items_snapshot is not None:
            self._check_snapshot(payload.items_snapshot, items, snapshots)
        if not items:
            raise EmptyCartError("Cart is empty")

        failures = [
            failure
            for item in items
            if (failure := self._item_failure(item, snapshots.get(item.sku_id))) is not None
        ]
        if failures:
            raise ReserveFailedError(failures)

        try:
            reserve_result = await self.inventory.reserve(idempotency_key, items, order_id=order.id)
        except (DBAPIError, SQLAlchemyTimeoutError) as exc:
            raise B2BUnavailableError("B2B reserve failed") from exc
        except ValueError:
            # A SKU can disappear between the initial availability check and the stock lock.
            latest = await self._sku_snapshots(sku_ids)
            missing = [
                FailedItem(sku_id=sku_id, reason="SKU_NOT_FOUND")
                for sku_id in sku_ids
                if sku_id not in latest
            ]
            if missing:
                raise ReserveFailedError(missing) from None
            raise
        if not reserve_result.reserved:
            raise ReserveFailedError(
                [
                    FailedItem(
                        sku_id=item.sku_id,
                        requested=item.requested,
                        available=item.available,
                        reason=item.reason,
                    )
                    for item in reserve_result.failed_items
                ]
            )
        if reserve_result.replayed:
            raise BodyMismatchError("Idempotency-Key is already in use")

        # Reserve holds the stock rows until commit. Read final prices while they are locked.
        locked_snapshots = await self._sku_snapshots(sku_ids)
        if payload.items_snapshot is not None:
            before_reserve = {
                item.sku_id: replace(
                    locked_snapshots[item.sku_id],
                    active_quantity=locked_snapshots[item.sku_id].active_quantity + item.quantity,
                )
                for item in items
            }
            self._check_snapshot(payload.items_snapshot, items, before_reserve)

        order.status = OrderStatus.PAID
        order.address_snapshot = address.model_dump(mode="json", exclude_none=True)
        order.payment_method_snapshot = payment.model_dump(mode="json", exclude_none=True)
        order.comment = payload.comment
        order.items = [
            OrderItem(
                sku_id=item.sku_id,
                product_id=(snap := locked_snapshots[item.sku_id]).product_id,
                product_title=snap.product_title,
                sku_name=snap.name,
                image_url=snap.image,
                quantity=item.quantity,
                unit_price=snap.price,
                line_total=snap.price * item.quantity,
            )
            for item in items
        ]
        order.total_amount = sum(item.line_total for item in order.items)
        await self.session.flush()
        return order, True

    async def _load_owned(self, order_id: uuid.UUID, buyer_id: uuid.UUID) -> Order:
        stmt = (
            select(Order)
            .where(Order.id == order_id, Order.buyer_id == buyer_id)
            .options(selectinload(Order.items))
            .execution_options(populate_existing=True)
        )
        result = await self.session.execute(stmt)
        order = result.scalar_one_or_none()
        if order is None:
            raise OrderNotFoundError("order not found")
        return order

    async def cancel_order(
        self,
        buyer_id: uuid.UUID,
        order_id: uuid.UUID,
        reason: str | None = None,
    ) -> Order:
        claim = (
            update(Order)
            .where(
                Order.id == order_id,
                Order.buyer_id == buyer_id,
                Order.status.in_(CANCELLABLE_STATUSES),
            )
            .values(status=OrderStatus.CANCEL_PENDING, cancel_reason=reason)
            .returning(Order.id)
        )
        claimed_id = await self.session.scalar(claim)
        order = await self._load_owned(order_id, buyer_id)
        if claimed_id is None:
            raise CancelNotAllowedError(order.status.value)

        await self._finish_cancellation(order)
        return order

    async def _finish_cancellation(self, order: Order) -> None:
        try:
            # A failed unreserve rolls back stock changes without releasing the order lock.
            async with self.session.begin_nested():
                if settings.b2b_unavailable:
                    raise B2BUnavailableError("B2B is unavailable")
                await self.inventory.unreserve(order.id, list(order.items))
        except (
            ValueError,
            B2BUnavailableError,
            DBAPIError,
            SQLAlchemyTimeoutError,
            TimeoutError,
        ) as exc:
            order.cancel_retry_attempts += 1
            delay = min(300, 2 ** min(order.cancel_retry_attempts, 9))
            order.cancel_retry_at = datetime.now(UTC) + timedelta(seconds=delay)
            logger.warning("unreserve failed for order %s: %s", order.id, exc)
        else:
            order.status = OrderStatus.CANCELLED
            order.cancel_retry_at = None
        await self.session.flush()

    async def retry_pending_cancellations(self) -> None:
        now = datetime.now(UTC)
        due = (
            Order.status == OrderStatus.CANCEL_PENDING,
            or_(Order.cancel_retry_at.is_(None), Order.cancel_retry_at <= now),
        )
        stmt = (
            select(Order.id)
            .where(*due)
            .order_by(Order.cancel_retry_at.asc().nullsfirst(), Order.id)
            .limit(20)
            .with_for_update(skip_locked=True)
        )
        order_ids = (await self.session.scalars(stmt)).all()
        for order_id in order_ids:
            # The conditional write also acquires a transaction on SQLite before the savepoint.
            claim = (
                update(Order)
                .where(Order.id == order_id, *due)
                .values(cancel_retry_at=now + timedelta(seconds=300))
                .returning(Order.id)
            )
            if await self.session.scalar(claim) is None:
                continue
            order = await self.session.get(Order, order_id, populate_existing=True)
            assert order is not None
            await self._finish_cancellation(order)
