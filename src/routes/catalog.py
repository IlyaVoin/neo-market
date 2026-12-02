import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.security import HTTPBearer
from jose import JWTError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.buyer import read_buyer_access_token
from src.database import get_session
from src.schemas.catalog import (
    CatalogFilter,
    CatalogProductListResponse,
    CategoryFiltersResponse,
    FacetsResponse,
)
from src.schemas.errors import Error
from src.schemas.product_card import ProductCardResponse
from src.services.cart_service import CartIdentity
from src.services.catalog_b2b_client import (
    B2BUnavailableError,
    CatalogCategoryNotFoundError,
    CatalogParams,
)
from src.services.catalog_service import CatalogService, InvalidSortError
from src.services.product_service import ProductService

router = APIRouter(prefix="/api/v1/catalog", tags=["catalog"])
optional_security = HTTPBearer(auto_error=False)


async def _optional_identity(
    request: Request,
    x_session_id: str | None = Header(default=None, alias="X-Session-Id"),
) -> CartIdentity | None:
    credentials = await optional_security(request)
    if credentials is not None:
        try:
            return CartIdentity(user_id=read_buyer_access_token(credentials.credentials))
        except (JWTError, KeyError, ValueError):
            pass
    if x_session_id:
        return CartIdentity(session_id=x_session_id)
    return None


_FILTER_FIELDS = {"category_id", "price_min", "price_max", "seller_id"}


def _parse_filters(request: Request, **defaults) -> CatalogFilter:
    fields = defaults.copy()
    attributes: dict[str, list[str]] = {}
    for key, value in request.query_params.multi_items():
        for prefix in ("filter[", "filters["):
            if not key.startswith(prefix) or not key.endswith("]"):
                continue
            name = key[len(prefix) : -1]
            if name in _FILTER_FIELDS:
                fields[name] = value
            else:
                if name.startswith("attributes]["):
                    name = name.removeprefix("attributes][")
                name = name.removesuffix("][")
                if name:
                    attributes.setdefault(name, []).append(value)
            break
    return CatalogFilter.model_validate(fields | {"attributes": attributes})


def _category_not_found(exc: CatalogCategoryNotFoundError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={"code": "NOT_FOUND", "message": str(exc)},
    )


def _unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail={"code": "BAD_GATEWAY", "message": "Каталог временно недоступен"},
    )


@router.get(
    "/products",
    response_model=CatalogProductListResponse,
    openapi_extra={
        "parameters": [
            {
                "name": "filter",
                "in": "query",
                "style": "deepObject",
                "explode": True,
                "schema": CatalogFilter.model_json_schema(),
            }
        ],
    },
    responses={
        200: {"model": CatalogProductListResponse, "description": "Страница каталога"},
        400: {"model": Error, "description": "Invalid sort parameter"},
        404: {"model": Error, "description": "Category not found"},
        502: {"model": Error, "description": "B2B unavailable"},
    },
)
async def catalog_products(
    request: Request,
    session: AsyncSession = Depends(get_session),
    identity: CartIdentity | None = Depends(_optional_identity),
    category_id: uuid.UUID | None = Query(default=None),
    price_min: int | None = Query(default=None, ge=0),
    price_max: int | None = Query(default=None, ge=0),
    q: str | None = Query(default=None, max_length=200),
    sort: str = Query(default="popularity"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> CatalogProductListResponse:
    service = CatalogService(session)
    params = CatalogParams(
        **_parse_filters(
            request,
            category_id=category_id,
            price_min=price_min,
            price_max=price_max,
        ).model_dump(),
        q=q,
        sort=sort,
        limit=limit,
        offset=offset,
    )
    try:
        return await service.search(params, identity)
    except InvalidSortError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_REQUEST", "message": str(exc)},
        ) from exc
    except CatalogCategoryNotFoundError as exc:
        raise _category_not_found(exc) from exc
    except (B2BUnavailableError, DBAPIError, SQLAlchemyTimeoutError) as exc:
        raise _unavailable() from exc


@router.get(
    "/products/{product_id}",
    response_model=ProductCardResponse,
    responses={
        200: {"model": ProductCardResponse, "description": "Карточка товара B2C"},
        404: {"model": Error, "description": "Not found"},
        502: {"model": Error, "description": "B2B unavailable"},
    },
)
async def product_card(
    product_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
) -> ProductCardResponse:
    service = ProductService(session)
    try:
        return await service.get_product_card(product_id)
    except (DBAPIError, SQLAlchemyTimeoutError) as exc:
        raise _unavailable() from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "NOT_FOUND", "message": str(exc)},
        ) from exc


@router.get(
    "/facets",
    response_model=FacetsResponse,
    responses={
        200: {"model": FacetsResponse, "description": "Фасеты с подсчётами"},
        502: {"model": Error, "description": "B2B unavailable"},
    },
)
async def catalog_facets(
    request: Request,
    session: AsyncSession = Depends(get_session),
    category_id: uuid.UUID | None = Query(default=None),
) -> FacetsResponse:
    service = CatalogService(session)
    try:
        return await service.facets(
            CatalogParams(**_parse_filters(request, category_id=category_id).model_dump())
        )
    except CatalogCategoryNotFoundError as exc:
        raise _category_not_found(exc) from exc
    except (B2BUnavailableError, DBAPIError, SQLAlchemyTimeoutError) as exc:
        raise _unavailable() from exc


@router.get(
    "/categories/{category_id}/filters",
    response_model=CategoryFiltersResponse,
    responses={
        200: {"model": CategoryFiltersResponse, "description": "Доступные фильтры"},
        502: {"model": Error, "description": "B2B unavailable"},
    },
)
async def catalog_category_filters(
    category_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
) -> CategoryFiltersResponse:
    service = CatalogService(session)
    try:
        return await service.category_filters(category_id)
    except CatalogCategoryNotFoundError as exc:
        raise _category_not_found(exc) from exc
    except (B2BUnavailableError, DBAPIError, SQLAlchemyTimeoutError) as exc:
        raise _unavailable() from exc
