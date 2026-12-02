import uuid
from datetime import datetime

import pytest
from fastapi import FastAPI, Header, Response
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.models import SKU, Category, OutboxEvent, Product, ProductBlockingReason, ProductStatus
from src.models.moderation import ProcessedEvent
from src.services.moderation_outbox import deliver_b2c_events

MOD_HEADERS = {"X-Service-Key": settings.mod_to_b2b_key}


async def _seed_product(
    session: AsyncSession,
    category: Category,
    seller_id: uuid.UUID,
    status: ProductStatus = ProductStatus.MODERATED,
    **kwargs,
) -> Product:
    product = Product(
        seller_id=seller_id,
        category_id=category.id,
        title="iPhone 15 Pro Max",
        description="Flagship",
        slug="iphone-15-pro-max",
        status=status,
        **kwargs,
    )
    session.add(product)
    await session.commit()
    await session.refresh(product)
    return product


async def _seed_sku(session: AsyncSession, product: Product) -> SKU:
    sku = SKU(
        product_id=product.id,
        name="256GB Black",
        price=12999000,
        cost_price=9500000,
        discount=0,
        image="/s3/iphone15-black-256.jpg",
        active_quantity=10,
        reserved_quantity=0,
    )
    session.add(sku)
    await session.commit()
    await session.refresh(sku)
    return sku


async def _assert_block_reaches_b2c(
    session: AsyncSession, product_id: uuid.UUID, reason: str,
) -> None:
    event = (await session.scalars(
        select(OutboxEvent).where(OutboxEvent.event_type == "product.product_blocked")
    )).one()
    assert event.processed_at is None
    receiver = FastAPI()
    available_products = {str(product_id)}
    received = []

    @receiver.post("/api/v1/b2b/events")
    async def receive(body: dict, x_service_key: str = Header()):
        assert x_service_key == settings.b2b_to_b2c_key
        assert set(body) == {"event_type", "idempotency_key", "occurred_at", "payload"}
        assert body["event_type"] == "PRODUCT_BLOCKED"
        uuid.UUID(body["idempotency_key"])
        assert datetime.fromisoformat(body["occurred_at"]).tzinfo is not None
        assert body["payload"] == {"product_id": str(product_id), "reason": reason}
        received.append(body)
        if len(received) == 1:
            return Response(status_code=503)
        available_products.remove(body["payload"]["product_id"])
        return Response(status_code=202)

    async with AsyncClient(transport=ASGITransport(app=receiver)) as b2c:
        await deliver_b2c_events(session, b2c)
        assert str(product_id) in available_products
        assert event.processed_at is None
        await deliver_b2c_events(session, b2c)
        await deliver_b2c_events(session, b2c)

    assert received == [event.payload, event.payload]
    assert not available_products
    assert event.processed_at is not None


