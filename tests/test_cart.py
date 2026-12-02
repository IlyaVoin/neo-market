import uuid

import pytest
from httpx import AsyncClient
from jose import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.models import SKU, CartItem, Category, Product, ProductStatus


def _buyer_headers(user_id: uuid.UUID) -> dict:
    token = jwt.encode(
        {"sub": str(user_id)}, settings.jwt_secret, algorithm=settings.jwt_algorithm
    )
    return {"Authorization": f"Bearer {token}"}


async def _seed_sku(
    session: AsyncSession,
    category: Category,
    active_quantity: int,
    price: int = 12999000,
) -> SKU:
    product = Product(
        seller_id=uuid.uuid4(),
        category_id=category.id,
        title="iPhone 15 Pro Max",
        description="Flagship",
        slug=f"iphone-{uuid.uuid4().hex[:8]}",
        status=ProductStatus.MODERATED,
    )
    session.add(product)
    await session.commit()
    await session.refresh(product)

    sku = SKU(
        product_id=product.id,
        name="256GB Black",
        price=price,
        cost_price=9500000,
        discount=0,
        image="/s3/iphone15-black-256.jpg",
        active_quantity=active_quantity,
        reserved_quantity=0,
    )
    session.add(sku)
    await session.commit()
    await session.refresh(sku)
    return sku


class TestCartHappyPath:
    @pytest.mark.asyncio
    async def test_add_sku_increments_quantity_if_already_in_cart(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
    ):
        sku = await _seed_sku(session, test_category, active_quantity=10)
        sku_id = str(sku.id)
        headers = {"X-Session-Id": str(uuid.uuid4())}

        first = await client.post(
            "/api/v1/cart/items", json={"sku_id": sku_id, "quantity": 2}, headers=headers
        )
        assert first.status_code == 200
        assert first.json()["items"][0]["quantity"] == 2

        second = await client.post(
            "/api/v1/cart/items", json={"sku_id": sku_id, "quantity": 3}, headers=headers
        )
        assert second.status_code == 200
        assert second.json()["items"][0]["quantity"] == 5

        cart = await client.get("/api/v1/cart", headers=headers)
        items = cart.json()["items"]
        assert len(items) == 1
        assert items[0]["quantity"] == 5

        boundary = await client.post(
            "/api/v1/cart/items", json={"sku_id": sku_id, "quantity": 5}, headers=headers
        )
        assert boundary.status_code == 200
        assert boundary.json()["items_count"] == 10
        overflow = await client.post(
            "/api/v1/cart/items", json={"sku_id": sku_id, "quantity": 1}, headers=headers
        )
        assert overflow.status_code == 409
        assert (await client.get("/api/v1/cart", headers=headers)).json()["items_count"] == 10
        await session.refresh(sku)
        assert (sku.active_quantity, sku.reserved_quantity) == (10, 0)

    @pytest.mark.asyncio
    async def test_get_cart_enriched_with_b2b_data(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
    ):
        sku = await _seed_sku(session, test_category, active_quantity=10, price=5000000)
        sku_id = str(sku.id)
        headers = {"X-Session-Id": str(uuid.uuid4())}

        await client.post(
            "/api/v1/cart/items", json={"sku_id": sku_id, "quantity": 3}, headers=headers
        )

        sku.price = 4000000
        await session.commit()

        cart = await client.get("/api/v1/cart", headers=headers)
        assert cart.status_code == 200
        data = cart.json()
        item = data["items"][0]
        # Данные берутся из B2B, не из БД корзины.
        assert item["name"] == "iPhone 15 Pro Max — 256GB Black"
        assert item["sku_id"] == sku_id
        assert item["product_id"] == str(sku.product_id)
        assert item["unit_price"] == 4000000
        assert item["image"] == {"id": sku_id, "url": "/s3/iphone15-black-256.jpg", "ordering": 0}
        assert item["is_available"] is True
        assert item["available_quantity"] == 10
        assert item.get("unavailable_reason") is None
        assert item["line_total"] == 4000000 * 3
        assert data["subtotal"] == data["summary"]["total_amount"] == 4000000 * 3
        assert data["items_count"] == 3
        assert data["is_valid"] is True
        assert data["summary"]["checkout_ready"] is True
        assert data["checkout_payload"]["items"] == [{"sku_id": sku_id, "quantity": 3}]


