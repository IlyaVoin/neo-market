import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models import (
    SKU,
    Category,
    Order,
    OrderItem,
    OrderStatus,
    Product,
    ProductBlockingReason,
    ProductCharacteristic,
    ProductImage,
    ProductStatus,
)
from src.schemas.product import (
    BlockingReason,
    FieldReport,
    ProductCharacteristicResponse,
    ProductCreate,
    ProductDetailResponse,
    ProductImageResponse,
    ProductPaginatedResponse,
    ProductPublicPaginatedResponse,
    ProductPublicResponse,
    ProductPublicShortResponse,
    ProductResponse,
    ProductShortResponse,
)
from src.schemas.product_card import ProductCardResponse, ProductCardSku
from src.schemas.sku import SKUCharacteristicResponse, SKUPublicResponse, SKUResponse
from src.services.event_publisher import EventPublisher
from src.services.moderation_approval_service import is_product_hard_blocked


class ProductService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create_product(
        self,
        seller_id: uuid.UUID,
        product_data: ProductCreate,
    ) -> ProductResponse:
        await self._validate_category(product_data.category_id)

        slug = product_data.slug
        if "slug" not in product_data.model_fields_set:
            slug = self._generate_slug(product_data.title)

        product = Product(
            seller_id=seller_id,
            category_id=product_data.category_id,
            title=product_data.title,
            description=product_data.description,
            slug=slug,
        )

        self.session.add(product)
        await self.session.flush()

        for img_data in product_data.images:
            image = ProductImage(
                product_id=product.id,
                url=img_data.url,
                ordering=img_data.ordering,
            )
            self.session.add(image)

        for char_data in product_data.characteristics:
            characteristic = ProductCharacteristic(
                product_id=product.id,
                name=char_data.name,
                value=char_data.value,
            )
            self.session.add(characteristic)

        await self.session.flush()

        stmt = (
            select(Product)
            .options(
                selectinload(Product.images),
                selectinload(Product.characteristics),
            )
            .where(Product.id == product.id)
        )
        result = await self.session.execute(stmt)
        product_with_relations = result.scalar_one()

        return self._to_response(product_with_relations)

    async def _validate_category(self, category_id: uuid.UUID) -> None:
        stmt = select(Category).where(Category.id == category_id)
        result = await self.session.execute(stmt)
        category = result.scalar_one_or_none()
        if category is None:
            raise ValueError("Category not found")

    def _generate_slug(self, title: str) -> str:
        import re
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", title.lower()).strip("-")
        return slug[:255] if slug else "product"

    async def get_product(
        self,
        product_id: uuid.UUID,
        seller_id: uuid.UUID | None = None,
        *,
        service_mode: bool = False,
    ) -> ProductDetailResponse | ProductPublicResponse:
        stmt = (
            select(Product)
            .options(
                selectinload(Product.images),
                selectinload(Product.characteristics),
                selectinload(Product.skus).selectinload(SKU.characteristics),
            )
            .where(Product.id == product_id)
        )
        result = await self.session.execute(stmt)
        product = result.scalar_one_or_none()

        if product is None:
            raise ValueError("Product not found")

        if not service_mode and product.seller_id != seller_id:
            raise ValueError("Product not found")

        if service_mode:
            return self._to_public_detail(product)
        return await self._to_detail_response(product)

    async def get_product_card(
        self,
        product_id: uuid.UUID,
    ) -> ProductCardResponse:
        """B2C-карточка товара. Только MODERATED и не удалённый; без cost_price/reserved_quantity."""
        stmt = (
            select(Product)
            .options(
                selectinload(Product.images),
                selectinload(Product.characteristics),
                selectinload(Product.skus).selectinload(SKU.characteristics),
            )
            .where(Product.id == product_id)
        )
        result = await self.session.execute(stmt)
        product = result.scalar_one_or_none()

        if product is None or product.status != ProductStatus.MODERATED or product.deleted:
            raise ValueError("Product not found")

        available_prices = [sku.price for sku in product.skus if sku.active_quantity > 0]
        return ProductCardResponse(
            id=product.id,
            slug=product.slug,
            title=product.title,
            name=product.title,
            min_price=min(available_prices, default=0),
            has_stock=bool(available_prices),
            description=product.description,
            status=product.status.value,
            images=[
                {"id": image.id, "url": image.url, "ordering": image.ordering}
                for image in product.images
            ],
            attributes={char.name: char.value for char in product.characteristics},
            characteristics=[
                ProductCharacteristicResponse.model_validate(char)
                for char in product.characteristics
            ],
            skus=[
                ProductCardSku(
                    id=sku.id,
                    name=sku.name,
                    price=sku.price,
                    discount=sku.discount,
                    image=sku.image,
                    active_quantity=sku.active_quantity,
                    available_quantity=max(0, sku.active_quantity),
                    in_stock=sku.active_quantity > 0,
                    attributes={char.name: char.value for char in sku.characteristics},
                    images=[
                        image | {"ordering": max(0, image["ordering"])}
                        for image in sku.image_payload()
                    ],
                    characteristics=[
                        SKUCharacteristicResponse.model_validate(char)
                        for char in sku.characteristics
                    ],
                )
                for sku in product.skus
            ],
        )

    async def update_product(
        self,
        product_id: uuid.UUID,
        seller_id: uuid.UUID,
        product_data,
    ) -> ProductDetailResponse:
        stmt = (
            select(Product)
            .where(Product.id == product_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        result = await self.session.execute(stmt)
        product = result.scalar_one_or_none()

        if product is None or product.seller_id != seller_id:
            raise ValueError("Product not found")

        if await is_product_hard_blocked(self.session, product):
            raise ValueError("Cannot edit hard-blocked product")

        publisher = EventPublisher(self.session)
        changes = {
            name: value
            for name, value in product_data.model_dump(exclude_none=True).items()
            if value != getattr(product, name)
        }
        needs_remoderation = bool(changes) and product.status in (
            ProductStatus.ON_MODERATION, ProductStatus.MODERATED, ProductStatus.BLOCKED,
        )
        before = await publisher.moderation_snapshot(product.id) if needs_remoderation else None

        if product_data.title is not None:
            product.title = product_data.title
        if product_data.description is not None:
            product.description = product_data.description
        if product_data.category_id is not None:
            await self._validate_category(product_data.category_id)
            product.category_id = product_data.category_id

        if needs_remoderation:
            product.status = ProductStatus.ON_MODERATION
            await publisher.publish_moderation_event("EDITED", product, before=before)

        await self.session.flush()

        stmt = (
            select(Product)
            .options(
                selectinload(Product.images),
                selectinload(Product.characteristics),
                selectinload(Product.skus).selectinload(SKU.characteristics),
            )
            .where(Product.id == product.id)
        )
        result = await self.session.execute(stmt)
        product = result.scalar_one()
        return await self._to_detail_response(product)

    async def delete_product(self, product_id: uuid.UUID, seller_id: uuid.UUID) -> None:
        stmt = select(Product).where(Product.id == product_id).with_for_update()
        result = await self.session.execute(stmt)
        product = result.scalar_one_or_none()

        if product is None or product.seller_id != seller_id:
            raise ValueError("Product not found")

        if await is_product_hard_blocked(self.session, product):
            raise ValueError("Cannot delete hard-blocked product")

        if product.deleted:
            raise ValueError("Product already deleted")

        product.deleted = True
        await self.session.flush()

    @staticmethod
    def _public_visibility():
        return (
            Product.status == ProductStatus.MODERATED,
            Product.deleted.is_(False),
            Product.skus.any(SKU.active_quantity > 0),
        )

    @staticmethod
    def _cover_image():
        return (
            select(ProductImage.url)
            .where(ProductImage.product_id == Product.id)
            .order_by(ProductImage.ordering, ProductImage.id)
            .limit(1)
            .scalar_subquery()
        )

    async def list_public_products(
        self,
        *,
        category_id: uuid.UUID | None,
        search: str | None,
        seller_id: uuid.UUID | None,
        min_price: int | None,
        max_price: int | None,
        filters: dict[str, list[str]],
        sort: str,
        limit: int,
        offset: int,
    ) -> ProductPublicPaginatedResponse:
        price = (
            select(func.min(SKU.price))
            .where(SKU.product_id == Product.id, SKU.active_quantity > 0)
            .scalar_subquery()
        )
        clauses = list(self._public_visibility())
        if category_id is not None:
            clauses.append(Product.category_id == category_id)
        if seller_id is not None:
            clauses.append(Product.seller_id == seller_id)
        if search:
            clauses.append(
                or_(
                    Product.title.icontains(search, autoescape=True),
                    Product.description.icontains(search, autoescape=True),
                )
            )
        if min_price is not None:
            clauses.append(price >= min_price)
        if max_price is not None:
            clauses.append(price <= max_price)
        clauses.extend(
            Product.characteristics.any(
                (ProductCharacteristic.name == name) & ProductCharacteristic.value.in_(values)
            )
            for name, values in filters.items()
        )

        stmt = select(
            Product.id, Product.title, Product.slug, Product.status, Product.category_id,
            Product.created_at, price.label("min_price"), self._cover_image().label("cover_image"),
        ).where(*clauses)
        if sort == "price_asc":
            stmt = stmt.order_by(price.asc())
        elif sort == "price_desc":
            stmt = stmt.order_by(price.desc())
        elif sort == "popular":
            sold_quantity = (
                select(func.coalesce(func.sum(OrderItem.quantity), 0))
                .join(Order, Order.id == OrderItem.order_id)
                .where(OrderItem.product_id == Product.id, Order.status != OrderStatus.CANCELLED)
                .scalar_subquery()
            )
            stmt = stmt.order_by(sold_quantity.desc())

        return ProductPublicPaginatedResponse(
            items=[
                ProductPublicShortResponse.model_validate(row)
                for row in (await self.session.execute(
                    stmt.order_by(Product.created_at.desc(), Product.id).limit(limit).offset(offset)
                )).mappings()
            ],
            total_count=await self.session.scalar(select(func.count()).select_from(Product).where(*clauses)),
            limit=limit,
            offset=offset,
        )

    async def batch_public_products(
        self, product_ids: list[uuid.UUID]
    ) -> list[ProductPublicResponse]:
        if not product_ids:
            return []
        stmt = (
            select(Product)
            .options(
                selectinload(Product.images),
                selectinload(Product.characteristics),
                selectinload(Product.skus).selectinload(SKU.characteristics),
            )
            .where(Product.id.in_(product_ids), *self._public_visibility())
        )
        products = {product.id: product for product in await self.session.scalars(stmt)}
        return [
            self._to_public_detail(products[product_id], in_stock_only=True)
            for product_id in dict.fromkeys(product_ids)
            if product_id in products
        ]

    async def list_seller_products(
        self,
        seller_id: uuid.UUID,
        *,
        status: ProductStatus | None,
        include_deleted: bool,
        limit: int,
        offset: int,
    ) -> ProductPaginatedResponse:
        clauses = [Product.seller_id == seller_id]
        if status is not None:
            clauses.append(Product.status == status)
        if not include_deleted:
            clauses.append(Product.deleted.is_(False))
        price = select(func.min(SKU.price)).where(SKU.product_id == Product.id).scalar_subquery()
        stmt = (
            select(
                Product.id, Product.title, Product.slug, Product.status, Product.category_id,
                Product.deleted, Product.created_at, price.label("min_price"),
                self._cover_image().label("cover_image"),
            )
            .where(*clauses)
            .order_by(Product.created_at.desc(), Product.id)
            .limit(limit)
            .offset(offset)
        )
        return ProductPaginatedResponse(
            items=[
                ProductShortResponse.model_validate(row)
                for row in (await self.session.execute(stmt)).mappings()
            ],
            total_count=await self.session.scalar(select(func.count()).select_from(Product).where(*clauses)),
            limit=limit,
            offset=offset,
        )

    def _to_public_detail(
        self, product: Product, *, in_stock_only: bool = False
    ) -> ProductPublicResponse:
        return ProductPublicResponse(
            id=product.id,
            seller_id=product.seller_id,
            category_id=product.category_id,
            title=product.title,
            slug=product.slug,
            description=product.description,
            status=product.status.value,
            images=[ProductImageResponse.model_validate(image) for image in product.images],
            characteristics=[
                ProductCharacteristicResponse.model_validate(char)
                for char in product.characteristics
            ],
            skus=[
                SKUPublicResponse(
                    id=sku.id,
                    product_id=sku.product_id,
                    name=sku.name,
                    price=sku.price,
                    discount=sku.discount,
                    stock_quantity=sku.active_quantity + sku.reserved_quantity,
                    active_quantity=sku.active_quantity,
                    article=sku.article,
                    images=sku.image_payload(),
                    characteristics=[
                        SKUCharacteristicResponse.model_validate(char)
                        for char in sku.characteristics
                    ],
                )
                for sku in product.skus
                if not in_stock_only or sku.active_quantity > 0
            ],
            created_at=product.created_at,
            updated_at=product.updated_at,
        )

    async def _to_detail_response(self, product: Product) -> ProductDetailResponse:
        blocked = product.status in (ProductStatus.BLOCKED, ProductStatus.HARD_BLOCKED)
        blocking_reason = None
        if blocked and product.blocking_reason_id is not None:
            title = product.blocking_reason_title
            if title is None:
                # Older verdicts only stored the reason ID.
                reason = await self.session.get(ProductBlockingReason, product.blocking_reason_id)
                title = reason.title if reason is not None else None
            if title is not None:
                blocking_reason = BlockingReason(
                    id=product.blocking_reason_id,
                    title=title,
                    comment=product.moderator_comment or "",
                )

        public = self._to_public_detail(product)
        return ProductDetailResponse(
            **public.model_dump(exclude={"skus"}),
            deleted=product.deleted,
            blocking_reason_id=product.blocking_reason_id,
            moderator_comment=product.moderator_comment,
            blocked=blocked,
            blocking_reason=blocking_reason,
            field_reports=[
                FieldReport(
                    field_name=report.get("field_name", ""),
                    sku_id=report.get("sku_id"),
                    comment=report.get("comment") or "",
                )
                for report in product.field_reports or []
            ],
            skus=[
                SKUResponse(
                    **public_sku.model_dump(),
                    cost_price=sku.cost_price,
                    reserved_quantity=sku.reserved_quantity,
                    created_at=sku.created_at,
                    updated_at=sku.updated_at,
                )
                for sku, public_sku in zip(product.skus, public.skus, strict=True)
            ],
        )

    def _to_response(self, product: Product) -> ProductResponse:
        return ProductResponse(
            id=product.id,
            seller_id=product.seller_id,
            category_id=product.category_id,
            title=product.title,
            slug=product.slug,
            description=product.description,
            status=product.status.value,
            deleted=product.deleted,
            blocking_reason_id=product.blocking_reason_id,
            moderator_comment=product.moderator_comment,
            images=[
                ProductImageResponse(
                    id=img.id,
                    url=img.url,
                    ordering=img.ordering,
                )
                for img in product.images
            ],
            characteristics=[
                ProductCharacteristicResponse(
                    id=char.id,
                    name=char.name,
                    value=char.value,
                )
                for char in product.characteristics
            ],
            skus=[],
            created_at=product.created_at,
            updated_at=product.updated_at,
        )
