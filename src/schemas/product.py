import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from src.schemas.sku import SKUPublicResponse, SKUResponse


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


class ProductShortResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    slug: str | None
    status: str
    category_id: uuid.UUID
    deleted: bool
    created_at: datetime
    min_price: int | None = None
    cover_image: str | None = None


class ProductPublicShortResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    slug: str | None
    status: str
    category_id: uuid.UUID
    created_at: datetime
    min_price: int
    cover_image: str | None = None


class ProductPublicPaginatedResponse(BaseModel):
    items: list[ProductPublicShortResponse]
    total_count: int
    limit: int
    offset: int


class ProductPaginatedResponse(BaseModel):
    items: list[ProductShortResponse]
    total_count: int
    limit: int
    offset: int


class PublicProductBatchRequest(BaseModel):
    product_ids: list[uuid.UUID] = Field(max_length=100)
