import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from src.schemas.sku import SKUCharacteristicResponse, SKUPublicResponse, SKUResponse


class Error(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    details: dict | None = None


class ProductImageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: Annotated[str, Field(min_length=1, max_length=1000)]
    ordering: Annotated[int, Field(ge=0)] = 0


class ProductCharacteristicCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=255)]
    value: Annotated[str, Field(min_length=1)]


class ProductCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, Field(min_length=1, max_length=255)]
    description: Annotated[str, Field(min_length=1, max_length=5000)]
    category_id: uuid.UUID
    slug: str | None = None
    images: list[ProductImageCreate] = Field(default_factory=list)
    characteristics: list[ProductCharacteristicCreate] = []


class ProductUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    description: Annotated[str, Field(min_length=1, max_length=5000)] | None = None
    category_id: uuid.UUID | None = None


class ProductImageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    url: str
    ordering: int


class ProductCharacteristicResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    name: str
    value: str


class ProductResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    seller_id: uuid.UUID
    category_id: uuid.UUID
    title: str
    slug: str | None
    description: str
    status: str
    deleted: bool
    blocking_reason_id: uuid.UUID | None
    moderator_comment: str | None
    images: list[ProductImageResponse]
    characteristics: list[ProductCharacteristicResponse]
    skus: list = []
    created_at: datetime
    updated_at: datetime


class BlockingReason(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    title: str
    comment: str


class FieldReport(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    field_name: str
    sku_id: uuid.UUID | None = None
    comment: str


class ProductPublicResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    seller_id: uuid.UUID
    category_id: uuid.UUID
    title: str
    slug: str | None
    description: str
    status: str
    images: list[ProductImageResponse]
    characteristics: list[ProductCharacteristicResponse]
    skus: list[SKUPublicResponse]
    created_at: datetime
    updated_at: datetime


class ProductDetailResponse(ProductPublicResponse):
    deleted: bool
    blocking_reason_id: uuid.UUID | None
    moderator_comment: str | None
    blocked: bool
    blocking_reason: BlockingReason | None
    field_reports: list[FieldReport]
    skus: list[SKUResponse]


class SKUListResponse(BaseModel):
    """Витринный SKU — без cost_price и reserved_quantity (B2C catalog mode)."""

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    product_id: uuid.UUID
    name: str
    price: int
    discount: int
    image: str
    active_quantity: int
    characteristics: list[SKUCharacteristicResponse]
    created_at: datetime
    updated_at: datetime


class ProductPublicShortResponse(BaseModel):
    """Публичная карточка товара для B2C-каталога (без чувствительных полей)."""

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    category_id: uuid.UUID
    title: str
    slug: str | None
    description: str
    status: str
    images: list[ProductImageResponse]
    characteristics: list[ProductCharacteristicResponse]
    skus: list[SKUListResponse] = []
    created_at: datetime
    updated_at: datetime


class ProductPublicPaginatedResponse(BaseModel):
    """Пагинированный ответ catalogs-режима GET /api/v1/products."""

    model_config = ConfigDict(extra="forbid")

    items: list[ProductPublicShortResponse]
    total_count: int
    limit: int
    offset: int
