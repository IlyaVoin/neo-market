import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from httpx import AsyncClient
from jose import jwt
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.models import (
    SKU,
    Category,
    OutboxEvent,
    Product,
    ProductModeration,
    ProductStatus,
)
from src.models.enums import ModerationStatus
from src.models.moderation import ProcessedEvent
from src.services.moderation_outbox import deliver_b2b_decisions, deliver_moderation_events


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _seed_product(
    session: AsyncSession,
    category: Category,
    *,
    status: ProductStatus = ProductStatus.ON_MODERATION,
    seller_id: uuid.UUID | None = None,
) -> Product:
    product = Product(
        seller_id=seller_id or uuid.uuid4(),
        category_id=category.id,
        title="iPhone 15 Pro Max",
        description="Flagship",
        slug=f"iphone-{uuid.uuid4().hex[:6]}",
        status=status,
    )
    session.add(product)
    await session.commit()
    await session.refresh(product)
    return product


async def _seed_sku(session: AsyncSession, product: Product) -> SKU:
    sku = SKU(
        product_id=product.id,
        name="256GB Black",
        price=1000,
        cost_price=900,
        discount=0,
        image="/s3/p.jpg",
        active_quantity=5,
        reserved_quantity=0,
    )
    session.add(sku)
    await session.commit()
    await session.refresh(sku)
    return sku


async def _seed_card(
    session: AsyncSession,
    product: Product,
    *,
    moderator_id: uuid.UUID,
    status: ModerationStatus = ModerationStatus.IN_REVIEW,
) -> ProductModeration:
    card = ProductModeration(
        product_id=product.id,
        status=status,
        moderator_id=moderator_id,
    )
    session.add(card)
    await session.commit()
    await session.refresh(card)
    return card


async def _count_moderated_events(session: AsyncSession) -> int:
    result = await session.execute(
        select(func.count(OutboxEvent.id)).where(OutboxEvent.event_type == "moderation.moderated")
    )
    return int(result.scalar_one())


def _seller_headers(product: Product) -> dict:
    return _auth(
        jwt.encode(
            {"sub": str(product.seller_id)},
            settings.jwt_secret,
            algorithm=settings.jwt_algorithm,
        )
    )


async def _relay(client: AsyncClient, request: httpx.Request) -> httpx.Response:
    return await client.post(
        request.url.path,
        content=request.content,
        headers={
            "X-Service-Key": request.headers["X-Service-Key"],
            "Content-Type": "application/json",
        },
    )


async def _publish_created_and_claim(client, session, product, token):
    created = await client.post(
        "/api/v1/skus",
        headers=_seller_headers(product),
        json={"product_id": str(product.id), "name": "First SKU", "price": 1000},
    )
    assert created.status_code == 201
    sku = await session.get(SKU, uuid.UUID(created.json()["id"]))
    sku.active_quantity = 2
    await session.commit()

    async def receive(request):
        return await _relay(client, request)

    async with AsyncClient(transport=httpx.MockTransport(receive)) as moderation:
        await deliver_moderation_events(session, moderation)
    response = await client.post("/api/v1/queue/claim", headers=_auth(token))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "IN_REVIEW"
    assert payload["kind"] == "CREATE"
    assert payload["queue_priority"] == 3
    assert payload["product_id"] == str(product.id)
    assert payload["seller_id"] == str(product.seller_id)
    assert payload["claimed_at"]
    assert payload["claim_expires_at"]
    return payload


