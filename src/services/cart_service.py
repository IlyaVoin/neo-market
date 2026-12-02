import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import BigInteger, case, cast, delete, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import CartItem
from src.schemas.cart import (
    CartItemView,
    CartResponse,
    CartSummary,
    CartValidationIssue,
    CartValidationResponse,
    CheckoutItem,
    CheckoutPayload,
    UnavailableReason,
)
from src.services.b2b_client import B2BClient, SkuSnapshot


@dataclass
class CartIdentity:
    user_id: uuid.UUID | None = None
    session_id: str | None = None


class CartItemNotFoundError(ValueError):
    pass


class InsufficientStockError(ValueError):
    pass


class CartService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.b2b = B2BClient(session)

    @staticmethod
    def _scope(identity: CartIdentity):
        if identity.user_id is not None:
            return (CartItem.user_id == identity.user_id,)
        return (CartItem.user_id.is_(None), CartItem.session_id == identity.session_id)

    async def _find_item(self, identity: CartIdentity, sku_id: uuid.UUID) -> CartItem:
        stmt = (
            select(CartItem)
            .where(CartItem.sku_id == sku_id, *self._scope(identity))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        item = await self.session.scalar(stmt)
        if item is None:
            raise CartItemNotFoundError("Cart item not found")
        return item

    def _insert_item(
        self,
        identity: CartIdentity,
        sku_id: uuid.UUID,
        product_id: uuid.UUID,
        quantity: int,
    ):
        dialect = self.session.get_bind().dialect.name
        insert = sqlite_insert if dialect == "sqlite" else postgresql_insert
        return insert(CartItem).values(
            user_id=identity.user_id,
            session_id=identity.session_id,
            sku_id=sku_id,
            product_id=product_id,
            quantity=quantity,
        )

    async def add_item(self, identity: CartIdentity, sku_id: uuid.UUID, quantity: int) -> None:
        snapshot = await self._available_sku(sku_id, quantity)
        owner_column = CartItem.user_id if identity.user_id is not None else CartItem.session_id
        new_quantity = cast(CartItem.quantity, BigInteger) + quantity
        stmt = (
            self._insert_item(identity, sku_id, snapshot.product_id, quantity)
            .on_conflict_do_update(
                index_elements=[owner_column, CartItem.sku_id],
                index_where=owner_column.is_not(None),
                set_={"quantity": new_quantity, "updated_at": datetime.now(UTC)},
                where=new_quantity <= snapshot.active_quantity,
            )
            .returning(CartItem.id)
        )
        if await self.session.scalar(stmt) is None:
            raise InsufficientStockError("Insufficient stock")

    async def update_item(self, identity: CartIdentity, sku_id: uuid.UUID, quantity: int) -> None:
        item = await self._find_item(identity, sku_id)
        await self._available_sku(sku_id, quantity)
        item.quantity = quantity
        await self.session.flush()

    async def delete_item(self, identity: CartIdentity, sku_id: uuid.UUID) -> None:
        item = await self._find_item(identity, sku_id)
        await self.session.delete(item)
        await self.session.flush()

    async def clear_cart(self, identity: CartIdentity) -> None:
        await self.session.execute(delete(CartItem).where(*self._scope(identity)))

    async def get_items(self, identity: CartIdentity, *, for_update: bool = False) -> Sequence[CartItem]:
        stmt = (
            select(CartItem)
            .where(*self._scope(identity))
            .order_by(CartItem.created_at, CartItem.id)
            .execution_options(populate_existing=True)
        )
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.session.scalars(stmt)).all()

    async def get_cart(self, identity: CartIdentity) -> CartResponse:
        items = await self.get_items(identity)
        snapshots = await self.b2b.get_skus_batch([item.sku_id for item in items])
        return self.build_cart(items, snapshots)

    def build_cart(
        self, items: Sequence[CartItem], snapshots: dict[uuid.UUID, SkuSnapshot],
    ) -> CartResponse:
        views = [self._build_view(item, snapshots.get(item.sku_id)) for item in items]
        available = [view for view in views if view.is_available]
        is_valid = all(
            view.is_available and view.quantity <= view.available_quantity for view in views
        )
        subtotal = sum(view.line_total for view in available)
        return CartResponse(
            items=views,
            items_count=sum(view.quantity for view in views),
            subtotal=subtotal,
            is_valid=is_valid,
            summary=CartSummary(
                total_amount=subtotal,
                total_items=sum(view.quantity for view in available),
                unavailable_count=len(views) - len(available),
                checkout_ready=bool(views) and is_valid,
            ),
            checkout_payload=CheckoutPayload(
                items=[
                    CheckoutItem(sku_id=view.sku_id, quantity=view.quantity) for view in available
                ]
            ),
        )

    async def validate(self, identity: CartIdentity) -> CartValidationResponse:
        return self.validate_view(await self.get_cart(identity))

    @staticmethod
    def validate_view(cart: CartResponse) -> CartValidationResponse:
        issues: list[CartValidationIssue] = []
        for view in cart.items:
            if not view.is_available:
                reason = view.unavailable_reason
                if reason not in ("OUT_OF_STOCK", "PRODUCT_DELETED"):
                    reason = "PRODUCT_BLOCKED"
                issues.append(
                    CartValidationIssue(
                        sku_id=view.sku_id,
                        type=reason,
                        message="Товар недоступен",
                    )
                )
            elif view.available_quantity < view.quantity:
                issues.append(
                    CartValidationIssue(
                        sku_id=view.sku_id,
                        type="QUANTITY_REDUCED",
                        message=f"В наличии {view.available_quantity} шт.",
                        old_value=view.quantity,
                        new_value=view.available_quantity,
                    )
                )
        return CartValidationResponse(is_valid=cart.is_valid, cart=cart, issues=issues)

    async def merge_guest_cart(self, user_id: uuid.UUID, session_id: str) -> None:
        guest_items = await self.session.execute(
            delete(CartItem)
            .where(*self._scope(CartIdentity(session_id=session_id)))
            .returning(CartItem.sku_id, CartItem.product_id, CartItem.quantity)
        )
        identity = CartIdentity(user_id=user_id)
        for guest in sorted(guest_items, key=lambda item: item.sku_id):
            stmt = self._insert_item(identity, guest.sku_id, guest.product_id, guest.quantity)
            await self.session.execute(
                stmt.on_conflict_do_update(
                    index_elements=[CartItem.user_id, CartItem.sku_id],
                    index_where=CartItem.user_id.is_not(None),
                    set_={
                        "quantity": case(
                            (CartItem.quantity < stmt.excluded.quantity, stmt.excluded.quantity),
                            else_=CartItem.quantity,
                        ),
                        "updated_at": datetime.now(UTC),
                    },
                )
            )

    async def _available_sku(self, sku_id: uuid.UUID, quantity: int) -> SkuSnapshot:
        snapshot = (await self.b2b.get_skus_batch([sku_id])).get(sku_id)
        if snapshot is None or snapshot.product_deleted or snapshot.product_status != "MODERATED":
            raise CartItemNotFoundError("SKU not found or unavailable")
        if snapshot.active_quantity < quantity:
            raise InsufficientStockError("Insufficient stock")
        return snapshot

    @staticmethod
    def _build_view(item: CartItem, snapshot: SkuSnapshot | None) -> CartItemView:
        reason: UnavailableReason | None = None
        if snapshot is None or snapshot.product_deleted:
            reason = "PRODUCT_DELETED"
        elif snapshot.product_status == "ON_MODERATION":
            reason = "ON_MODERATION"
        elif snapshot.product_status != "MODERATED":
            reason = "PRODUCT_BLOCKED"
        elif snapshot.active_quantity <= 0:
            reason = "OUT_OF_STOCK"

        return CartItemView(
            sku_id=item.sku_id,
            product_id=item.product_id,
            name=f"{snapshot.product_title} — {snapshot.name}" if snapshot else "Товар недоступен",
            quantity=item.quantity,
            unit_price=snapshot.price if snapshot else 0,
            line_total=snapshot.price * item.quantity if snapshot and reason is None else 0,
            available_quantity=max(0, snapshot.active_quantity) if snapshot else 0,
            is_available=reason is None,
            image=snapshot.image_ref if snapshot else None,
            unavailable_reason=reason,
        )
