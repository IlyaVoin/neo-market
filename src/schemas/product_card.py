import uuid
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from src.schemas.cart import ImageRef
from src.schemas.product import ProductCharacteristicResponse
from src.schemas.sku import SKUCharacteristicResponse


class ProductCardSku(BaseModel):
    """SKU для B2C-карточки. Явный allowlist: нет cost_price и reserved_quantity."""

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    name: str
    price: int
    discount: int
    image: str
    active_quantity: int
    available_quantity: Annotated[int, Field(ge=0)]
    in_stock: bool
    attributes: dict[str, str]
    images: list[ImageRef]
    characteristics: list[SKUCharacteristicResponse]


class ProductCardResponse(BaseModel):
    """B2C-карточка товара. Явный allowlist: нет seller_id, blocking_reason, moderator_comment."""

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    slug: str | None
    title: str
    name: str
    min_price: int
    has_stock: bool
    description: str
    status: str
    images: list[ImageRef]
    attributes: dict[str, str]
    characteristics: list[ProductCharacteristicResponse]
    skus: list[ProductCardSku]
