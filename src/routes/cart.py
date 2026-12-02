import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.buyer import buyer_security, buyer_unauthorized, require_buyer_id
from src.database import get_session
from src.schemas.cart import (
    CartItemAddRequest,
    CartItemUpdateRequest,
    CartResponse,
    CartValidationResponse,
)
from src.schemas.errors import Error
from src.services.cart_service import (
    CartIdentity,
    CartItemNotFoundError,
    CartService,
    InsufficientStockError,
)

router = APIRouter(prefix="/api/v1/cart", tags=["cart"])
item_errors = {
    404: {"model": Error, "description": "Cart item or available SKU not found"},
    409: {"model": Error, "description": "Insufficient stock"},
}


def get_cart_identity(
    credentials: HTTPAuthorizationCredentials | None = Depends(buyer_security),
    x_session_id: str | None = Header(default=None, alias="X-Session-Id"),
) -> CartIdentity:
    if credentials is not None:
        return CartIdentity(user_id=require_buyer_id(credentials))
    if not x_session_id:
        raise buyer_unauthorized()
    try:
        return CartIdentity(session_id=str(uuid.UUID(x_session_id)))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_REQUEST", "message": "X-Session-Id must be a UUID"},
        ) from exc


@router.get("", response_model=CartResponse, response_model_exclude_none=True)
async def get_cart(
    identity: CartIdentity = Depends(get_cart_identity),
    session: AsyncSession = Depends(get_session),
) -> CartResponse:
    return await CartService(session).get_cart(identity)


@router.post(
    "/items",
    response_model=CartResponse,
    response_model_exclude_none=True,
    responses=item_errors,
)
async def add_cart_item(
    payload: CartItemAddRequest,
    identity: CartIdentity = Depends(get_cart_identity),
    session: AsyncSession = Depends(get_session),
) -> CartResponse:
    service = CartService(session)
    try:
        await service.add_item(identity, payload.sku_id, payload.quantity)
    except (CartItemNotFoundError, InsufficientStockError) as exc:
        await session.rollback()
        raise _item_error(exc) from exc
    cart = await service.get_cart(identity)
    await session.commit()
    return cart


@router.patch(
    "/items/{sku_id}",
    response_model=CartResponse,
    response_model_exclude_none=True,
    responses=item_errors,
)
async def update_cart_item(
    sku_id: uuid.UUID,
    payload: CartItemUpdateRequest,
    identity: CartIdentity = Depends(get_cart_identity),
    session: AsyncSession = Depends(get_session),
) -> CartResponse:
    service = CartService(session)
    try:
        await service.update_item(identity, sku_id, payload.quantity)
    except (CartItemNotFoundError, InsufficientStockError) as exc:
        await session.rollback()
        raise _item_error(exc) from exc
    cart = await service.get_cart(identity)
    await session.commit()
    return cart


@router.delete(
    "/items/{sku_id}",
    response_model=CartResponse,
    response_model_exclude_none=True,
    responses={404: item_errors[404]},
)
async def delete_cart_item(
    sku_id: uuid.UUID,
    identity: CartIdentity = Depends(get_cart_identity),
    session: AsyncSession = Depends(get_session),
) -> CartResponse:
    service = CartService(session)
    try:
        await service.delete_item(identity, sku_id)
    except CartItemNotFoundError as exc:
        await session.rollback()
        raise _item_error(exc) from exc
    cart = await service.get_cart(identity)
    await session.commit()
    return cart


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def clear_cart(
    identity: CartIdentity = Depends(get_cart_identity),
    session: AsyncSession = Depends(get_session),
) -> Response:
    await CartService(session).clear_cart(identity)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/validate", response_model=CartValidationResponse, response_model_exclude_none=True)
async def validate_cart(
    identity: CartIdentity = Depends(get_cart_identity),
    session: AsyncSession = Depends(get_session),
) -> CartValidationResponse:
    return await CartService(session).validate(identity)


@router.post("/merge", response_model=CartResponse, response_model_exclude_none=True)
async def merge_cart(
    x_session_id: uuid.UUID = Header(alias="X-Session-Id"),
    user_id: uuid.UUID = Depends(require_buyer_id),
    session: AsyncSession = Depends(get_session),
) -> CartResponse:
    service = CartService(session)
    await service.merge_guest_cart(user_id, str(x_session_id))
    cart = await service.get_cart(CartIdentity(user_id=user_id))
    await session.commit()
    return cart


def _item_error(exc: CartItemNotFoundError | InsufficientStockError) -> HTTPException:
    if isinstance(exc, CartItemNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "NOT_FOUND", "message": str(exc)},
        )
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": "CONFLICT", "message": str(exc)},
    )