class TestApproveHappyPath:
    @pytest.mark.asyncio
    async def test_approve_transitions_to_moderated_and_emits_event(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, status=ProductStatus.CREATED)
        claimed = await _publish_created_and_claim(client, session, product, valid_token)
        assert claimed["assigned_moderator_id"] == str(seller_id_from_token)
        ticket_id = claimed["id"]
        response = await client.post(
            f"/api/v1/tickets/{ticket_id}/approve",
            headers=_auth(valid_token),
            json={"comment": "Проверено"},
        )
        assert response.status_code == 200
        ticket = response.json()
        assert ticket["status"] == "APPROVED"
        assert ticket["id"] == ticket_id
        assert ticket["product_id"] == str(product.id)
        assert ticket["decision_at"]

        card = await session.get(ProductModeration, uuid.UUID(ticket_id))
        assert card.status == ModerationStatus.MODERATED
        assert card.moderator_comment == "Проверено"
        await session.refresh(product)
        assert product.status == ProductStatus.ON_MODERATION
        assert (await client.get("/api/v1/catalog/products")).json()["items"] == []
        attempts = []

        async def receive(request):
            assert request.url.path == "/api/v1/moderation/events"
            assert request.headers["X-Service-Key"] == settings.mod_to_b2b_key
            payload = json.loads(request.content)
            assert payload["event_type"] == "MODERATED"
            assert payload["idempotency_key"] == str(card.event_idempotency_key)
            assert payload["product_id"] == str(product.id)
            assert payload["moderator_id"] == str(seller_id_from_token)
            assert payload["moderator_comment"] == "Проверено"
            attempts.append(payload)
            receiver = await _relay(client, request)
            assert receiver.status_code == 204
            # The first delivery was applied, but the acknowledgement got lost.
            return httpx.Response(503) if len(attempts) == 1 else receiver

        async with AsyncClient(transport=httpx.MockTransport(receive)) as b2b:
            await deliver_b2b_decisions(session, b2b)
            await deliver_b2b_decisions(session, b2b)
            await deliver_b2b_decisions(session, b2b)

        assert len(attempts) == 2 and attempts[0] == attempts[1]
        assert (
            len(
                (
                    await session.scalars(
                        select(ProcessedEvent).where(
                            ProcessedEvent.idempotency_key == card.event_idempotency_key
                        )
                    )
                ).all()
            )
            == 1
        )
        await session.refresh(product)
        assert product.status == ProductStatus.MODERATED
        assert [
            item["id"] for item in (await client.get("/api/v1/catalog/products")).json()["items"]
        ] == [
            str(product.id),
        ]


class TestApproveUnhappyPath:
    @pytest.mark.asyncio
    async def test_approve_others_card_returns_403(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
    ):
        product = await _seed_product(session, test_category)
        await _seed_sku(session, product)
        card = await _seed_card(session, product, moderator_id=uuid.uuid4())

        response = await client.post(
            f"/api/v1/tickets/{card.id}/approve", headers=_auth(valid_token)
        )

        assert response.status_code == 403
        assert await _count_moderated_events(session) == 0

    @pytest.mark.asyncio
    async def test_approve_after_edited_returns_409(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, status=ProductStatus.CREATED)
        claimed = await _publish_created_and_claim(client, session, product, valid_token)
        ticket_id = claimed["id"]
        edited = await client.patch(
            f"/api/v1/products/{product.id}",
            headers=_seller_headers(product),
            json={"title": "Изменено во время проверки"},
        )
        assert edited.status_code == 200
        path = f"/api/v1/tickets/{ticket_id}/approve"
        assert (await client.post(path, headers=_auth(valid_token))).status_code == 409

        async def receive(request):
            payload = json.loads(request.content)
            assert payload["event_type"] == "PRODUCT_EDITED"
            assert payload["payload"]["json_before"]["title"] == "iPhone 15 Pro Max"
            assert payload["payload"]["json_after"]["title"] == "Изменено во время проверки"
            return await _relay(client, request)

        async with AsyncClient(transport=httpx.MockTransport(receive)) as moderation:
            await deliver_moderation_events(session, moderation)

        card = await session.get(ProductModeration, uuid.UUID(ticket_id), populate_existing=True)
        assert card.status == ModerationStatus.PENDING
        assert card.moderator_id is None
        assert (await client.post(path, headers=_auth(valid_token))).status_code == 409
        assert await _count_moderated_events(session) == 0

    @pytest.mark.asyncio
    async def test_approve_without_sku_returns_409(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category)
        card = await _seed_card(session, product, moderator_id=seller_id_from_token)

        response = await client.post(
            f"/api/v1/tickets/{card.id}/approve", headers=_auth(valid_token)
        )

        assert response.status_code == 409
        assert await _count_moderated_events(session) == 0


