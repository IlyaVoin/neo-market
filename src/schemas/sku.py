import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


class SKUCharacteristicCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    value: str


class SKUImageCreate(BaseModel):
    url: str
    ordering: int = 0


class SKUImageResponse(SKUImageCreate):
    id: uuid.UUID
    ordering: int


class SKUCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: uuid.UUID
    name: Annotated[str, Field(min_length=1, max_length=255)]
    price: Annotated[int, Field(ge=0, description="Price in kopecks")]
    cost_price: int | None = None
    article: str | None = None
    discount: Annotated[int, Field(ge=0, description="Discount in kopecks")] = 0
    images: list[SKUImageCreate] = Field(default_factory=list)
    image: Annotated[str, Field(min_length=1, max_length=1000)] | None = Field(
        default=None, json_schema_extra={"deprecated": True}
    )
    characteristics: list[SKUCharacteristicCreate] = Field(default_factory=list)


class SKUCharacteristicResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    name: str
    value: str


class SKUPublicResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    product_id: uuid.UUID
    name: str
    price: int
    article: str | None
    stock_quantity: int
    discount: int
    images: list[SKUImageResponse]
    active_quantity: int
    characteristics: list[SKUCharacteristicResponse]


class SKUResponse(SKUPublicResponse):
    cost_price: int | None
    reserved_quantity: int
    created_at: datetime
    updated_at: datetime
