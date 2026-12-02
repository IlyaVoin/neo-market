import asyncio
import uuid

import pytest
from fastapi import Header
from httpx import AsyncClient
from jose import jwt
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.config import settings
from src.database import Base, get_session
from src.main import app
from src.models import SKU, Category, OutboxEvent, Product, ProductStatus
from src.models.order import Order, OrderItem
from src.services.inventory_service import InventoryService


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _seed_product(
    session: AsyncSession,
    category: Category,
    *,
    title: str = "iPhone 15 Pro Max",
    status: ProductStatus = ProductStatus.MODERATED,
    deleted: bool = False,
) -> Product:
    product = Product(
        seller_id=uuid.uuid4(),
        category_id=category.id,
        title=title,
        description="Flagship",
        slug=f"{title}-{uuid.uuid4().hex[:6]}",
        status=status,
        deleted=deleted,
    )
    session.add(product)
    await session.commit()
    await session.refresh(product)
    return product


async def _seed_sku(
    session: AsyncSession,
    product: Product,
    *,
    name: str = "256GB Black",
    price: int = 1000,
    active_quantity: int = 10,
) -> SKU:
    sku = SKU(
        product_id=product.id,
        name=name,
        price=price,
        cost_price=price - 100,
        discount=0,
        image="/s3/p.jpg",
        active_quantity=active_quantity,
        reserved_quantity=0,
    )
    session.add(sku)
    await session.commit()
    await session.refresh(sku)
    return sku


async def _count_orders(session: AsyncSession) -> int:
    result = await session.execute(select(func.count(Order.id)))
    return int(result.scalar_one())


