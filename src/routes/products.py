import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_seller_id, get_optional_seller_id
from src.config import settings
from src.database import get_session
from src.models import ProductStatus
from src.schemas.errors import Error
from src.schemas.product import (
    ProductCreate,
    ProductDetailResponse,
    ProductPaginatedResponse,
    ProductPublicResponse,
    ProductResponse,
    ProductUpdate,
)
from src.services.product_service import ProductService

router = APIRouter(prefix="/api/v1/products", tags=["products"])


@router.get("", response_model=ProductPaginatedResponse)
async def list_my_products(
    session: AsyncSession = Depends(get_session),
    seller_id: str = Depends(get_current_seller_id),
    product_status: ProductStatus | None = Query(default=None, alias="status"),
    include_deleted: bool = False,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ProductPaginatedResponse:
    try:
        seller_uuid = uuid.UUID(seller_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Invalid seller ID in token"},
        ) from exc

    return await ProductService(session).list_seller_products(
        seller_uuid,
        status=product_status,
        include_deleted=include_deleted,
        limit=limit,
        offset=offset,
    )


@router.post(
    "",
    response_model=ProductResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        400: {"model": Error, "description": "Validation error"},
        401: {"model": Error, "description": "Unauthorized"},
    },
)
async def create_product(
    product_data: ProductCreate,
    session: AsyncSession = Depends(get_session),
    seller_id: str = Depends(get_current_seller_id),
) -> ProductResponse:
    try:
        seller_uuid = uuid.UUID(seller_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Invalid seller ID in token"},
        )

    service = ProductService(session)
    try:
        product = await service.create_product(seller_uuid, product_data)
        await session.commit()
        return product
    except ValueError as e:
        await session.rollback()
        if str(e) == "Category not found":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "INVALID_REQUEST", "message": "Category not found"},
            )
        raise


@router.get(
    "/{product_id}",
    response_model=ProductDetailResponse | ProductPublicResponse,
    responses={
        200: {"description": "Product detail"},
        400: {"model": Error, "description": "Invalid request"},
        401: {"model": Error, "description": "Unauthorized"},
        404: {"model": Error, "description": "Product not found"},
    },
)
async def get_product(
    product_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    seller_id: str | None = Depends(get_optional_seller_id),
    x_service_key: str | None = Header(default=None, alias="X-Service-Key"),
) -> ProductDetailResponse | ProductPublicResponse:
    service_mode = bool(x_service_key) and x_service_key in (
        settings.mod_to_b2b_key,
        settings.b2c_catalog_key,
    )

    if not service_mode and seller_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Authorization header is missing"},
        )

    service = ProductService(session)
    try:
        product = await service.get_product(
            product_id,
            seller_id=uuid.UUID(seller_id) if not service_mode and seller_id else None,
            service_mode=service_mode,
        )
        await session.commit()
        return product
    except ValueError as e:
        await session.rollback()
        if str(e) == "Product not found":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "NOT_FOUND", "message": "Product not found"},
            )
        raise


@router.patch(
    "/{product_id}",
    response_model=ProductDetailResponse,
    responses={
        200: {"model": ProductDetailResponse, "description": "Updated"},
        400: {"model": Error, "description": "Invalid request"},
        401: {"model": Error, "description": "Unauthorized"},
        403: {"model": Error, "description": "HARD_BLOCKED product is not editable"},
        404: {"model": Error, "description": "Product not found"},
    },
)
async def update_product(
    product_id: uuid.UUID,
    product_data: ProductUpdate,
    session: AsyncSession = Depends(get_session),
    seller_id: str = Depends(get_current_seller_id),
) -> ProductDetailResponse:
    try:
        seller_uuid = uuid.UUID(seller_id)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Invalid seller ID in token"},
        ) from e

    service = ProductService(session)
    try:
        product = await service.update_product(product_id, seller_uuid, product_data)
        await session.commit()
        return product
    except ValueError as e:
        await session.rollback()
        if str(e) == "Product not found":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "NOT_FOUND", "message": "Product not found"},
            )
        if str(e) == "Cannot edit hard-blocked product":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "FORBIDDEN", "message": "Cannot edit hard-blocked product"},
            )
        if str(e) == "Category not found":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "INVALID_REQUEST", "message": "Category not found"},
            )
        raise


@router.delete(
    "/{product_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        204: {"description": "Мягкое удаление (deleted=true)"},
        400: {"model": Error, "description": "Product already deleted"},
        401: {"model": Error, "description": "Unauthorized"},
        403: {"model": Error, "description": "HARD_BLOCKED product cannot be deleted"},
        404: {"model": Error, "description": "Product not found"},
    },
)
async def delete_product(
    product_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    seller_id: str = Depends(get_current_seller_id),
) -> Response:
    try:
        seller_uuid = uuid.UUID(seller_id)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Invalid seller ID in token"},
        ) from e

    service = ProductService(session)
    try:
        await service.delete_product(product_id, seller_uuid)
        await session.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    except ValueError as e:
        await session.rollback()
        if str(e) == "Product not found":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "NOT_FOUND", "message": "Product not found"},
            )
        if str(e) == "Cannot delete hard-blocked product":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "FORBIDDEN", "message": "Cannot delete hard-blocked product"},
            )
        if str(e) == "Product already deleted":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "INVALID_REQUEST", "message": "Product already deleted"},
            )
        raise
