import asyncio
import json
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from fastapi import Header
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.config import settings
from src.database import Base, get_session
from src.main import app
from src.models import (
    SKU,
    Category,
    OutboxEvent,
    Product,
    ProductBlockingReason,
    ProductModeration,
    ProductStatus,
)
from src.models.enums import ModerationStatus
from src.models.moderation import ProcessedEvent
from src.services.moderation_outbox import deliver_b2b_decisions


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _seed_product(
    session: AsyncSession,
    category: Category,
    seller_id: uuid.UUID,
    *,
    status: ProductStatus = ProductStatus.ON_MODERATION,
) -> Product:
    product = Product(
        seller_id=seller_id,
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
    moderator_id: uuid.UUID,
    *,
    status: ModerationStatus = ModerationStatus.IN_REVIEW,
) -> ProductModeration:
    card = ProductModeration(product_id=product.id, status=status, moderator_id=moderator_id)
    session.add(card)
    await session.commit()
    await session.refresh(card)
    return card


async def _seed_reason(
    session: AsyncSession, *, hard_block: bool = True, code: str = "COUNTERFEIT"
) -> ProductBlockingReason:
    reason = ProductBlockingReason(
        code=f"{code}-{uuid.uuid4().hex[:6]}", title="Контрафактный товар", hard_block=hard_block
    )
    session.add(reason)
    await session.commit()
    await session.refresh(reason)
    return reason


async def _blocked_events(session: AsyncSession) -> list[OutboxEvent]:
    result = await session.execute(
        select(OutboxEvent).where(OutboxEvent.event_type == "moderation.blocked")
    )
    return list(result.scalars().all())


def _published_event(product: Product, event_type: str, sku: SKU | None = None) -> dict:
    payload = {"product_id": str(product.id)}
    if event_type != "PRODUCT_DELETED":
        payload.update(
            {
                "seller_id": str(product.seller_id),
                "category_id": str(product.category_id),
                "json_after": {"skus": [{"id": str(sku.id)}] if sku else []},
            }
        )
    if event_type == "PRODUCT_EDITED":
        payload["json_before"] = {"title": product.title}
    return {
        "event_type": event_type,
        "idempotency_key": str(uuid.uuid4()),
        "occurred_at": datetime.now(UTC).isoformat(),
        "payload": payload,
    }


async def _send_to_moderation(client: AsyncClient, event: dict) -> httpx.Response:
    return await client.post(
        "/api/v1/b2b/events",
        json=event,
        headers={"X-Service-Key": settings.b2b_to_mod_key},
    )


async def _claim_ticket(client: AsyncClient, product: Product, sku: SKU, token: str) -> dict:
    created = await _send_to_moderation(client, _published_event(product, "PRODUCT_CREATED", sku))
    assert created.status_code == 202
    response = await client.post("/api/v1/queue/claim", headers=_auth(token))
    assert response.status_code == 200
    ticket = response.json()
    assert ticket["status"] == "IN_REVIEW"
    assert ticket["product_id"] == str(product.id)
    return ticket


