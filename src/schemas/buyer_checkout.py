import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class AddressCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    country: Annotated[str, Field(min_length=1, max_length=100)]
    city: Annotated[str, Field(min_length=1, max_length=200)]
    street: Annotated[str, Field(min_length=1, max_length=200)]
    building: Annotated[str, Field(min_length=1, max_length=50)]
    region: Annotated[str, Field(max_length=200)] | None = None
    apartment: Annotated[str, Field(max_length=50)] | None = None
    postal_code: Annotated[str, Field(max_length=20)] | None = None
    recipient_name: Annotated[str, Field(max_length=200)] | None = None
    recipient_phone: Annotated[str, Field(pattern=r"^\+?[0-9]{10,15}$")] | None = None
    is_default: bool = False
    comment: Annotated[str, Field(max_length=500)] | None = None


class AddressResponse(AddressCreateRequest):
    # Old checkout records can lack structured delivery components.
    country: Annotated[str, Field(max_length=100)]
    city: Annotated[str, Field(max_length=200)]
    street: Annotated[str, Field(max_length=200)]
    building: Annotated[str, Field(max_length=50)]
    id: uuid.UUID
    created_at: datetime


class PaymentMethodCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["CARD", "SBP", "WALLET"]
    card_last4: Annotated[str, Field(pattern=r"^[0-9]{4}$")] | None = None
    card_brand: Literal["VISA", "MASTERCARD", "MIR"] | None = None
    is_default: bool = False


class PaymentMethodResponse(PaymentMethodCreateRequest):
    id: uuid.UUID
    created_at: datetime
