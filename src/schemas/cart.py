import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

UnavailableReason = Literal[
    "OUT_OF_STOCK",
    "PRODUCT_BLOCKED",
    "PRODUCT_DELETED",
    "PRODUCT_DELISTED",
    "ON_MODERATION",
]


class CartItemAddRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: uuid.UUID
    quantity: Annotated[int, Field(ge=1)]


class CartItemUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quantity: Annotated[int, Field(ge=1)]


class ImageRef(BaseModel):
    id: uuid.UUID
    url: str
    ordering: Annotated[int, Field(ge=0)]


class CartItemView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: uuid.UUID
    product_id: uuid.UUID
    name: str
    quantity: int
    unit_price: int
    line_total: int
    available_quantity: int
    is_available: bool
    image: ImageRef | None = None
    unavailable_reason: UnavailableReason | None = None


class CartSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total_amount: int
    total_items: int
    unavailable_count: int
    checkout_ready: bool


class CheckoutItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: uuid.UUID
    quantity: int


class CheckoutPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[CheckoutItem]


class CartResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[CartItemView]
    items_count: int
    subtotal: int
    is_valid: bool
    summary: CartSummary
    checkout_payload: CheckoutPayload


class CartValidationIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sku_id: uuid.UUID
    type: Literal[
        "PRICE_CHANGED", "OUT_OF_STOCK", "QUANTITY_REDUCED", "PRODUCT_BLOCKED", "PRODUCT_DELETED"
    ]
    message: str
    old_value: str | int | None = None
    new_value: str | int | None = None


class CartValidationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_valid: bool
    cart: CartResponse
    issues: list[CartValidationIssue]
