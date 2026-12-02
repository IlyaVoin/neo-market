import secrets
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.security import APIKeyHeader
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.database import get_session
from src.schemas.errors import Error
from src.schemas.product import (
    ProductPublicPaginatedResponse,
    ProductPublicResponse,
    PublicProductBatchRequest,
)
from src.services.product_service import ProductService

service_key_header = APIKeyHeader(name="X-Service-Key", auto_error=False)


def verify_catalog_key(key: str | None = Depends(service_key_header)) -> None:
    if not key or not secrets.compare_digest(key.encode(), settings.b2c_catalog_key.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Invalid or missing X-Service-Key"},
        )


router = APIRouter(
    prefix="/api/v1/public/products",
    tags=["Public Catalog"],
    dependencies=[Depends(verify_catalog_key)],
    responses={401: {"model": Error, "description": "Unauthorized"}},
)


@router.get(
    "",
    response_model=ProductPublicPaginatedResponse,
    operation_id="listPublicProducts",
    openapi_extra={
        "parameters": [
            {
                "name": "filters",
                "in": "query",
                "style": "deepObject",
                "explode": True,
                "schema": {
                    "type": "object",
                    "additionalProperties": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                            {"type": "number"},
                            {"type": "boolean"},
                        ],
                    },
                },
            }
        ],
    },
)
async def list_public_products(
    request: Request,
    session: AsyncSession = Depends(get_session),
    category_id: uuid.UUID | None = None,
    search: str | None = Query(default=None, min_length=3),
    seller_id: uuid.UUID | None = None,
    min_price: int | None = Query(default=None, ge=0),
    max_price: int | None = Query(default=None, ge=0),
    sort: Literal["price_asc", "price_desc", "created_desc", "popular"] = "created_desc",
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ProductPublicPaginatedResponse:
    filters: dict[str, list[str]] = {}
    for key, value in request.query_params.multi_items():
        if key.startswith("filters[") and key.endswith("]") and key[8:-1]:
            filters.setdefault(key[8:-1], []).append(value)

    return await ProductService(session).list_public_products(
        category_id=category_id,
        search=search,
        seller_id=seller_id,
        min_price=min_price,
        max_price=max_price,
        filters=filters,
        sort=sort,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/batch", response_model=list[ProductPublicResponse], operation_id="batchPublicProducts"
)
async def batch_public_products(
    body: PublicProductBatchRequest,
    session: AsyncSession = Depends(get_session),
) -> list[ProductPublicResponse]:
    return await ProductService(session).batch_public_products(body.product_ids)
