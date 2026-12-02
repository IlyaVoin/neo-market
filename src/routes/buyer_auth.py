import hmac
import secrets
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, status
from jose import JWTError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from src.auth.buyer import (
    buyer_password_digest,
    buyer_unauthorized,
    issue_buyer_tokens,
    read_buyer_refresh_token,
)
from src.database import get_session
from src.models.buyer import Buyer
from src.schemas.buyer_auth import BuyerRegisterRequest, LoginRequest, RefreshRequest, TokenResponse
from src.services.cart_service import CartService

router = APIRouter(prefix="/api/v1/auth", tags=["Auth"])


def _tokens(user_id: uuid.UUID) -> TokenResponse:
    access, refresh, expires_in = issue_buyer_tokens(user_id)
    return TokenResponse(
        access_token=access,
        refresh_token=refresh,
        expires_in=expires_in,
        user_id=user_id,
    )


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register_buyer(
    payload: BuyerRegisterRequest,
    session: AsyncSession = Depends(get_session),
) -> TokenResponse:
    salt = secrets.token_bytes(16)
    digest = await run_in_threadpool(buyer_password_digest, payload.password, salt)
    buyer = Buyer(
        email=payload.email.casefold(),
        first_name=payload.first_name,
        last_name=payload.last_name,
        phone=payload.phone,
        password_salt=salt,
        password_digest=digest,
    )
    session.add(buyer)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "CONFLICT", "message": "Email is already registered"},
        ) from exc

    return _tokens(buyer.id)


@router.post("/login")
async def login_buyer(
    payload: LoginRequest,
    session: AsyncSession = Depends(get_session),
    x_session_id: uuid.UUID | None = Header(default=None, alias="X-Session-Id"),
) -> TokenResponse:
    buyer = await session.scalar(select(Buyer).where(Buyer.email == payload.email.casefold()))
    salt = buyer.password_salt if buyer is not None else bytes(16)
    digest = await run_in_threadpool(buyer_password_digest, payload.password, salt)
    if buyer is None or not hmac.compare_digest(digest, buyer.password_digest):
        raise buyer_unauthorized()

    if x_session_id is not None:
        await CartService(session).merge_guest_cart(buyer.id, str(x_session_id))
        await session.commit()

    return _tokens(buyer.id)


@router.post("/refresh")
async def refresh_buyer_token(
    payload: RefreshRequest,
    session: AsyncSession = Depends(get_session),
) -> TokenResponse:
    try:
        buyer_id = read_buyer_refresh_token(payload.refresh_token)
    except (JWTError, ValueError) as exc:
        raise buyer_unauthorized() from exc
    if await session.get(Buyer, buyer_id) is None:
        raise buyer_unauthorized()
    return _tokens(buyer_id)