class TestCartUnavailable:
    @pytest.mark.asyncio
    async def test_unavailable_sku_shown_with_reason(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
    ):
        sku = await _seed_sku(session, test_category, active_quantity=5)
        sku_id = str(sku.id)
        headers = {"X-Session-Id": str(uuid.uuid4())}

        await client.post(
            "/api/v1/cart/items", json={"sku_id": sku_id, "quantity": 2}, headers=headers
        )

        # Остаток упал до нуля после добавления.
        sku.active_quantity = 0
        await session.commit()

        cart = await client.get("/api/v1/cart", headers=headers)
        data = cart.json()
        item = data["items"][0]
        assert item["is_available"] is False
        assert item["unavailable_reason"] == "OUT_OF_STOCK"
        assert item["line_total"] == 0
        assert data["summary"]["total_amount"] == 0
        assert data["summary"]["unavailable_count"] == 1
        assert data["summary"]["checkout_ready"] is False
        assert data["checkout_payload"]["items"] == []
        assert data["items_count"] == 2
        assert data["subtotal"] == 0
        assert data["is_valid"] is False

        validation = await client.post("/api/v1/cart/validate", headers=headers)
        assert validation.status_code == 200
        assert validation.json() == {
            "is_valid": False,
            "cart": data,
            "issues": [{"sku_id": sku_id, "type": "OUT_OF_STOCK", "message": "Товар недоступен"}],
        }


class TestCartMerge:
    @pytest.mark.asyncio
    async def test_guest_cart_merged_on_login(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
    ):
        sku_a = await _seed_sku(session, test_category, active_quantity=10)
        sku_b = await _seed_sku(session, test_category, active_quantity=10)
        sku_a_id, sku_b_id = str(sku_a.id), str(sku_b.id)

        credentials = {"email": "buyer@example.com", "password": "buyer-password"}
        registration = await client.post(
            "/api/v1/auth/register", json=credentials | {"first_name": "Анна"},
        )
        assert registration.status_code == 201
        registered = registration.json()
        user_id = uuid.UUID(registered["user_id"])
        session_id = str(uuid.uuid4())
        guest_headers = {"X-Session-Id": session_id}

        # Гость: sku_a x2, sku_b x1.
        await client.post(
            "/api/v1/cart/items",
            json={"sku_id": sku_a_id, "quantity": 2},
            headers=guest_headers,
        )
        await client.post(
            "/api/v1/cart/items",
            json={"sku_id": sku_b_id, "quantity": 1},
            headers=guest_headers,
        )

        # Авторизованный уже имеет sku_a x5.
        await client.post(
            "/api/v1/cart/items",
            json={"sku_id": sku_a_id, "quantity": 5},
            headers=_buyer_headers(user_id),
        )

        auth_headers = {"Authorization": f"Bearer {registered['access_token']}"}
        before = await client.get(
            "/api/v1/cart", headers=auth_headers | {"X-Session-Id": session_id},
        )
        assert {i["sku_id"]: i["quantity"] for i in before.json()["items"]} == {sku_a_id: 5}
        guest = await client.get("/api/v1/cart", headers=guest_headers)
        assert {i["sku_id"]: i["quantity"] for i in guest.json()["items"]} == {sku_a_id: 2, sku_b_id: 1}

        bad_login = await client.post(
            "/api/v1/auth/login", json=credentials | {"password": "wrong-password"},
            headers=guest_headers,
        )
        assert bad_login.status_code == 401
        assert (await client.get("/api/v1/cart", headers=guest_headers)).json()["items_count"] == 3

        login = await client.post("/api/v1/auth/login", json=credentials, headers=guest_headers)
        assert login.status_code == 200
        assert login.json()["user_id"] == str(user_id)
        login_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        merged = await client.get("/api/v1/cart", headers=login_headers)
        assert merged.status_code == 200
        assert {i["sku_id"]: i["quantity"] for i in merged.json()["items"]} == {
            sku_a_id: 5, sku_b_id: 1,
        }
        refresh = await client.post(
            "/api/v1/auth/refresh", json={"refresh_token": login.json()["refresh_token"]},
        )
        assert refresh.status_code == 200
        assert refresh.json()["user_id"] == str(user_id)

        refresh_headers = {"Authorization": f"Bearer {login.json()['refresh_token']}"}
        assert (await client.get("/api/v1/cart", headers=refresh_headers)).status_code == 401
        assert (await client.get("/api/v1/products", headers=login_headers)).status_code == 401

        guest_left = (
            await session.execute(select(CartItem).where(CartItem.session_id == session_id))
        ).scalars().all()
        assert guest_left == []


    @pytest.mark.asyncio
    async def test_explicit_merge_requires_jwt_and_uses_max(
        self, client, session, test_category,
    ):
        sku = await _seed_sku(session, test_category, active_quantity=10)
        sku_id = str(sku.id)
        guest_headers = {"X-Session-Id": str(uuid.uuid4())}
        buyer_headers = _buyer_headers(uuid.uuid4())
        for headers, quantity in ((guest_headers, 4), (buyer_headers, 1)):
            response = await client.post(
                "/api/v1/cart/items", json={"sku_id": sku_id, "quantity": quantity}, headers=headers,
            )
            assert response.status_code == 200

        denied = await client.post("/api/v1/cart/merge", headers=guest_headers)
        assert denied.status_code == 401
        headers = buyer_headers | guest_headers
        for _ in range(2):
            merged = await client.post("/api/v1/cart/merge", headers=headers)
            assert merged.status_code == 200
            assert merged.json()["items_count"] == 4

        assert (await client.get("/api/v1/cart", headers=guest_headers)).json()["items"] == []


