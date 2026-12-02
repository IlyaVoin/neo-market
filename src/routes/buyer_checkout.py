import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.buyer import require_buyer_id
from src.database import get_session
from src.models.buyer_checkout import BuyerAddress, BuyerPaymentMethod
from src.schemas.buyer_checkout import (
    AddressCreateRequest,
    AddressResponse,
    PaymentMethodCreateRequest,
    PaymentMethodResponse,
)

router = APIRouter(prefix="/api/v1/buyers/me", tags=["buyer checkout"])


@router.get("/addresses", response_model_exclude_none=True)
async def list_addresses(
    buyer_id: uuid.UUID = Depends(require_buyer_id),
    session: AsyncSession = Depends(get_session),
) -> list[AddressResponse]:
    rows = await session.scalars(
        select(BuyerAddress)
        .where(BuyerAddress.buyer_id == buyer_id)
        .order_by(BuyerAddress.created_at, BuyerAddress.id)
    )
    return [AddressResponse(id=row.id, created_at=row.created_at, **row.details) for row in rows]


@router.post("/addresses", status_code=status.HTTP_201_CREATED, response_model_exclude_none=True)
async def create_address(
    payload: AddressCreateRequest,
    buyer_id: uuid.UUID = Depends(require_buyer_id),
    session: AsyncSession = Depends(get_session),
) -> AddressResponse:
    row = BuyerAddress(buyer_id=buyer_id, details=payload.model_dump(exclude_none=True))
    session.add(row)
    await session.commit()
    return AddressResponse(id=row.id, created_at=row.created_at, **row.details)


@router.get("/payment-methods", response_model_exclude_none=True)
async def list_payment_methods(
    buyer_id: uuid.UUID = Depends(require_buyer_id),
    session: AsyncSession = Depends(get_session),
) -> list[PaymentMethodResponse]:
    rows = await session.scalars(
        select(BuyerPaymentMethod)
        .where(BuyerPaymentMethod.buyer_id == buyer_id)
        .order_by(BuyerPaymentMethod.created_at, BuyerPaymentMethod.id)
    )
    return [
        PaymentMethodResponse(id=row.id, created_at=row.created_at, **row.details) for row in rows
    ]


@router.post(
    "/payment-methods",
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def create_payment_method(
    payload: PaymentMethodCreateRequest,
    buyer_id: uuid.UUID = Depends(require_buyer_id),
    session: AsyncSession = Depends(get_session),
) -> PaymentMethodResponse:
    row = BuyerPaymentMethod(buyer_id=buyer_id, details=payload.model_dump(exclude_none=True))
    session.add(row)
    await session.commit()
    return PaymentMethodResponse(id=row.id, created_at=row.created_at, **row.details)