class TestModerationEvents:
    @pytest.mark.asyncio
    async def test_moderated_event_clears_blocking_data(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        seller_id_from_token: uuid.UUID,
        valid_token: str,
    ):
        product = await _seed_product(
            session,
            test_category,
            seller_id_from_token,
            status=ProductStatus.BLOCKED,
            blocking_reason_id=uuid.uuid4(),
            blocking_reason_title="Описание не соответствует товару",
            moderator_comment="Несоответствие описания и фотографий",
            field_reports=[{"field_name": "description", "sku_id": None, "comment": "Спам"}],
        )
        product_id = product.id

        response = await client.post(
            "/api/v1/events/moderation",
            json={
                "idempotency_key": str(uuid.uuid4()),
                "product_id": str(product_id),
                "status": "MODERATED",
            },
            headers=MOD_HEADERS,
        )

        assert response.status_code == 200

        await session.refresh(product)
        assert product.status == ProductStatus.MODERATED
        assert product.blocking_reason_id is None
        assert product.blocking_reason_title is None
        assert product.moderator_comment is None
        assert product.field_reports == []

        detail = await client.get(
            f"/api/v1/products/{product_id}",
            headers={"Authorization": f"Bearer {valid_token}"},
        )
        assert detail.status_code == 200
        data = detail.json()
        assert data["blocking_reason"] is None
        assert data["field_reports"] == []

    @pytest.mark.asyncio
    async def test_blocked_soft_saves_field_reports(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        await _seed_sku(session, product)
        product_id = product.id
        reason_id = uuid.uuid4()

        response = await client.post(
            "/api/v1/events/moderation",
            json={
                "idempotency_key": str(uuid.uuid4()),
                "product_id": str(product_id),
                "status": "BLOCKED",
                "hard_block": False,
                "blocking_reason": {
                    "id": str(reason_id),
                    "title": "Описание не соответствует товару",
                    "comment": "Несоответствие описания и фотографий",
                },
                "field_reports": [
                    {"field_name": "description", "sku_id": None, "comment": "Копипаст"}
                ],
            },
            headers=MOD_HEADERS,
        )

        assert response.status_code == 200

        await session.refresh(product)
        assert product.status == ProductStatus.BLOCKED
        assert product.blocking_reason_id == reason_id
        assert product.blocking_reason_title == "Описание не соответствует товару"
        assert product.moderator_comment == "Несоответствие описания и фотографий"
        assert len(product.field_reports) == 1
        assert product.field_reports[0]["field_name"] == "description"

        await _assert_block_reaches_b2c(session, product_id, product.blocking_reason_title)

        # Продавец видит field_reports.
        detail = await client.get(
            f"/api/v1/products/{product_id}",
            headers={"Authorization": f"Bearer {valid_token}"},
        )
        assert detail.status_code == 200
        assert len(detail.json()["field_reports"]) == 1

    @pytest.mark.asyncio
    async def test_blocked_hard_sets_terminal_status(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        await _seed_sku(session, product)
        product_id = product.id

        response = await client.post(
            "/api/v1/events/moderation",
            json={
                "idempotency_key": str(uuid.uuid4()),
                "product_id": str(product_id),
                "status": "BLOCKED",
                "hard_block": True,
                "blocking_reason": {
                    "id": str(uuid.uuid4()),
                    "title": "Контрафакт",
                    "comment": "Подделка",
                },
                "field_reports": [],
            },
            headers=MOD_HEADERS,
        )

        assert response.status_code == 200

        await session.refresh(product)
        assert product.status == ProductStatus.HARD_BLOCKED

        await _assert_block_reaches_b2c(session, product_id, "Контрафакт")

    @pytest.mark.asyncio
    async def test_hard_blocked_product_rejects_seller_edits(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(
            session, test_category, seller_id_from_token, status=ProductStatus.HARD_BLOCKED
        )
        product_id = product.id

        patch = await client.patch(
            f"/api/v1/products/{product_id}",
            json={"title": "Взлом"},
            headers={"Authorization": f"Bearer {valid_token}"},
        )
        assert patch.status_code == 403
        assert patch.json()["code"] == "FORBIDDEN"

        delete = await client.delete(
            f"/api/v1/products/{product_id}",
            headers={"Authorization": f"Bearer {valid_token}"},
        )
        assert delete.status_code == 403
        assert delete.json()["code"] == "FORBIDDEN"

        await session.refresh(product)
        assert product.deleted is False

    @pytest.mark.asyncio
    async def test_duplicate_event_same_idempotency_key_no_side_effects(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        await _seed_sku(session, product)
        product_id = product.id
        key = str(uuid.uuid4())
        body = {
            "idempotency_key": key,
            "product_id": str(product_id),
            "status": "BLOCKED",
            "hard_block": False,
            "blocking_reason": {"id": str(uuid.uuid4()), "title": "Причина", "comment": "Коммент"},
            "field_reports": [],
        }

        first = await client.post("/api/v1/events/moderation", json=body, headers=MOD_HEADERS)
        assert first.status_code == 200
        assert first.json()["duplicate"] is False

        stmt = select(OutboxEvent).where(OutboxEvent.event_type == "product.product_blocked")
        events_after_first = (await session.execute(stmt)).scalars().all()
        assert len(events_after_first) == 1

        second = await client.post("/api/v1/events/moderation", json=body, headers=MOD_HEADERS)
        assert second.status_code == 200
        assert second.json()["duplicate"] is True

        # Никаких новых побочных эффектов.
        events_after_second = (await session.execute(stmt)).scalars().all()
        assert len(events_after_second) == 1

        await session.refresh(product)
        assert product.status == ProductStatus.BLOCKED

        stmt_pe = select(ProcessedEvent).where(
            ProcessedEvent.idempotency_key == uuid.UUID(key)
        )
        assert len((await session.execute(stmt_pe)).scalars().all()) == 1


class TestModerationEdgeCases:
    @pytest.mark.asyncio
    async def test_missing_service_key_returns_401(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)

        response = await client.post(
            "/api/v1/events/moderation",
            json={
                "idempotency_key": str(uuid.uuid4()),
                "product_id": str(product.id),
                "status": "MODERATED",
            },
        )

        assert response.status_code == 401
        assert response.json()["code"] == "UNAUTHORIZED"

    @pytest.mark.asyncio
    async def test_unknown_product_returns_404(
        self,
        client: AsyncClient,
        session: AsyncSession,
    ):
        response = await client.post(
            "/api/v1/events/moderation",
            json={
                "idempotency_key": str(uuid.uuid4()),
                "product_id": str(uuid.uuid4()),
                "status": "MODERATED",
            },
            headers=MOD_HEADERS,
        )

        assert response.status_code == 404
        assert response.json()["code"] == "NOT_FOUND"

    @pytest.mark.asyncio
    async def test_openapi_endpoint_returns_204(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        product_id = product.id

        response = await client.post(
            "/api/v1/moderation/events",
            json={
                "idempotency_key": str(uuid.uuid4()),
                "product_id": str(product_id),
                "event_type": "MODERATED",
                "occurred_at": "2026-03-15T14:30:00.000Z",
            },
            headers=MOD_HEADERS,
        )

        assert response.status_code == 204

        await session.refresh(product)
        assert product.status == ProductStatus.MODERATED


    @pytest.mark.asyncio
    @pytest.mark.parametrize("later_type", ["MODERATED", "BLOCKED"])
    async def test_published_verdict_cannot_change_terminal_block(
        self, client, session, test_category, seller_id_from_token, valid_token, later_type,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        await _seed_sku(session, product)
        reason = ProductBlockingReason(code="COUNTERFEIT", title="Контрафактный товар")
        session.add(reason)
        await session.commit()
        product_id = product.id
        reason_id = str(reason.id)
        body = {
            "idempotency_key": str(uuid.uuid4()),
            "product_id": str(product_id),
            "event_type": "BLOCKED",
            "occurred_at": "2026-03-15T14:30:00Z",
            "blocking_reason_id": reason_id,
            "hard_block": True,
            "moderator_comment": "Проверьте серийный номер",
            "field_reports": [{"field_name": "description", "comment": "Неверный номер"}],
        }
        first = await client.post("/api/v1/moderation/events", json=body, headers=MOD_HEADERS)
        assert first.status_code == 204

        later = body | {
            "idempotency_key": str(uuid.uuid4()),
            "event_type": later_type,
            "hard_block": False,
            "moderator_comment": "Не применять",
            "field_reports": [],
        }
        second = await client.post("/api/v1/moderation/events", json=later, headers=MOD_HEADERS)
        assert second.status_code == 204
        events = (await session.scalars(select(OutboxEvent))).all()
        assert len(events) == 1
        assert events[0].payload["idempotency_key"] == body["idempotency_key"]

        detail = await client.get(
            f"/api/v1/products/{product_id}",
            headers={"Authorization": f"Bearer {valid_token}"},
        )
        assert detail.status_code == 200
        data = detail.json()
        assert data["status"] == "HARD_BLOCKED"
        assert data["blocking_reason"] == {
            "id": reason_id, "title": reason.title, "comment": body["moderator_comment"],
        }
        assert data["field_reports"] == [
            {"field_name": "description", "sku_id": None, "comment": "Неверный номер"},
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "invalid", ["missing_reason", "unknown_reason", "missing_comment", "null_comment", "numeric_comment"],
    )
    async def test_published_verdict_rejects_invalid_block_without_side_effects(
        self, client, session, test_category, seller_id_from_token, invalid,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        reason = ProductBlockingReason(code="INVALID_DESCRIPTION", title="Ошибки в описании")
        session.add(reason)
        await session.commit()
        body = {
            "idempotency_key": str(uuid.uuid4()),
            "product_id": str(product.id),
            "event_type": "BLOCKED",
            "occurred_at": "2026-03-15T14:30:00Z",
            "blocking_reason_id": str(reason.id),
            "field_reports": [{"field_name": "description", "comment": "Уточните характеристики"}],
        }
        if invalid == "missing_reason":
            del body["blocking_reason_id"]
        elif invalid == "unknown_reason":
            body["blocking_reason_id"] = str(uuid.uuid4())
        elif invalid == "missing_comment":
            del body["field_reports"][0]["comment"]
        else:
            body["field_reports"][0]["comment"] = None if invalid == "null_comment" else 123

        response = await client.post("/api/v1/moderation/events", json=body, headers=MOD_HEADERS)
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_REQUEST"
        await session.refresh(product)
        assert product.status == ProductStatus.MODERATED
        assert product.blocking_reason_id is None
        assert product.field_reports == []
        assert (await session.scalars(select(OutboxEvent))).all() == []
        assert (await session.scalars(select(ProcessedEvent))).all() == []
