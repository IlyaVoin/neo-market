import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import Header
from httpx import AsyncClient
from jose import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from src.config import settings
from src.database import Base, get_session
from src.main import app
from src.models import SKU, Category, Product, ProductStatus
from src.models.enums import OrderStatus
from src.models.inventory import ReserveOperation
from src.models.order import Order
from src.services.inventory_service import InventoryService
from src.services.order_service import OrderService


def _token(user_id: uuid.UUID) -> str:
    return jwt.encode({"sub": str(user_id)}, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _seed_product(session: AsyncSession, category: Category) -> Product:
    product = Product(
        seller_id=uuid.uuid4(),
        category_id=category.id,
        title="iPhone 15 Pro Max",
        description="Flagship",
        slug=f"iphone-{uuid.uuid4().hex[:6]}",
        status=ProductStatus.MODERATED,
    )
    session.add(product)
    await session.commit()
    await session.refresh(product)
    return product


async def _seed_sku(session: AsyncSession, product: Product, *, active_quantity: int = 10) -> SKU:
    sku = SKU(
        product_id=product.id,
        name="256GB Black",
        price=1000,
        cost_price=900,
        discount=0,
        image="/s3/p.jpg",
        active_quantity=active_quantity,
        reserved_quantity=0,
    )
    session.add(sku)
    await session.commit()
    await session.refresh(sku)
    return sku


async def _checkout(
    client: AsyncClient, token: str, sku: SKU, quantity: int, prepare_checkout
) -> dict:
    body = await prepare_checkout(token, [(sku, quantity)])
    response = await client.post(
        "/api/v1/orders",
        headers={**_auth(token), "Idempotency-Key": str(uuid.uuid4())},
        json=body,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _get_order(session: AsyncSession, order_id: uuid.UUID) -> Order:
    result = await session.execute(
        select(Order).where(Order.id == order_id).options(selectinload(Order.items))
    )
    return result.scalar_one()


class TestCancelHappyPath:
    @pytest.mark.asyncio
    async def test_cancel_paid_order_transitions_to_cancelled(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        prepare_checkout,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product, active_quantity=10)
        order = await _checkout(client, valid_token, sku, 2, prepare_checkout)
        order_id = uuid.UUID(order["id"])

        await session.refresh(sku)
        assert sku.active_quantity == 8
        assert sku.reserved_quantity == 2

        response = await client.post(
            f"/api/v1/orders/{order_id}/cancel",
            headers=_auth(valid_token),
            json={"reason": "Изменились планы"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "CANCELLED"
        assert data["address"] == order["address"]
        assert data["cancel_reason"] == "Изменились планы"
        assert "number" not in data

        # Резерв освобождён.
        await session.refresh(sku)
        assert sku.active_quantity == 10
        assert sku.reserved_quantity == 0

    @pytest.mark.asyncio
    async def test_cancel_freezes_order_status(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        prepare_checkout,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product, active_quantity=5)
        order = await _checkout(client, valid_token, sku, 1, prepare_checkout)
        order_id = uuid.UUID(order["id"])

        response = await client.post(
            f"/api/v1/orders/{order_id}/cancel", headers=_auth(valid_token)
        )
        assert response.status_code == 200

        stored = await _get_order(session, order_id)
        assert stored.status == OrderStatus.CANCELLED


class TestCancelUnhappyPath:
    @pytest.mark.asyncio
    async def test_unreserve_failure_transitions_to_cancel_pending(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        prepare_checkout,
        monkeypatch: pytest.MonkeyPatch,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product, active_quantity=10)
        order = await _checkout(client, valid_token, sku, 2, prepare_checkout)
        order_id = uuid.UUID(order["id"])

        await session.refresh(sku)
        assert sku.active_quantity == 8
        assert sku.reserved_quantity == 2

        monkeypatch.setattr(settings, "b2b_unavailable", True)
        response = await client.post(
            f"/api/v1/orders/{order_id}/cancel", headers=_auth(valid_token)
        )

        assert response.status_code == 200
        assert response.json()["status"] == "CANCEL_PENDING"
        assert response.json()["address"] == order["address"]

        # Резерв НЕ тронут (освободится при async retry).
        await session.refresh(sku)
        assert sku.active_quantity == 8
        assert sku.reserved_quantity == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "forbidden_status",
        [
            OrderStatus.DELIVERED,
            OrderStatus.CANCELLED,
            OrderStatus.CANCEL_PENDING,
        ],
    )
    async def test_cancel_forbidden_status_returns_409(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        prepare_checkout,
        forbidden_status,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product, active_quantity=10)
        order = await _checkout(client, valid_token, sku, 1, prepare_checkout)
        order_id = uuid.UUID(order["id"])

        stored = await _get_order(session, order_id)
        stored.status = forbidden_status
        await session.commit()

        response = await client.post(
            f"/api/v1/orders/{order_id}/cancel", headers=_auth(valid_token)
        )

        assert response.status_code == 409
        data = response.json()
        assert data["code"] == "CANCEL_NOT_ALLOWED"
        assert data["current_status"] == forbidden_status.value
        await session.refresh(sku)
        assert (sku.active_quantity, sku.reserved_quantity) == (9, 1)

    @pytest.mark.asyncio
    async def test_other_user_order_returns_404(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        prepare_checkout,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product, active_quantity=10)
        order = await _checkout(client, valid_token, sku, 1, prepare_checkout)
        order_id = uuid.UUID(order["id"])

        other_token = _token(uuid.uuid4())
        response = await client.post(
            f"/api/v1/orders/{order_id}/cancel", headers=_auth(other_token)
        )

        assert response.status_code == 404
        assert response.json()["code"] == "ORDER_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_cancel_requires_auth_returns_401(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        prepare_checkout,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product, active_quantity=10)
        order = await _checkout(client, valid_token, sku, 1, prepare_checkout)
        order_id = uuid.UUID(order["id"])

        response = await client.post(f"/api/v1/orders/{order_id}/cancel")

        assert response.status_code == 401

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "allowed_status", [OrderStatus.CREATED, OrderStatus.ASSEMBLING, OrderStatus.DELIVERING]
    )
    async def test_cancel_additional_allowed_status_releases_reserve(
        self,
        client,
        session,
        test_category,
        valid_token,
        prepare_checkout,
        allowed_status,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product)
        original = await _checkout(client, valid_token, sku, 2, prepare_checkout)
        order_id = uuid.UUID(original["id"])
        order = await _get_order(session, order_id)
        order.status = allowed_status
        await session.commit()

        response = await client.post(
            f"/api/v1/orders/{order_id}/cancel", headers=_auth(valid_token)
        )
        assert response.status_code == 200
        assert response.json()["status"] == "CANCELLED"
        assert response.json()["address"] == original["address"]
        await session.refresh(sku)
        assert (sku.active_quantity, sku.reserved_quantity) == (10, 0)

    @pytest.mark.asyncio
    async def test_timeout_rolls_back_unreserve_then_retry_completes(
        self,
        client,
        session,
        test_category,
        valid_token,
        prepare_checkout,
        monkeypatch,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product)
        original = await _checkout(client, valid_token, sku, 2, prepare_checkout)
        order_id = uuid.UUID(original["id"])
        real_unreserve = InventoryService.unreserve

        async def unreserve_then_timeout(service, *args, **kwargs):
            await real_unreserve(service, *args, **kwargs)
            raise TimeoutError("B2B response timed out")

        with monkeypatch.context() as patch:
            patch.setattr(InventoryService, "unreserve", unreserve_then_timeout)
            response = await client.post(
                f"/api/v1/orders/{order_id}/cancel",
                headers=_auth(valid_token),
                json={"reason": "Отмена доставки"},
            )
        assert response.status_code == 200
        assert response.json()["status"] == "CANCEL_PENDING"
        await session.refresh(sku)
        assert (sku.active_quantity, sku.reserved_quantity) == (8, 2)
        operation = select(ReserveOperation).where(ReserveOperation.operation_type == "unreserve")
        assert await session.scalar(operation) is None
        pending = await _get_order(session, order_id)
        assert pending.cancel_retry_attempts == 1
        assert pending.cancel_retry_at is not None

        pending.cancel_retry_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
        sessions = async_sessionmaker(session.bind, expire_on_commit=False)
        async with sessions() as worker_session:
            await OrderService(worker_session).retry_pending_cancellations()
            await worker_session.commit()
        async with sessions() as worker_session:
            await OrderService(worker_session).retry_pending_cancellations()
            await worker_session.commit()

        await session.refresh(pending)
        await session.refresh(sku)
        assert pending.status == OrderStatus.CANCELLED
        assert pending.cancel_retry_at is None
        assert pending.cancel_reason == "Отмена доставки"
        assert (sku.active_quantity, sku.reserved_quantity) == (10, 0)
        assert len((await session.scalars(operation)).all()) == 1

    @pytest.mark.asyncio
    async def test_legacy_order_address_is_serialized_as_object(
        self,
        client,
        session,
        test_category,
        valid_token,
        prepare_checkout,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product)
        original = await _checkout(client, valid_token, sku, 1, prepare_checkout)
        order_id = uuid.UUID(original["id"])
        order = await _get_order(session, order_id)
        order.address_snapshot = None
        order.payment_method_snapshot = None
        order.delivery_address = "Старый адрес, 15"
        await session.commit()

        response = await client.post(
            f"/api/v1/orders/{order_id}/cancel", headers=_auth(valid_token)
        )
        assert response.status_code == 200
        address = response.json()["address"]
        assert {"id", "country", "city", "street", "building", "created_at"} <= address.keys()
        assert address["street"] == "Старый адрес, 15"
        assert "payment_method" not in response.json()

    @pytest.mark.asyncio
    async def test_interleaved_cancellations_release_stock_once(
        self,
        client,
        tmp_path,
        valid_token,
        prepare_checkout,
        monkeypatch,
    ):
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cancel.sqlite'}")
        first_ready = asyncio.Event()
        second_claim_started = asyncio.Event()

        class ConcurrentSession(AsyncSession):
            async def scalar(self, statement, *args, **kwargs):
                if self.info.get("request") == "second" and getattr(statement, "is_update", False):
                    second_claim_started.set()
                return await super().scalar(statement, *args, **kwargs)

        sessions = async_sessionmaker(engine, class_=ConcurrentSession, expire_on_commit=False)

        async def request_session(x_test_request: str | None = Header(default=None)):
            async with sessions(info={"request": x_test_request}) as request_db:
                yield request_db

        original_unreserve = InventoryService.unreserve
        inventory_calls = []

        async def overlapping_unreserve(service, *args, **kwargs):
            inventory_calls.append(service.session.info["request"])
            if service.session.info["request"] == "first":
                first_ready.set()
                await asyncio.wait_for(second_claim_started.wait(), timeout=10)
            else:
                raise TimeoutError("A duplicate must not try unreserve")
            return await original_unreserve(service, *args, **kwargs)

        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with sessions() as seed:
                category = Category(name="Phones", path="/phones", level=0, is_active=True)
                seed.add(category)
                await seed.flush()
                product = await _seed_product(seed, category)
                sku = await _seed_sku(seed, product, active_quantity=1)

            app.dependency_overrides[get_session] = request_session
            original = await _checkout(client, valid_token, sku, 1, prepare_checkout)
            order_id = uuid.UUID(original["id"])
            monkeypatch.setattr(InventoryService, "unreserve", overlapping_unreserve)
            path = f"/api/v1/orders/{order_id}/cancel"
            headers = _auth(valid_token)
            async with asyncio.TaskGroup() as requests:
                first = requests.create_task(
                    client.post(
                        path,
                        headers=headers | {"X-Test-Request": "first"},
                    )
                )
                await asyncio.wait_for(first_ready.wait(), timeout=10)
                second = requests.create_task(
                    client.post(
                        path,
                        headers=headers | {"X-Test-Request": "second"},
                    )
                )

            assert first.result().status_code == 200
            assert second.result().status_code == 409
            assert second.result().json()["current_status"] == "CANCELLED"
            assert inventory_calls == ["first"]
            async with sessions() as verification:
                stored = await _get_order(verification, order_id)
                stock = await verification.get(SKU, sku.id)
                assert stored.status == OrderStatus.CANCELLED
                assert (stock.active_quantity, stock.reserved_quantity) == (1, 0)
        finally:
            app.dependency_overrides.pop(get_session, None)
            await engine.dispose()