class TestCheckoutHappyPath:
    @pytest.mark.asyncio
    async def test_checkout_creates_paid_order_with_fixed_prices(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        prepare_checkout,
    ):
        product = await _seed_product(session, test_category)
        sku1 = await _seed_sku(session, product, name="256GB Black", price=12999000, active_quantity=5)
        sku2 = await _seed_sku(session, product, name="512GB White", price=14999000, active_quantity=3)
        key = str(uuid.uuid4())
        body = await prepare_checkout(valid_token, [(sku1, 2), (sku2, 1)])
        body["items_snapshot"] = [
            {"sku_id": str(sku1.id), "quantity": 2, "unit_price": sku1.price},
            {"sku_id": str(sku2.id), "quantity": 1, "unit_price": sku2.price},
        ]

        response = await client.post(
            "/api/v1/orders",
            headers={**_auth(valid_token), "Idempotency-Key": key},
            json=body | {"comment": "Позвоните перед доставкой"},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["status"] == "PAID"
        assert data["buyer_id"]
        assert data["total_amount"] == 12999000 * 2 + 14999000
        assert data["subtotal"] == data["total_amount"]
        assert data["address"]["id"] == body["address_id"]
        assert data["address"]["city"] == "Екатеринбург"
        assert {"id", "country", "city", "street", "building", "created_at"} <= data["address"].keys()
        assert data["payment_method"]["id"] == body["payment_method_id"]
        assert data["comment"] == "Позвоните перед доставкой"

        items = {i["sku_id"]: i for i in data["items"]}
        assert items[str(sku1.id)]["unit_price"] == 12999000
        assert items[str(sku1.id)]["line_total"] == 12999000 * 2
        assert items[str(sku1.id)]["product_title"] == "iPhone 15 Pro Max"
        assert items[str(sku1.id)]["sku_name"] == "256GB Black"

        # Резерв списан со склада.
        await session.refresh(sku1)
        await session.refresh(sku2)
        assert sku1.active_quantity == 3
        assert sku1.reserved_quantity == 2

    @pytest.mark.asyncio
    async def test_checkout_freezes_price_even_if_sku_price_changes(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        prepare_checkout,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product, price=1000, active_quantity=5)
        key = str(uuid.uuid4())
        body = await prepare_checkout(valid_token, [(sku, 1)])

        response = await client.post(
            "/api/v1/orders",
            headers={**_auth(valid_token), "Idempotency-Key": key},
            json=body,
        )
        assert response.status_code == 201
        assert response.json()["items"][0]["unit_price"] == 1000

        # Продавец поднимает цену уже после покупки.
        sku.price = 5000
        await session.commit()

        result = await session.execute(
            select(OrderItem.unit_price).where(OrderItem.sku_id == sku.id)
        )
        assert result.scalar_one() == 1000


class TestCheckoutUnhappyPath:
    @pytest.mark.asyncio
    async def test_partial_reserve_failure_returns_409(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        prepare_checkout,
    ):
        product = await _seed_product(session, test_category)
        ok_sku = await _seed_sku(session, product, name="ok", active_quantity=5)
        empty_sku = await _seed_sku(session, product, name="empty", active_quantity=1)
        empty_id = empty_sku.id
        body = await prepare_checkout(valid_token, [(ok_sku, 2), (empty_sku, 1)])
        empty_sku.active_quantity = 0
        await session.commit()

        response = await client.post(
            "/api/v1/orders",
            headers={**_auth(valid_token), "Idempotency-Key": str(uuid.uuid4())},
            json=body,
        )

        assert response.status_code == 409
        data = response.json()
        assert data["code"] == "RESERVE_FAILED"
        failed_ids = {f["sku_id"] for f in data["failed_items"]}
        assert str(empty_id) in failed_ids

        # All-or-nothing: запас успешного SKU не изменился, заказа нет.
        await session.refresh(ok_sku)
        assert ok_sku.active_quantity == 5
        assert ok_sku.reserved_quantity == 0
        assert await _count_orders(session) == 0

    @pytest.mark.asyncio
    async def test_idempotency_returns_existing_order(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        prepare_checkout,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product, active_quantity=10)
        key = str(uuid.uuid4())
        body = await prepare_checkout(valid_token, [(sku, 2)])

        first = await client.post(
            "/api/v1/orders",
            headers={**_auth(valid_token), "Idempotency-Key": key},
            json=body,
        )
        assert first.status_code == 201
        first_order_id = first.json()["id"]

        second = await client.post(
            "/api/v1/orders",
            headers={**_auth(valid_token), "Idempotency-Key": key},
            json=body,
        )
        assert second.status_code == 201
        assert second.json()["id"] == first_order_id

        # Ровно один заказ, склад списан один раз.
        assert await _count_orders(session) == 1
        await session.refresh(sku)
        assert sku.active_quantity == 8
        assert sku.reserved_quantity == 2

    @pytest.mark.asyncio
    async def test_b2b_unavailable_returns_503(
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
        body = await prepare_checkout(valid_token, [(sku, 1)])
        monkeypatch.setattr(settings, "b2b_unavailable", True)

        response = await client.post(
            "/api/v1/orders",
            headers={**_auth(valid_token), "Idempotency-Key": str(uuid.uuid4())},
            json=body,
        )

        assert response.status_code == 503
        assert response.json()["code"] == "B2B_UNAVAILABLE"
        assert await _count_orders(session) == 0


class TestCheckoutValidation:
    @pytest.mark.asyncio
    async def test_checkout_requires_idempotency_key_returns_400(self, client, valid_token, prepare_checkout):
        body = await prepare_checkout(valid_token)
        response = await client.post("/api/v1/orders", headers=_auth(valid_token), json=body)
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_checkout_empty_cart_returns_400(self, client, valid_token, prepare_checkout):
        body = await prepare_checkout(valid_token)
        response = await client.post(
            "/api/v1/orders", headers={**_auth(valid_token), "Idempotency-Key": str(uuid.uuid4())},
            json=body,
        )
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_REQUEST"

    @pytest.mark.asyncio
    async def test_checkout_rejects_snapshot_without_price(self, client, valid_token, prepare_checkout):
        body = await prepare_checkout(valid_token)
        response = await client.post(
            "/api/v1/orders", headers={**_auth(valid_token), "Idempotency-Key": str(uuid.uuid4())},
            json=body | {"items_snapshot": [{"sku_id": str(uuid.uuid4()), "quantity": 1}]},
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_checkout_requires_auth_returns_401(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
    ):
        response = await client.post(
            "/api/v1/orders",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json={"address_id": str(uuid.uuid4()), "payment_method_id": str(uuid.uuid4())},
        )
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_checkout_body_mismatch_returns_409(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        prepare_checkout,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product)
        key = str(uuid.uuid4())
        body = await prepare_checkout(valid_token, [(sku, 1)])

        first = await client.post(
            "/api/v1/orders",
            headers={**_auth(valid_token), "Idempotency-Key": key},
            json=body | {"comment": "Первый комментарий"},
        )
        assert first.status_code == 201

        second = await client.post(
            "/api/v1/orders",
            headers={**_auth(valid_token), "Idempotency-Key": key},
            json=body | {"comment": "Другой комментарий"},
        )
        assert second.status_code == 409
        assert second.json()["code"] == "INVALID_REQUEST"


    @pytest.mark.asyncio
    @pytest.mark.parametrize("changed", ["price", "quantity", "removed"])
    async def test_snapshot_mismatch_returns_cart_validation(
        self, client, session, test_category, valid_token, prepare_checkout, changed,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product, price=1000)
        sku_id = str(sku.id)
        body = await prepare_checkout(valid_token, [(sku, 2)])
        headers = _auth(valid_token)
        if changed == "price":
            sku.price = 1300
            await session.commit()
        elif changed == "quantity":
            assert (await client.patch(
                f"/api/v1/cart/items/{sku_id}", json={"quantity": 1}, headers=headers,
            )).status_code == 200
        else:
            assert (await client.delete(f"/api/v1/cart/items/{sku_id}", headers=headers)).status_code == 200

        body["items_snapshot"] = [{"sku_id": sku_id, "quantity": 2, "unit_price": 1000}]
        response = await client.post(
            "/api/v1/orders", json=body, headers=headers | {"Idempotency-Key": str(uuid.uuid4())},
        )
        assert response.status_code == 422
        data = response.json()
        assert set(data) == {"is_valid", "cart", "issues"}
        assert data["is_valid"] is False
        assert data["cart"] == (await client.get("/api/v1/cart", headers=headers)).json()
        assert data["issues"][0]["sku_id"] == sku_id
        assert data["issues"][0]["type"] == ("PRICE_CHANGED" if changed == "price" else "QUANTITY_REDUCED")
        await session.refresh(sku)
        assert (sku.active_quantity, sku.reserved_quantity) == (10, 0)
        assert await _count_orders(session) == 0

    @pytest.mark.asyncio
    async def test_replay_when_b2b_down_and_cart_cleared_is_owner_only(
        self, client, session, test_category, valid_token, prepare_checkout, monkeypatch,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product, active_quantity=1)
        body = await prepare_checkout(valid_token, [(sku, 1)])
        key = {"Idempotency-Key": str(uuid.uuid4())}
        headers = _auth(valid_token) | key
        first = await client.post("/api/v1/orders", json=body, headers=headers)
        assert first.status_code == 201
        assert (await client.delete("/api/v1/cart", headers=headers)).status_code == 204
        monkeypatch.setattr(settings, "b2b_unavailable", True)
        replay = await client.post("/api/v1/orders", json=body, headers=headers)
        assert replay.status_code == 201
        assert replay.json() == first.json()

        other_token = jwt.encode({"sub": str(uuid.uuid4())}, settings.jwt_secret, algorithm=settings.jwt_algorithm)
        denied = await client.post("/api/v1/orders", json=body, headers=_auth(other_token) | key)
        assert denied.status_code == 409
        assert "address" not in denied.json()
        assert await _count_orders(session) == 1


    @pytest.mark.asyncio
    @pytest.mark.parametrize("foreign_field", ["address_id", "payment_method_id"])
    async def test_checkout_requires_owned_address_and_payment(
        self, client, session, test_category, valid_token, prepare_checkout, foreign_field,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product, active_quantity=1)
        body = await prepare_checkout(valid_token, [(sku, 1)])
        other = jwt.encode({"sub": str(uuid.uuid4())}, settings.jwt_secret, algorithm=settings.jwt_algorithm)
        foreign = await prepare_checkout(other)
        response = await client.post(
            "/api/v1/orders",
            json=body | {foreign_field: foreign[foreign_field]},
            headers=_auth(valid_token) | {"Idempotency-Key": str(uuid.uuid4())},
        )
        assert response.status_code == 400
        assert await _count_orders(session) == 0
        await session.refresh(sku)
        assert sku.active_quantity == 1

    @pytest.mark.asyncio
    async def test_concurrent_checkout_replays_one_order(
        self, client, tmp_path, valid_token, prepare_checkout,
    ):
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'checkout.sqlite'}")
        first_ready = asyncio.Event()
        second_claim_started = asyncio.Event()

        class ConcurrentSession(AsyncSession):
            async def commit(self):
                if self.info.get("request") == "first":
                    first_ready.set()
                    await asyncio.wait_for(second_claim_started.wait(), timeout=10)
                await super().commit()

            async def scalar(self, statement, *args, **kwargs):
                if self.info.get("request") == "second" and getattr(statement, "is_insert", False):
                    second_claim_started.set()
                return await super().scalar(statement, *args, **kwargs)

        sessions = async_sessionmaker(engine, class_=ConcurrentSession, expire_on_commit=False)

        async def request_session(x_test_request: str | None = Header(default=None)):
            async with sessions(info={"request": x_test_request}) as session:
                yield session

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
            body = await prepare_checkout(valid_token, [(sku, 1)])
            headers = _auth(valid_token) | {"Idempotency-Key": str(uuid.uuid4())}
            async with asyncio.TaskGroup() as requests:
                first = requests.create_task(client.post(
                    "/api/v1/orders", json=body, headers=headers | {"X-Test-Request": "first"},
                ))
                await asyncio.wait_for(first_ready.wait(), timeout=10)
                second = requests.create_task(client.post(
                    "/api/v1/orders", json=body, headers=headers | {"X-Test-Request": "second"},
                ))

            assert second_claim_started.is_set()
            assert first.result().status_code == second.result().status_code == 201
            assert first.result().json() == second.result().json()
            async with sessions() as verification:
                stored = await verification.get(SKU, sku.id)
                assert (stored.active_quantity, stored.reserved_quantity) == (0, 1)
                assert await _count_orders(verification) == 1
                assert (await verification.scalar(select(func.count(OutboxEvent.id)))) == 1
        finally:
            app.dependency_overrides.pop(get_session, None)
            await engine.dispose()

    @pytest.mark.asyncio
    async def test_price_change_during_reserve_rolls_back_order_stock_and_event(
        self, client, session, test_category, valid_token, prepare_checkout, monkeypatch,
    ):
        product = await _seed_product(session, test_category)
        sku = await _seed_sku(session, product, price=1000, active_quantity=1)
        sku_id = sku.id
        body = await prepare_checkout(valid_token, [(sku, 1)])
        body["items_snapshot"] = [{"sku_id": str(sku_id), "quantity": 1, "unit_price": 1000}]
        original_reserve = InventoryService.reserve

        async def reserve_at_new_price(service, *args, **kwargs):
            current_sku = await service.session.get(SKU, sku_id)
            current_sku.price = 1100
            return await original_reserve(service, *args, **kwargs)

        monkeypatch.setattr(InventoryService, "reserve", reserve_at_new_price)
        response = await client.post(
            "/api/v1/orders",
            json=body,
            headers=_auth(valid_token) | {"Idempotency-Key": str(uuid.uuid4())},
        )
        assert response.status_code == 422
        assert response.json()["issues"][0]["type"] == "PRICE_CHANGED"
        assert response.json()["cart"]["items"][0]["unit_price"] == 1100
        await session.refresh(sku)
        assert (sku.active_quantity, sku.reserved_quantity) == (1, 0)
        assert await _count_orders(session) == 0
        assert (await session.scalar(select(func.count(OutboxEvent.id)))) == 0