class TestApproveValidation:
    @pytest.mark.asyncio
    async def test_approve_hard_blocked_returns_409(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, status=ProductStatus.HARD_BLOCKED)
        await _seed_sku(session, product)
        await _seed_card(
            session,
            product,
            moderator_id=seller_id_from_token,
            status=ModerationStatus.HARD_BLOCKED,
        )

        response = await client.post(
            f"/api/v1/products/{product.id}/approve", headers=_auth(valid_token)
        )

        assert response.status_code == 409

    @pytest.mark.asyncio
    async def test_approve_missing_card_returns_404(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
    ):
        product = await _seed_product(session, test_category)

        response = await client.post(
            f"/api/v1/products/{product.id}/approve", headers=_auth(valid_token)
        )

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_approve_requires_auth_returns_401(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category)
        await _seed_sku(session, product)
        await _seed_card(session, product, moderator_id=seller_id_from_token)

        response = await client.post(f"/api/v1/products/{product.id}/approve")

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_approve_twice_emits_single_event(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category)
        await _seed_sku(session, product)
        await _seed_card(session, product, moderator_id=seller_id_from_token)

        first = await client.post(
            f"/api/v1/products/{product.id}/approve", headers=_auth(valid_token)
        )
        assert first.status_code == 200
        second = await client.post(
            f"/api/v1/products/{product.id}/approve", headers=_auth(valid_token)
        )
        assert second.status_code == 409

        # Повторный approve не порождает второе событие.
        assert await _count_moderated_events(session) == 1

    @pytest.mark.asyncio
    async def test_delayed_approval_does_not_publish_a_new_revision(
        self,
        client,
        session,
        test_category,
        valid_token,
        seller_id_from_token,
    ):
        product = await _seed_product(session, test_category, status=ProductStatus.CREATED)
        ticket = await _publish_created_and_claim(client, session, product, valid_token)
        approval = await client.post(
            f"/api/v1/tickets/{ticket['id']}/approve",
            headers=_auth(valid_token),
        )
        assert approval.status_code == 200
        edit = await client.patch(
            f"/api/v1/products/{product.id}",
            json={"description": "New revision"},
            headers=_seller_headers(product),
        )
        assert edit.status_code == 200

        async def receive(request):
            return await _relay(client, request)

        async with AsyncClient(transport=httpx.MockTransport(receive)) as transport:
            await deliver_b2b_decisions(session, transport)
            await deliver_moderation_events(session, transport)
        await session.refresh(product)
        assert product.status == ProductStatus.ON_MODERATION
        assert (await client.get("/api/v1/catalog/products")).json()["items"] == []
        assert (
            await client.post(
                f"/api/v1/tickets/{ticket['id']}/approve",
                headers=_auth(valid_token),
            )
        ).status_code == 409

    @pytest.mark.asyncio
    async def test_queue_claim_filters_priority_and_reclaims_expired_ticket(
        self,
        client,
        session,
        test_category,
        valid_token,
        seller_id_from_token,
    ):
        product = await _seed_product(session, test_category)
        ticket = await _seed_card(
            session,
            product,
            moderator_id=uuid.uuid4(),
            status=ModerationStatus.IN_REVIEW,
        )
        ticket.claimed_at = datetime.now(UTC) - timedelta(minutes=31)
        ticket.queue_priority = 2
        await session.commit()
        ticket_id = str(ticket.id)
        category_id = str(test_category.id)
        headers = _auth(valid_token)
        no_match = await client.post(
            "/api/v1/queue/claim", headers=headers, json={"queue_priority": 1}
        )
        assert no_match.status_code == 204
        result = await client.post(
            "/api/v1/queue/claim",
            headers=headers,
            json={
                "queue_priority": 2,
                "category_ids": [category_id],
            },
        )
        assert result.status_code == 200
        assert result.json()["id"] == ticket_id
        assert result.json()["assigned_moderator_id"] == str(seller_id_from_token)
