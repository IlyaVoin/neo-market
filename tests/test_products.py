import uuid

import pytest
from httpx import AsyncClient
from jose import jwt
from sqlalchemy import select

from src.config import settings
from src.models import (
    SKU,
    Category,
    OutboxEvent,
    Product,
    ProductBlockingReason,
    ProductCharacteristic,
    ProductImage,
    ProductStatus,
)
from src.services.event_publisher import EventPublisher


class TestCreateProduct:
    @pytest.mark.asyncio
    async def test_create_product_returns_201_with_created_status(
        self,
        client: AsyncClient,
        valid_token: str,
        test_category: Category,
    ):
        response = await client.post(
            "/api/v1/products",
            json={
                "title": "iPhone 15 Pro Max",
                "description": "Latest Apple smartphone",
                "category_id": str(test_category.id),
                "images": [{"url": "/s3/iphone.jpg", "ordering": 0}],
                "characteristics": [{"name": "Brand", "value": "Apple"}],
            },
            headers={"Authorization": f"Bearer {valid_token}"},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["status"] == "CREATED"
        assert data["skus"] == []
        assert data["deleted"] is False
        assert data["blocking_reason_id"] is None
        assert data["moderator_comment"] is None
        assert data["title"] == "iPhone 15 Pro Max"
        assert data["description"] == "Latest Apple smartphone"
        assert data["category_id"] == str(test_category.id)
        assert len(data["images"]) == 1
        assert data["images"][0]["url"] == "/s3/iphone.jpg"
        assert data["images"][0]["ordering"] == 0
        assert len(data["characteristics"]) == 1
        assert data["characteristics"][0]["name"] == "Brand"
        assert data["characteristics"][0]["value"] == "Apple"

    @pytest.mark.asyncio
    async def test_seller_id_taken_from_jwt(
        self,
        client: AsyncClient,
        valid_token: str,
        test_category: Category,
        seller_id_from_token: uuid.UUID,
    ):
        different_seller_id = uuid.uuid4()

        response = await client.post(
            "/api/v1/products",
            json={
                "title": "Test Product",
                "description": "Test Description",
                "category_id": str(test_category.id),
                "images": [{"url": "/s3/test.jpg", "ordering": 0}],
            },
            headers={"Authorization": f"Bearer {valid_token}"},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["seller_id"] == str(seller_id_from_token)
        assert data["seller_id"] != str(different_seller_id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("optional_fields", "expected_slug"),
        [
            pytest.param({}, "test-product", id="missing-images"),
            pytest.param({"images": []}, "test-product", id="empty-images"),
            pytest.param({"slug": "custom-slug"}, "custom-slug", id="custom-slug"),
            pytest.param({"slug": None}, None, id="null-slug"),
            pytest.param({"slug": "x" * 256}, "x" * 256, id="long-slug"),
        ],
    )
    async def test_create_product_accepts_optional_images_and_slug(
        self,
        client: AsyncClient,
        valid_token: str,
        test_category: Category,
        optional_fields: dict,
        expected_slug: str | None,
    ):
        response = await client.post(
            "/api/v1/products",
            json={
                "title": "Test Product",
                "description": "Test Description",
                "category_id": str(test_category.id),
                **optional_fields,
            },
            headers={"Authorization": f"Bearer {valid_token}"},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["status"] == "CREATED"
        assert data["images"] == []
        assert data["skus"] == []
        assert data["slug"] == expected_slug

        saved = await client.get(
            f"/api/v1/products/{data['id']}",
            headers={"Authorization": f"Bearer {valid_token}"},
        )
        assert saved.status_code == 200
        assert saved.json()["slug"] == expected_slug

    @pytest.mark.asyncio
    async def test_missing_category_returns_400(
        self,
        client: AsyncClient,
        valid_token: str,
    ):
        response = await client.post(
            "/api/v1/products",
            json={
                "title": "Test Product",
                "description": "Test Description",
                "images": [{"url": "/s3/test.jpg", "ordering": 0}],
            },
            headers={"Authorization": f"Bearer {valid_token}"},
        )

        assert response.status_code == 400
        data = response.json()
        assert data["code"] == "INVALID_REQUEST"
        assert data["message"] == "Category not found"


class TestGetProduct:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [ProductStatus.CREATED, ProductStatus.ON_MODERATION])
    async def test_get_product_before_verdict(
        self, client, session, valid_token, seller_id_from_token, test_category, status,
    ):
        product = Product(
            seller_id=seller_id_from_token,
            category_id=test_category.id,
            title="Product before verdict",
            description="A product description",
            status=status,
        )
        session.add(product)
        await session.commit()

        response = await client.get(
            f"/api/v1/products/{product.id}",
            headers={"Authorization": f"Bearer {valid_token}"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == status.value
        assert data["blocked"] is False
        assert data["blocking_reason"] is None
        assert data["field_reports"] == []

    @pytest.mark.asyncio
    async def test_get_moderated_product_returns_full_payload(
        self,
        client: AsyncClient,
        session,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
        test_category: Category,
    ):
        product = Product(
            seller_id=seller_id_from_token,
            category_id=test_category.id,
            title="iPhone 15 Pro Max",
            description="Latest Apple smartphone",
            status=ProductStatus.MODERATED,
        )
        session.add(product)
        await session.flush()

        sku = SKU(
            product_id=product.id,
            name="iPhone 15 Pro Max 256GB",
            price=120000,
            cost_price=95000,
            discount=5,
            image="/s3/iphone.jpg",
            active_quantity=10,
            reserved_quantity=2,
        )
        session.add(sku)
        await session.commit()

        response = await client.get(
            f"/api/v1/products/{product.id}",
            headers={"Authorization": f"Bearer {valid_token}"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "MODERATED"
        assert data["blocked"] is False
        assert data["blocking_reason"] is None
        assert data["field_reports"] == []
        assert len(data["skus"]) == 1
        sku_data = data["skus"][0]
        assert sku_data["cost_price"] == 95000
        assert sku_data["reserved_quantity"] == 2
        assert sku_data["stock_quantity"] == 12
        assert sku_data["article"] is None
        assert sku_data["images"] == [{"id": str(sku.id), "url": "/s3/iphone.jpg", "ordering": 0}]
        assert "image" not in sku_data

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("hard_block", "comment", "expected_status"),
        [(False, "Replace the main photo", "BLOCKED"), (True, None, "HARD_BLOCKED")],
    )
    async def test_get_blocked_product_returns_blocking_reason_and_field_reports(
        self,
        client: AsyncClient,
        session,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
        test_category: Category,
        hard_block: bool,
        comment: str | None,
        expected_status: str,
    ):
        reason = ProductBlockingReason(code="INVALID_PHOTO", title="Incorrect product photo")
        product = Product(
            seller_id=seller_id_from_token,
            category_id=test_category.id,
            title="Blocked Product",
            description="Some description",
            status=ProductStatus.ON_MODERATION,
        )
        session.add_all([reason, product])
        await session.flush()
        sku = SKU(product_id=product.id, name="Red", price=9000, image="")
        session.add(sku)
        await session.commit()

        report = {"field_name": "images[0]", "sku_id": str(sku.id), "comment": "Shows another SKU"}
        event = {
            "idempotency_key": str(uuid.uuid4()),
            "product_id": str(product.id),
            "event_type": "BLOCKED",
            "occurred_at": "2026-03-15T14:30:00Z",
            "blocking_reason_id": str(reason.id),
            "hard_block": hard_block,
            "field_reports": [report],
        }
        if comment is not None:
            event["moderator_comment"] = comment

        verdict = await client.post(
            "/api/v1/moderation/events",
            json=event,
            headers={"X-Service-Key": settings.mod_to_b2b_key},
        )
        assert verdict.status_code == 204
        await session.refresh(product)
        assert product.blocking_reason_title == reason.title

        response = await client.get(
            f"/api/v1/products/{product.id}",
            headers={"Authorization": f"Bearer {valid_token}"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == expected_status
        assert data["blocked"] is True
        assert data["blocking_reason"] == {
            "id": str(reason.id), "title": reason.title, "comment": comment or "",
        }
        assert data["field_reports"] == [report]

    @pytest.mark.asyncio
    async def test_service_keys_return_public_skus_without_seller_data(
        self,
        client: AsyncClient,
        session,
        seller_id_from_token: uuid.UUID,
        test_category: Category,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(settings, "mod_to_b2b_key", "moderation-reader")
        monkeypatch.setattr(settings, "b2b_to_mod_key", "moderation-producer")
        monkeypatch.setattr(settings, "b2b_to_b2c_key", "catalog-reader")
        product = Product(
            seller_id=seller_id_from_token,
            category_id=test_category.id,
            title="Service card",
            description="A product description",
            status=ProductStatus.MODERATED,
        )
        session.add(product)
        await session.flush()
        images = [
            {"id": str(uuid.uuid4()), "url": "/front.jpg", "ordering": 0},
            {"id": str(uuid.uuid4()), "url": "/side.jpg", "ordering": 1},
        ]
        sku = SKU(
            product_id=product.id,
            name="Red",
            price=120000,
            cost_price=95000,
            article="RED-01",
            image="/front.jpg",
            images=images,
            active_quantity=10,
            reserved_quantity=2,
        )
        session.add(sku)
        await session.commit()

        path = f"/api/v1/products/{product.id}"
        for key in (settings.mod_to_b2b_key, settings.b2b_to_b2c_key):
            response = await client.get(path, headers={"X-Service-Key": key})
            assert response.status_code == 200
            data = response.json()
            assert "moderator_comment" not in data
            sku_data = data["skus"][0]
            assert sku_data["stock_quantity"] == 12
            assert sku_data["active_quantity"] == 10
            assert sku_data["article"] == "RED-01"
            assert sku_data["images"] == images
            assert {"cost_price", "reserved_quantity", "image"}.isdisjoint(sku_data)

        denied = await client.get(path, headers={"X-Service-Key": settings.b2b_to_mod_key})
        assert denied.status_code == 401

    @pytest.mark.asyncio
    async def test_get_others_product_returns_404(
        self,
        client: AsyncClient,
        session,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
        test_category: Category,
    ):
        product = Product(
            seller_id=seller_id_from_token,
            category_id=test_category.id,
            title="Other Seller Product",
            description="Some description",
        )
        session.add(product)
        await session.commit()

        other_token = create_other_token()
        response = await client.get(
            f"/api/v1/products/{product.id}",
            headers={"Authorization": f"Bearer {other_token}"},
        )

        assert response.status_code == 404
        data = response.json()
        assert data["code"] == "NOT_FOUND"
        assert data["message"] == "Product not found"

    @pytest.mark.asyncio
    async def test_get_nonexistent_returns_404(
        self,
        client: AsyncClient,
        valid_token: str,
    ):
        response = await client.get(
            f"/api/v1/products/{uuid.uuid4()}",
            headers={"Authorization": f"Bearer {valid_token}"},
        )

        assert response.status_code == 404
        data = response.json()
        assert data["code"] == "NOT_FOUND"
        assert data["message"] == "Product not found"


def create_other_token() -> str:
    return jwt.encode(
        {"sub": str(uuid.uuid4())},
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )


def _make_product(
    session,
    seller_id,
    category_id,
    *,
    status=ProductStatus.MODERATED,
    deleted=False,
    title="Catalog Product",
):
    product = Product(
        seller_id=seller_id,
        category_id=category_id,
        title=title,
        description="Description",
        status=status,
        deleted=deleted,
    )
    session.add(product)
    return product


def _make_sku(session, product, *, active_quantity=10, name="SKU", price=1000):
    sku = SKU(
        product_id=product.id,
        name=name,
        price=price,
        cost_price=800,
        discount=0,
        image="/s3/sku.jpg",
        active_quantity=active_quantity,
        reserved_quantity=0,
    )
    session.add(sku)
    return sku


class TestCatalogB2C:
    @pytest.mark.asyncio
    async def test_catalog_returns_moderated_in_stock_products(
        self,
        client: AsyncClient,
        session,
        seller_id_from_token: uuid.UUID,
        test_category: Category,
    ):
        p1 = _make_product(session, seller_id_from_token, test_category.id, title="In Stock")
        await session.flush()
        _make_sku(session, p1, active_quantity=5)
        p2 = _make_product(
            session, seller_id_from_token, test_category.id, status=ProductStatus.CREATED, title="Not Moderated"
        )
        await session.flush()
        _make_sku(session, p2, active_quantity=5)
        p3 = _make_product(
            session, seller_id_from_token, test_category.id, deleted=True, title="Deleted"
        )
        await session.flush()
        _make_sku(session, p3, active_quantity=5)
        p4 = _make_product(
            session, seller_id_from_token, test_category.id, title="Out of Stock"
        )
        await session.flush()
        _make_sku(session, p4, active_quantity=0)
        await session.commit()

        response = await client.get(
            "/api/v1/public/products",
            headers={"X-Service-Key": settings.b2b_to_b2c_key},
        )

        assert response.status_code == 200
        data = response.json()
        titles = [item["title"] for item in data["items"]]
        assert titles == ["In Stock"]
        assert data["total_count"] == 1

    @pytest.mark.asyncio
    async def test_catalog_excludes_hard_blocked(
        self,
        client: AsyncClient,
        session,
        seller_id_from_token: uuid.UUID,
        test_category: Category,
    ):
        p_ok = _make_product(session, seller_id_from_token, test_category.id, title="Visible")
        await session.flush()
        _make_sku(session, p_ok, active_quantity=3)
        p_blocked = _make_product(
            session,
            seller_id_from_token,
            test_category.id,
            status=ProductStatus.HARD_BLOCKED,
            title="Hard Blocked",
        )
        await session.flush()
        _make_sku(session, p_blocked, active_quantity=3)
        await session.commit()

        response = await client.get(
            "/api/v1/public/products",
            headers={"X-Service-Key": settings.b2b_to_b2c_key},
        )

        assert response.status_code == 200
        data = response.json()
        titles = [item["title"] for item in data["items"]]
        assert "Hard Blocked" not in titles
        assert titles == ["Visible"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path", "payload"),
        [
            ("GET", "/api/v1/public/products", None),
            ("POST", "/api/v1/public/products/batch", {"product_ids": []}),
        ],
    )
    async def test_catalog_missing_service_key_returns_401(
        self, client: AsyncClient, valid_token: str, method, path, payload,
    ):
        response = await client.request(
            method, path, json=payload, headers={"Authorization": f"Bearer {valid_token}"},
        )
        assert response.status_code == 401
        data = response.json()
        assert data["code"] == "UNAUTHORIZED"

    @pytest.mark.asyncio
    async def test_catalog_response_has_no_cost_price(
        self,
        client: AsyncClient,
        session,
        seller_id_from_token: uuid.UUID,
        test_category: Category,
    ):
        p = _make_product(session, seller_id_from_token, test_category.id, title="Safe Product")
        await session.flush()
        _make_sku(session, p, active_quantity=2)
        await session.commit()

        response = await client.get(
            "/api/v1/public/products",
            headers={"X-Service-Key": settings.b2b_to_b2c_key},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["items"]) == 1
        item = data["items"][0]
        assert "cost_price" not in item
        assert "reserved_quantity" not in item
        assert "seller_id" not in item
        assert "blocked" not in item
        assert item["min_price"] == 1000
        assert "skus" not in item

    @pytest.mark.asyncio
    async def test_batch_ids_returns_visible_subset(
        self,
        client: AsyncClient,
        session,
        seller_id_from_token: uuid.UUID,
        test_category: Category,
    ):
        p_visible = _make_product(session, seller_id_from_token, test_category.id, title="Visible")
        await session.flush()
        _make_sku(session, p_visible, active_quantity=4)
        p_hidden = _make_product(
            session,
            seller_id_from_token,
            test_category.id,
            status=ProductStatus.HARD_BLOCKED,
            title="Hidden",
        )
        await session.flush()
        _make_sku(session, p_hidden, active_quantity=4)
        await session.commit()

        unavailable = _make_product(session, seller_id_from_token, test_category.id)
        deleted = _make_product(session, seller_id_from_token, test_category.id, deleted=True)
        await session.flush()
        _make_sku(session, unavailable, active_quantity=0)
        _make_sku(session, deleted)
        _make_sku(session, p_visible, active_quantity=0)
        await session.commit()

        response = await client.post(
            "/api/v1/public/products/batch",
            json={"product_ids": list(map(str, [
                p_visible.id, p_hidden.id, unavailable.id, deleted.id, uuid.uuid4(),
            ]))},
            headers={"X-Service-Key": settings.b2c_catalog_key},
        )

        assert response.status_code == 200
        data = response.json()
        assert [item["id"] for item in data] == [str(p_visible.id)]
        assert data[0]["title"] == "Visible"
        assert data[0]["seller_id"] == str(seller_id_from_token)
        assert len(data[0]["skus"]) == 1
        sku = data[0]["skus"][0]
        assert {"stock_quantity", "article", "images"} <= sku.keys()
        assert {"cost_price", "reserved_quantity"}.isdisjoint(sku)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("product_ids", "expected_status"),
        [([], 200), (["bad-uuid"], 400), ([str(uuid.UUID(int=1))] * 101, 400)],
    )
    async def test_public_batch_request_limits(self, client, product_ids, expected_status):
        response = await client.post(
            "/api/v1/public/products/batch",
            json={"product_ids": product_ids},
            headers={"X-Service-Key": settings.b2c_catalog_key},
        )
        assert response.status_code == expected_status
        if expected_status == 200:
            assert response.json() == []

    @pytest.mark.asyncio
    async def test_catalog_filters_sorts_and_pages_by_min_price(
        self, client, session, seller_id_from_token, test_category,
    ):
        other_category = Category(name="Other", path="/other", level=0, is_active=True)
        session.add(other_category)
        await session.flush()
        cheap = _make_product(session, seller_id_from_token, test_category.id, title="Office laptop")
        expensive = _make_product(session, seller_id_from_token, test_category.id, title="Work notebook")
        expensive.description = "A LAPTOP for professionals"
        irrelevant = _make_product(session, seller_id_from_token, test_category.id, title="Tablet")
        wrong_category = _make_product(
            session, seller_id_from_token, other_category.id, title="Laptop sleeve",
        )
        await session.flush()
        _make_sku(session, cheap, price=3000)
        _make_sku(session, cheap, price=0, active_quantity=0)
        _make_sku(session, expensive, price=5000)
        _make_sku(session, irrelevant, price=500)
        _make_sku(session, wrong_category, price=500)
        session.add_all([
            ProductImage(product_id=cheap.id, url="/cover.jpg", ordering=0),
            ProductCharacteristic(product_id=cheap.id, name="brand", value="acme"),
            ProductCharacteristic(product_id=expensive.id, name="brand", value="acme"),
        ])
        await session.commit()

        headers = {"X-Service-Key": settings.b2c_catalog_key}
        params = {"category_id": str(test_category.id), "search": "laptop", "limit": 1}
        for sort, expected in (("price_asc", cheap), ("price_desc", expensive)):
            response = await client.get(
                "/api/v1/public/products", params=params | {"sort": sort}, headers=headers,
            )
            assert response.status_code == 200
            page = response.json()
            assert page["total_count"] == 2
            assert page["items"][0]["id"] == str(expected.id)
            assert page["items"][0]["min_price"] == (3000 if expected is cheap else 5000)

        response = await client.get(
            "/api/v1/public/products",
            params=params | {"sort": "price_desc", "offset": 1},
            headers=headers,
        )
        assert response.json()["items"][0]["cover_image"] == "/cover.jpg"

        response = await client.get(
            "/api/v1/public/products",
            params=params | {
                "seller_id": str(seller_id_from_token), "filters[brand]": "acme",
                "min_price": 4000, "max_price": 5000,
            },
            headers=headers,
        )
        assert response.status_code == 200
        assert response.json()["total_count"] == 1
        assert response.json()["items"][0]["id"] == str(expensive.id)

    @pytest.mark.asyncio
    async def test_catalog_and_event_keys_are_independent(self, client, session, monkeypatch):
        monkeypatch.setattr(settings, "b2c_to_b2b_key", "incoming-key")
        monkeypatch.setattr(settings, "b2b_to_b2c_key", "outgoing-key")

        for method, path, payload in (
            ("GET", "/api/v1/public/products", None),
            ("POST", "/api/v1/public/products/batch", {"product_ids": []}),
        ):
            for key, code in (("outgoing-key", 401), ("incoming-key", 200)):
                response = await client.request(
                    method, path, json=payload, headers={"X-Service-Key": key},
                )
                assert response.status_code == code

        product_id = uuid.uuid4()
        await EventPublisher(session).publish_product_blocked(product_id, "Test reason", uuid.uuid4())
        await session.flush()
        statement = select(OutboxEvent).where(OutboxEvent.aggregate_id == product_id)
        assert (await session.scalars(statement)).one().service_key == "outgoing-key"

    @pytest.mark.asyncio
    async def test_seller_list_preserves_ownership(self, client, session, valid_token,
                                                   seller_id_from_token, test_category):
        own = _make_product(session, seller_id_from_token, test_category.id, deleted=True)
        _make_product(session, uuid.uuid4(), test_category.id)
        await session.commit()

        denied = await client.get(
            "/api/v1/products", headers={"X-Service-Key": settings.b2c_catalog_key},
        )
        assert denied.status_code == 401

        response = await client.get(
            "/api/v1/products", params={"include_deleted": "true"},
            headers={"Authorization": f"Bearer {valid_token}"},
        )
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == [str(own.id)]