class TestCartEdgeCases:
    @pytest.mark.asyncio
    async def test_cross_identity_item_returns_404(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
    ):
        sku = await _seed_sku(session, test_category, active_quantity=10)
        owner_headers = {"X-Session-Id": str(uuid.uuid4())}
        add = await client.post(
            "/api/v1/cart/items",
            json={"sku_id": str(sku.id), "quantity": 1},
            headers=owner_headers,
        )
        assert add.status_code == 200
        sku_id = str(sku.id)

        intruder_headers = {"X-Session-Id": str(uuid.uuid4())}
        response = await client.delete(
            f"/api/v1/cart/items/{sku_id}", headers=intruder_headers
        )
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_clear_cart_empties(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
    ):
        sku = await _seed_sku(session, test_category, active_quantity=10)
        headers = {"X-Session-Id": str(uuid.uuid4())}
        await client.post(
            "/api/v1/cart/items",
            json={"sku_id": str(sku.id), "quantity": 1},
            headers=headers,
        )

        cleared = await client.delete("/api/v1/cart", headers=headers)
        assert cleared.status_code == 204

        cart = await client.get("/api/v1/cart", headers=headers)
        assert cart.json()["items"] == []
        assert cart.json()["items_count"] == cart.json()["subtotal"] == 0
        assert cart.json()["is_valid"] is True

    @pytest.mark.asyncio
    async def test_unauthenticated_returns_401(self, client: AsyncClient):
        response = await client.get("/api/v1/cart")
        assert response.status_code == 401


    @pytest.mark.asyncio
    async def test_patch_and_delete_by_sku_return_updated_cart(self, client, session, test_category):
        sku = await _seed_sku(session, test_category, active_quantity=5)
        headers = {"X-Session-Id": str(uuid.uuid4())}
        path = f"/api/v1/cart/items/{sku.id}"
        response = await client.post(
            "/api/v1/cart/items", json={"sku_id": str(sku.id), "quantity": 1}, headers=headers,
        )
        assert response.status_code == 200

        rejected = await client.patch(path, json={"quantity": 6}, headers=headers)
        assert rejected.status_code == 409
        updated = await client.patch(path, json={"quantity": 4}, headers=headers)
        assert updated.status_code == 200
        assert updated.json()["items_count"] == 4

        sku.active_quantity = 2
        await session.commit()
        validation = await client.post("/api/v1/cart/validate", headers=headers)
        assert validation.json()["is_valid"] is False
        assert validation.json()["issues"][0]["type"] == "QUANTITY_REDUCED"
        assert validation.json()["cart"]["items_count"] == 4
        assert validation.json()["issues"][0]["new_value"] == 2

        deleted = await client.delete(path, headers=headers)
        assert deleted.status_code == 200
        assert deleted.json()["items"] == []
        assert deleted.json()["subtotal"] == 0

    @pytest.mark.asyncio
    async def test_add_distinguishes_unavailable_sku_from_insufficient_stock(
        self, client, session, test_category,
    ):
        sku = await _seed_sku(session, test_category, active_quantity=1)
        sku_id = str(sku.id)
        headers = {"X-Session-Id": str(uuid.uuid4())}
        payload = {"sku_id": sku_id, "quantity": 2}
        result = await client.post("/api/v1/cart/items", json=payload, headers=headers)
        assert result.status_code == 409

        await session.refresh(sku)
        product = await session.get(Product, sku.product_id)
        product.status = ProductStatus.BLOCKED
        await session.commit()
        response = await client.post("/api/v1/cart/items", json=payload, headers=headers)
        assert response.status_code == 404
        assert (await client.get("/api/v1/cart", headers=headers)).json()["items"] == []

    @pytest.mark.asyncio
    async def test_deleted_sku_still_has_product_id_in_cart(self, client, session, test_category):
        sku = await _seed_sku(session, test_category, active_quantity=1)
        sku_id, product_id = str(sku.id), str(sku.product_id)
        headers = {"X-Session-Id": str(uuid.uuid4())}
        added = await client.post(
            "/api/v1/cart/items", json={"sku_id": sku_id, "quantity": 1}, headers=headers,
        )
        assert added.status_code == 200
        await session.delete(sku)
        await session.commit()

        response = await client.get("/api/v1/cart", headers=headers)
        assert response.status_code == 200
        item, = response.json()["items"]
        assert item["product_id"] == product_id
        assert item["is_available"] is False
        assert item["unavailable_reason"] == "PRODUCT_DELETED"
        assert response.json()["subtotal"] == 0