async def _deliver_block(
    client: AsyncClient, session: AsyncSession, *, retry: bool = False
) -> list[dict]:
    received = []

    async def receive(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/moderation/events"
        assert request.headers["X-Service-Key"] == settings.mod_to_b2b_key
        data = json.loads(request.content)
        received.append(data)
        response = await client.post(
            request.url.path,
            json=data,
            headers={"X-Service-Key": request.headers["X-Service-Key"]},
        )
        assert response.status_code == 204, response.text
        return httpx.Response(503) if retry and len(received) == 1 else response

    async with AsyncClient(transport=httpx.MockTransport(receive)) as b2b:
        await deliver_b2b_decisions(session, b2b)
        if retry:
            await deliver_b2b_decisions(session, b2b)
        await deliver_b2b_decisions(session, b2b)

    return received


class TestHardBlockHappyPath:
    @pytest.mark.asyncio
    async def test_hard_block_transitions_to_terminal_and_emits_event(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        sku = await _seed_sku(session, product)
        ticket = await _claim_ticket(client, product, sku, valid_token)
        reason = await _seed_reason(session, hard_block=True)
        soft_reason = await _seed_reason(session, hard_block=False)
        reason_ids = [str(soft_reason.id), str(reason.id)]
        reports = [
            {
                "field_path": "skus[0].images[0]",
                "message": "На фото подделка",
                "severity": "WARNING",
            }
        ]
        response = await client.post(
            f"/api/v1/tickets/{ticket['id']}/block",
            headers=_auth(valid_token),
            json={
                "blocking_reason_ids": reason_ids,
                "comment": "Проверен серийный номер",
                "field_reports": reports,
            },
        )
        assert response.status_code == 200
        result = response.json()
        assert result["status"] == "HARD_BLOCKED"
        assert result["id"] == ticket["id"]
        assert result["assigned_moderator_id"] == str(seller_id_from_token)
        assert result["decision_at"]

        card = await session.get(ProductModeration, uuid.UUID(ticket["id"]))
        assert card.status == ModerationStatus.HARD_BLOCKED
        assert card.blocking_reason_ids == reason_ids
        assert card.field_reports == reports
        await session.refresh(product)
        assert product.status == ProductStatus.ON_MODERATION

        delivered = await _deliver_block(client, session, retry=True)
        assert len(delivered) == 2 and delivered[0] == delivered[1]
        event = delivered[0]
        assert event["event_type"] == "BLOCKED"
        assert event["hard_block"] is True
        assert event["blocking_reason_id"] == str(reason.id)
        assert event["moderator_comment"] == "Проверен серийный номер"
        assert event["field_reports"] == [
            {
                "field_name": "skus[0].images[0]",
                "sku_id": str(sku.id),
                "comment": "На фото подделка",
            },
        ]
        await session.refresh(product)
        assert product.status == ProductStatus.HARD_BLOCKED
        assert product.blocking_reason_title == reason.title
        assert product.field_reports == event["field_reports"]
        assert (
            await session.scalar(
                select(func.count(ProcessedEvent.id)).where(
                    ProcessedEvent.idempotency_key == uuid.UUID(event["idempotency_key"]),
                )
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(OutboxEvent.id)).where(
                    OutboxEvent.event_type == "product.product_blocked",
                )
            )
            == 1
        )

    @pytest.mark.asyncio
    async def test_hard_block_event_carries_hard_block_true(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        await _seed_sku(session, product)
        await _seed_card(session, product, seller_id_from_token)
        reason = await _seed_reason(session, hard_block=True)

        response = await client.post(
            f"/api/v1/products/{product.id}/decline",
            headers=_auth(valid_token),
            json={"blocking_reason_id": str(reason.id)},
        )
        assert response.status_code == 200

        events = await _blocked_events(session)
        assert len(events) == 1
        assert events[0].payload["hard_block"] is True
        assert events[0].payload["blocking_reason_id"] == str(reason.id)


class TestHardBlockTerminalProtection:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("delivered", [False, True])
    async def test_any_modify_on_hard_blocked_returns_403(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
        delivered: bool,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        await _seed_sku(session, product)
        await _seed_card(session, product, seller_id_from_token)
        reason = await _seed_reason(session, hard_block=True)

        decline = await client.post(
            f"/api/v1/products/{product.id}/decline",
            headers=_auth(valid_token),
            json={"blocking_reason_id": str(reason.id)},
        )
        assert decline.status_code == 200

        product_id = product.id
        if delivered:
            await _deliver_block(client, session)
        # Каждый неуспешный запрос делает rollback, который истекает инстансы
        # в общей тестовой сессии; очищаем identity-map перед следующим запросом.
        session.expunge_all()

        patch = await client.patch(
            f"/api/v1/products/{product_id}",
            headers=_auth(valid_token),
            json={"title": "new"},
        )
        assert patch.status_code == 403

        session.expunge_all()
        delete = await client.delete(f"/api/v1/products/{product_id}", headers=_auth(valid_token))
        assert delete.status_code == 403

        session.expunge_all()
        add_sku = await client.post(
            "/api/v1/skus",
            headers=_auth(valid_token),
            json={
                "product_id": str(product_id),
                "name": "x",
                "price": 1,
                "cost_price": 1,
                "image": "/s3/x.jpg",
            },
        )
        assert add_sku.status_code == 403


class TestHardBlockIncomingEvents:
    @pytest.mark.asyncio
    async def test_edited_event_on_hard_blocked_is_ignored(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        await _seed_sku(session, product)
        card = await _seed_card(session, product, seller_id_from_token)
        reason = await _seed_reason(session, hard_block=True)
        await client.post(
            f"/api/v1/products/{product.id}/decline",
            headers=_auth(valid_token),
            json={"blocking_reason_id": str(reason.id)},
        )

        event = _published_event(product, "PRODUCT_EDITED")
        card_id = card.id
        response = await _send_to_moderation(client, event)
        assert response.status_code == 202
        duplicate = await _send_to_moderation(client, event)
        assert duplicate.status_code == 409
        card = await session.get(ProductModeration, card_id, populate_existing=True)
        await session.refresh(card)
        assert card.status == ModerationStatus.HARD_BLOCKED

    @pytest.mark.asyncio
    async def test_deleted_event_removes_hard_blocked(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        await _seed_sku(session, product)
        await _seed_card(session, product, seller_id_from_token)
        reason = await _seed_reason(session, hard_block=True)
        await client.post(
            f"/api/v1/products/{product.id}/decline",
            headers=_auth(valid_token),
            json={"blocking_reason_id": str(reason.id)},
        )

        await _deliver_block(client, session)
        response = await _send_to_moderation(client, _published_event(product, "PRODUCT_DELETED"))
        assert response.status_code == 202
        await session.refresh(product)
        assert product.status == ProductStatus.HARD_BLOCKED
        result = await session.execute(
            select(func.count(ProductModeration.id)).where(
                ProductModeration.product_id == product.id
            )
        )
        assert int(result.scalar_one()) == 0


class TestDeclineValidation:
    @pytest.mark.asyncio
    async def test_soft_block_returns_blocked(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        await _seed_sku(session, product)
        await _seed_card(session, product, seller_id_from_token)
        reason = await _seed_reason(session, hard_block=False, code="SOFT")

        response = await client.post(
            f"/api/v1/products/{product.id}/decline",
            headers=_auth(valid_token),
            json={"blocking_reason_id": str(reason.id)},
        )

        assert response.status_code == 200
        assert response.json()["status"] == "BLOCKED"
        events = await _blocked_events(session)
        assert events[0].payload["hard_block"] is False

    @pytest.mark.asyncio
    async def test_decline_hard_blocked_returns_409(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        await _seed_sku(session, product)
        await _seed_card(session, product, seller_id_from_token)
        reason = await _seed_reason(session, hard_block=True)
        await client.post(
            f"/api/v1/products/{product.id}/decline",
            headers=_auth(valid_token),
            json={"blocking_reason_id": str(reason.id)},
        )

        again = await client.post(
            f"/api/v1/products/{product.id}/decline",
            headers=_auth(valid_token),
            json={"blocking_reason_id": str(reason.id)},
        )
        assert again.status_code == 409

    @pytest.mark.asyncio
    async def test_decline_others_card_returns_403(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        await _seed_sku(session, product)
        await _seed_card(session, product, uuid.uuid4())
        reason = await _seed_reason(session, hard_block=True)

        response = await client.post(
            f"/api/v1/products/{product.id}/decline",
            headers=_auth(valid_token),
            json={"blocking_reason_id": str(reason.id)},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_decline_unknown_reason_returns_400(
        self,
        client: AsyncClient,
        session: AsyncSession,
        test_category: Category,
        valid_token: str,
        seller_id_from_token: uuid.UUID,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        await _seed_sku(session, product)
        await _seed_card(session, product, seller_id_from_token)

        response = await client.post(
            f"/api/v1/products/{product.id}/decline",
            headers=_auth(valid_token),
            json={"blocking_reason_id": str(uuid.uuid4())},
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_ticket_rejects_invalid_reports_and_does_not_allow_second_decision(
        self,
        client,
        session,
        test_category,
        valid_token,
        seller_id_from_token,
    ):
        product = await _seed_product(session, test_category, seller_id_from_token)
        sku = await _seed_sku(session, product)
        ticket = await _claim_ticket(client, product, sku, valid_token)
        reason = await _seed_reason(session)
        ticket_url = f"/api/v1/tickets/{ticket['id']}"
        body = {"blocking_reason_ids": [str(reason.id)]}
        headers = _auth(valid_token)
        invalid = await client.post(
            ticket_url + "/block",
            json=body | {"field_reports": [{"field_path": "title"}]},
            headers=headers,
        )
        assert invalid.status_code == 400
        assert await _blocked_events(session) == []
        assert (
            await client.post(ticket_url + "/block", json=body, headers=headers)
        ).status_code == 200
        assert (await client.post(ticket_url + "/approve", headers=headers)).status_code == 409
        assert (
            await client.post(ticket_url + "/block", json=body, headers=headers)
        ).status_code == 409
        assert len(await _blocked_events(session)) == 1

    @pytest.mark.asyncio
    async def test_concurrent_approval_cannot_replace_hard_block(
        self,
        client,
        tmp_path,
        valid_token,
        seller_id_from_token,
    ):
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'moderation.sqlite'}")
        block_ready = asyncio.Event()
        approval_update_started = asyncio.Event()

        class ConcurrentSession(AsyncSession):
            async def commit(self):
                if self.info.get("request") == "block":
                    block_ready.set()
                    await asyncio.wait_for(approval_update_started.wait(), timeout=10)
                await super().commit()

            async def scalar(self, statement, *args, **kwargs):
                if self.info.get("request") == "approve" and getattr(statement, "is_update", False):
                    approval_update_started.set()
                return await super().scalar(statement, *args, **kwargs)

        sessions = async_sessionmaker(engine, class_=ConcurrentSession, expire_on_commit=False)

        async def request_session(x_test_request: str | None = Header(default=None)):
            async with sessions(info={"request": x_test_request}) as db:
                yield db

        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with sessions() as seed:
                category = Category(name="Phones", path="/phones", level=0, is_active=True)
                seed.add(category)
                await seed.flush()
                product = await _seed_product(seed, category, seller_id_from_token)
                sku = await _seed_sku(seed, product)
                reason = await _seed_reason(seed)

            app.dependency_overrides[get_session] = request_session
            ticket = await _claim_ticket(client, product, sku, valid_token)
            ticket_id = uuid.UUID(ticket["id"])
            url = f"/api/v1/tickets/{ticket_id}"
            headers = _auth(valid_token)
            async with asyncio.TaskGroup() as requests:
                block = requests.create_task(
                    client.post(
                        url + "/block",
                        json={"blocking_reason_ids": [str(reason.id)]},
                        headers=headers | {"X-Test-Request": "block"},
                    )
                )
                await asyncio.wait_for(block_ready.wait(), timeout=10)
                approve = requests.create_task(
                    client.post(
                        url + "/approve",
                        headers=headers | {"X-Test-Request": "approve"},
                    )
                )

            assert approval_update_started.is_set()
            assert block.result().status_code == 200
            assert approve.result().status_code == 409
            async with sessions() as verification:
                card = await verification.get(ProductModeration, ticket_id)
                assert card.status == ModerationStatus.HARD_BLOCKED
                decisions = (await verification.scalars(select(OutboxEvent.event_type))).all()
                assert decisions == ["moderation.blocked"]
        finally:
            app.dependency_overrides.pop(get_session, None)
            await engine.dispose()
