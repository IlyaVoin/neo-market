import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.buyer import require_buyer_id
from src.database import get_session
from src.schemas.buyer_checkout import AddressResponse
from src.schemas.cart import CartValidationResponse
from src.schemas.errors import Error
from src.schemas.order import (
    OrderCancelRequest,
    OrderCheckoutResponse,
    OrderCreateRequest,
    OrderItemResponse,
    OrderResponse,
)
from src.services.order_service import (
    B2BUnavailableError,
    BodyMismatchError,
    CancelNotAllowedError,
    CartChangedError,
    CheckoutOptionNotFoundError,
    EmptyCartError,
    OrderNotFoundError,
    OrderService,
    ReserveFailedError,
)

router = APIRouter(prefix="/api/v1/orders", tags=["orders"])


def _to_response(order, *, model=OrderResponse) -> OrderResponse:
    address = order.address_snapshot
    if address is None:
        address = AddressResponse(
            id=order.id,
            country="",
            city="",
            street=(order.delivery_address or "")[:200],
            building="",
            created_at=order.created_at,
        )
    return model(
        id=order.id,
        buyer_id=order.buyer_id,
        status=order.status.value,
        items=[
            OrderItemResponse(
                id=item.id,
                sku_id=item.sku_id,
                product_id=item.product_id,
                product_title=item.product_title,
                sku_name=item.sku_name,
                name=item.product_title,
                image_url=item.image_url,
                quantity=item.quantity,
                unit_price=item.unit_price,
                line_total=item.line_total,
            )
            for item in order.items
        ],
        subtotal=order.total_amount,
        total=order.total_amount,
        total_amount=order.total_amount,
        address=address,
        payment_method=order.payment_method_snapshot,
        comment=order.comment,
        cancel_reason=order.cancel_reason,
        delivery_address=order.delivery_address,
        created_at=order.created_at,
        updated_at=order.updated_at,
    )


@router.post(
    "",
    response_model=OrderCheckoutResponse,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
    responses={
        201: {"model": OrderCheckoutResponse, "description": "Заказ создан (или уже существует)"},
        400: {"model": Error, "description": "Invalid request"},
        401: {"model": Error, "description": "Unauthorized"},
        409: {"model": Error, "description": "Reserve failed / idempotency conflict"},
        422: {"model": CartValidationResponse, "description": "Cart snapshot has changed"},
        503: {"model": Error, "description": "B2B unavailable"},
    },
)
async def create_order(
    payload: OrderCreateRequest,
    session: AsyncSession = Depends(get_session),
    buyer_id: uuid.UUID = Depends(require_buyer_id),
    idempotency_key: uuid.UUID = Header(alias="Idempotency-Key"),
) -> OrderCheckoutResponse:
    service = OrderService(session)
    try:
        order, _created = await service.create_order(buyer_id, payload, idempotency_key)
        await session.commit()
        await session.refresh(order)
    except (EmptyCartError, CheckoutOptionNotFoundError) as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_REQUEST", "message": str(exc)},
        ) from exc
    except CartChangedError as exc:
        await session.rollback()
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=exc.result.model_dump(mode="json", exclude_none=True),
        )
    except BodyMismatchError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "INVALID_REQUEST", "message": str(exc)},
        ) from exc
    except ReserveFailedError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "RESERVE_FAILED",
                "message": "Не удалось зарезервировать товары",
                "failed_items": [item.model_dump(mode="json") for item in exc.failed_items],
            },
        ) from exc
    except B2BUnavailableError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "B2B_UNAVAILABLE",
                "message": "Сервис товаров временно недоступен, попробуйте позже",
            },
        ) from exc

    return _to_response(order, model=OrderCheckoutResponse)


@router.post(
    "/{order_id}/cancel",
    response_model=OrderResponse,
    response_model_exclude_none=True,
    responses={
        200: {"model": OrderResponse, "description": "CANCELLED или CANCEL_PENDING"},
        401: {"model": Error, "description": "Unauthorized"},
        404: {"model": Error, "description": "Order not found"},
        409: {"model": Error, "description": "Cancel not allowed"},
    },
)
async def cancel_order(
    order_id: uuid.UUID,
    payload: OrderCancelRequest | None = None,
    session: AsyncSession = Depends(get_session),
    buyer_id: uuid.UUID = Depends(require_buyer_id),
) -> OrderResponse:
    service = OrderService(session)
    try:
        order = await service.cancel_order(buyer_id, order_id, payload.reason if payload else None)
        await session.commit()
    except OrderNotFoundError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "ORDER_NOT_FOUND", "message": "Заказ не найден"},
        ) from exc
    except CancelNotAllowedError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "CANCEL_NOT_ALLOWED",
                "message": f"Отмена невозможна: заказ в статусе {exc.current_status}",
                "current_status": exc.current_status,
            },
        ) from exc

    return _to_response(order)
