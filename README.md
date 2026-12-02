# NeoMarket B2B — API кабинета продавца

Реализация backend для B2B-кабинета продавца NeoMarket: товары и SKU, складской резерв,
корзина, каталог, заказы, модерация товаров и интеграция между сервисами (B2B ↔ Moderation ↔ B2C).

- **Приложение:** FastAPI, `title="NeoMarket B2B API"`, `version="0.1.0"`.
- **Аутентификация:** JWT для продавцов и модераторов (`sub` = seller_id/moderator_id); сервисные вызовы — по `X-Service-Key`.
- **События:** outbox-паттерн; интеграционные эндпоинты защищены service-key и идемпотентны.

## Стек

- **FastAPI** (ASGI, Pydantic v2 схемы)
- **SQLAlchemy 2.0** + **asyncpg** (async-сессии, UUID как PostgreSQL `uuid`)
- **Alembic** — миграции БД (001…009)
- **Pytest** + **pytest-asyncio** + **httpx** (AsyncClient, ASGITransport); SQLite in-memory для тестов
- **Docker** + **docker-compose** (приложение + PostgreSQL 15)
- **JWT**: `python-jose` (валидация токенов, `sub` = идентификатор субъекта)

## Структура проекта

```
neo-market/
├── src/
│   ├── main.py                      # FastAPI app, регистрация роутеров, error-handlers
│   ├── config.py                    # Settings (pydantic-settings, env/.env)
│   ├── database.py                  # Engine, sessionmaker, Base (expire_on_commit=False)
│   ├── auth/dependencies.py         # get_current_seller_id, get_optional_seller_id, moderator
│   ├── models/
│   │   ├── enums.py                 # ProductStatus, OrderStatus, ModerationStatus
│   │   ├── seller.py / category.py  # Seller, Category
│   │   ├── product.py               # Product, ProductImage, ProductCharacteristic
│   │   ├── sku.py                   # SKU, SKUCharacteristic
│   │   ├── inventory.py             # ReserveOperation
│   │   ├── moderation.py            # ProcessedEvent (идемпотентность приёма событий)
│   │   ├── product_moderation.py    # ProductModeration (карточка модерации, аудиты)
│   │   ├── product_blocking_reason.py # ProductBlockingReason (справочник причин, hard_block)
│   │   ├── cart.py                  # CartItem
│   │   ├── order.py                 # Order, OrderItem
│   │   └── outbox.py                # OutboxEvent
│   ├── schemas/
│   │   ├── product.py / sku.py / errors.py
│   │   ├── moderation.py            # DeclineRequest, ApproveRequest, события
│   │   ├── inventory.py / cart.py / catalog.py / product_card.py / order.py
│   ├── routes/
│   │   ├── products.py / skus.py / inventory.py
│   │   ├── moderation.py / cart.py / catalog.py / orders.py
│   └── services/
│       ├── product_service.py / sku_service.py
│       ├── inventory_service.py / cart_service.py / catalog_service.py
│       ├── order_service.py / moderation_service.py / moderation_approval_service.py
│       ├── event_publisher.py       # outbox → B2B
│       ├── b2b_client.py / catalog_b2b_client.py  # исходящие интеграционные вызовы
├── migrations/versions/001…009       # Alembic-миграции (вкл. сид blocking_reasons)
├── tests/                            # pytest (см. раздел «Тесты»)
├── Dockerfile / docker-compose.yml / pyproject.toml / requirements.txt
```

## Быстрый старт

### Docker Compose

```bash
docker-compose up --build
```

Приложение:
1. ждёт готовности PostgreSQL (healthcheck);
2. выполняет `alembic upgrade head`;
3. стартует на `http://0.0.0.0:8000`.

### Локальная разработка

```bash
pip install -r requirements.txt

export DATABASE_URL="postgresql+asyncpg://postgres:postgres@localhost:5432/neomarket"
export JWT_SECRET="your-secret-key"

alembic upgrade head
uvicorn src.main:app --host 0.0.0.0 --port 8000 --reload
```

## Тесты

```bash
# Все тесты (95 passed)
pytest -q

# Отдельные потоки
pytest tests/test_products.py tests/test_skus.py -q          # B2B-1, B2B-2
pytest tests/test_product_card.py -q                          # B2C-3 карточка товара
pytest tests/test_catalog.py -q                               # каталог
pytest tests/test_cart.py -q                                  # корзина
pytest tests/test_orders.py tests/test_order_cancel.py -q     # заказы + отмена
pytest tests/test_inventory.py -q                             # резерв/унрезерв
pytest tests/test_moderation_approve.py -q                    # MOD-3 одобрение
pytest tests/test_moderation_hard_block.py -q                 # MOD-5 жёсткая блокировка
pytest tests/test_moderation.py -q                            # MOD-1 приём событий

# Покрытие
pytest tests/ --cov=src --cov-report=term-missing

# Линтер (ruff)
ruff check src tests
```

## Аутентификация и режимы доступа

- **Продавец** — `Authorization: Bearer <JWT>`; `sub` = `seller_id`. Владение проверяется по `product.seller_id == sub`.
- **Модератор** — тот же JWT, но `sub` = `moderator_id` (эндпоинты `approve`/`decline` moderation-роутера).
- **Сервисный режим** — заголовок `X-Service-Key`:
  - `b2b_to_mod_key` — B2B → Moderation (`POST /api/v1/events/product`, приём модерации).
  - `mod_to_b2b_key` / `b2b_to_b2c_key` — Moderation→B2B и B2B→B2C события.
  - `mod_to_b2b_key` / `b2c_to_b2b_key` — доступ к service-режиму `GET /api/v1/products/{id}`.
- `seller_id`/`buyer_id`/`moderator_id` **всегда** берутся из JWT (`claims["sub"]`), никогда из тела запроса (защита от IDOR).

## API Endpoints

Все пути префиксованы (`/api/v1`). Коды ошибок выдаются единообразно: `{"code": "...", "message": "..."}`.

### Товары — `/api/v1/products`

| Метод | Путь | Назначение | Статус |
|-------|------|------------|--------|
| POST | `""` | Создать товар (B2B-1) | 201 |
| GET | `""` | Список своих товаров продавца, `limit`/`offset`/`status`/`include_deleted` | 200 |
| GET | `/{product_id}` | Карточка товара (seller/service-режимы, B2B-5) | 200 |
| PATCH | `/{product_id}` | Обновить товар | 200 |
| DELETE | `/{product_id}` | Мягкое удаление (`deleted=true`) | 204 |

**POST — тело.** Обязательны `title` (1–255), `description` (1–5000) и `category_id` (UUID). `images` (массив `{url, ordering}`) и `characteristics` (массив `{name, value}`) по умолчанию пустые. `slug` принимает строку или `null`. Если поле пропущено, сервер формирует его из названия.
**PATCH — тело:** частичное обновление (`title`, `description`, `category_id`, `images`, `characteristics`).
**Ошибки:** 400 (валидация/категория), 401 (нет/невалидный JWT), 403 (HARD_BLOCKED: «Cannot edit/delete hard-blocked product»), 404 (не найдено/чужой товар).

> `seller_id` всегда из JWT. `GET /{id}`: seller-режим отдаёт `cost_price` и `reserved_quantity`. Service-режим выдаёт публичную схему SKU и даёт доступ к карточкам любых продавцов. Чужой товар в seller-режиме → **404** (защита от перебора ID). `blocked=true` только для `BLOCKED`/`HARD_BLOCKED`.

### Публичная витрина B2B

- `GET /api/v1/public/products` возвращает страницу с краткими карточками. Доступны фильтры `category_id`, `search`, `seller_id`, диапазон цен и `filters[имя]`. `min_price` — минимальная цена SKU в наличии в копейках. Сортировка по цене использует это значение.
- `POST /api/v1/public/products/batch` принимает `{"product_ids": [...]}` (до 100 UUID) и возвращает массив полных публичных карточек доступных товаров.
- Обе операции используют `B2C_TO_B2B_KEY` и показывают товары в статусе `MODERATED`, без признака удаления и с положительным доступным остатком хотя бы одного SKU.

### SKU — `/api/v1/skus`

| Метод | Путь | Назначение | Статус |
|-------|------|------------|--------|
| POST | `""` | Создать SKU (B2B-2) | 201 |

Обязательные поля тела — `product_id` (UUID), `name` (1–255) и `price` (≥0, копейки). Дополнительно можно передать `cost_price`, `article`, `discount`, `images` (массив объектов `{url, ordering}`) и `characteristics`. Ответ 201 содержит `stock_quantity`, `article` и `images` с идентификаторами изображений.
**Ошибки:** 400 (валидация), 401, 403 (HARD_BLOCKED: «Cannot add SKU to hard-blocked product»), 404 (товар не найден/чужой).

**Побочные эффекты (канон B2B-2):**
- первый SKU для `CREATED` → товар `ON_MODERATION`, событие `CREATED` в Moderation;
- доп. SKU для `MODERATED`/`BLOCKED` → `ON_MODERATION`, событие `EDITED`;
- пока товар в `ON_MODERATION`, следующий SKU добавляется без нового события;
- фоновый обработчик доставляет события из outbox в `POST /api/v1/b2b/events` на `MODERATION_SERVICE_URL`. Повторная попытка использует исходный `idempotency_key`.

### Резерв склада — `/api/v1`

| Метод | Путь | Назначение |
|-------|------|------------|
| POST | `/reserve` | Зарезервировать SKU (алиас `/inventory/reserve`) |
| POST | `/unreserve` | Снять резерв (алиас `/inventory/unreserve`) |

Оба маршрута принимают список позиций `{sku_id, quantity}` и проверяют `X-Service-Key` по `B2C_TO_B2B_KEY`. Для резерва ключ идемпотентности — `idempotency_key`, для снятия — `order_id`. Весь резерв отклоняется с 409 при недостаточном остатке, блокировке или недоступности любого товара.

При переходе остатка SKU к нулю фоновый обработчик отправляет `SKU_OUT_OF_STOCK` на `POST /api/v1/b2b/events` сервиса `B2C_SERVICE_URL` с ключом `B2B_TO_B2C_KEY`. Прямой резерв и оформление заказа используют общий механизм.

### Корзина — `/api/v1/cart`

| Метод | Путь | Назначение | Статус |
|-------|------|------------|--------|
| GET | `""` | Содержимое корзины | 200 |
| POST | `/items` | Добавить SKU или увеличить его количество | 200 |
| PATCH | `/items/{sku_id}` | Изменить количество SKU | 200 |
| DELETE | `/items/{sku_id}` | Удалить SKU | 200 |
| DELETE | `""` | Очистить корзину | 204 |
| POST | `/validate` | Актуальная корзина и список проблем | 200 |
| POST | `/merge` | Слияние гостевой корзины с корзиной покупателя | 200 |

Добавление, изменение и удаление SKU возвращают обновлённую корзину. Недоступный товар при добавлении даёт 404, недостаточный остаток для итогового количества — 409.

Гость передаёт UUID в `X-Session-Id`. Покупатель использует JWT, полученный при регистрации или входе через `/api/v1/auth/register` или `/api/v1/auth/login`. При успешном входе с `X-Session-Id` или явном слиянии по SKU сохраняется большее количество. Обычные операции с JWT используют корзину покупателя, а остаток резервируется при checkout.

### Каталог — `/api/v1/catalog`

| Метод | Путь | Назначение | Статус |
|-------|------|------------|--------|
| GET | `/products` | Список товаров каталога (поиск, сортировка) | 200 |
| GET | `/products/{product_id}` | Карточка товара в каталоге | 200 |
| GET | `/facets` | Фасеты фильтрации | 200 |
| GET | `/categories/{category_id}/filters` | Фильтры категории | 200 |

Публичные чтения каталога доступны без служебного ключа. Фильтры списка передаются в `filter[category_id]`, `filter[seller_id]`, `filter[price_min]`, `filter[price_max]` и `filter[attributes][имя]`. Для нескольких значений атрибута ключ повторяется.

Сортировка по умолчанию `popularity` использует количество единиц в неотменённых заказах. `new` и `date_desc` сортируют по дате создания. Также поддерживаются `price_asc`, `price_desc`, `rating` и `discount_desc`.

Некорректный параметр даёт 400, отсутствующий товар или категория — 404, недоступность источника данных каталога — 502.

Карточка товара показывает все SKU с полем `available_quantity`. `min_price` считается по SKU в наличии. Если таких SKU нет, карточка возвращает `has_stock: false` и `min_price: 0`.

### Заказы — `/api/v1/orders`

| Метод | Путь | Назначение | Статус |
|-------|------|------------|--------|
| POST | `""` | Оформить заказ (идемпотентно по `Idempotency-Key`) | 201 |
| POST | `/{order_id}/cancel` | Отменить заказ | 200 (`CANCELLED` / `CANCEL_PENDING`) |

Checkout берёт позиции из корзины покупателя. В теле указываются `address_id` и `payment_method_id` из ресурсов покупателя, а также необязательные `comment` и `items_snapshot`. Адрес и способ оплаты можно создать и получить через `/api/v1/buyers/me/addresses` и `/api/v1/buyers/me/payment-methods`. Заказ сохраняет цены и снимки выбранных реквизитов. Оплата моделируется статусом `PAID`.

При расхождении снимка возвращается `422` с `CartValidationResponse`. Недостаток остатков или конфликт `Idempotency-Key` даёт `409`, недоступность B2B — `503`. Повтор владельца с тем же телом возвращает сохранённый заказ.
Опциональное тело отмены содержит `reason` длиной до 500 символов. Отмена разрешена в `CREATED`, `PAID`, `ASSEMBLING` и `DELIVERING`. При успехе заказ получает `CANCELLED`. При сбое снятия резерва заказ остаётся в `CANCEL_PENDING`, а фоновый обработчик повторяет операцию с увеличивающимся интервалом. Оба ответа 200 содержат объект адреса. Чужой или отсутствующий заказ даёт 404, запрещённый статус — 409 с `current_status`.

### Модерация — `/api/v1`

| Метод | Путь | Auth | Назначение |
|-------|------|------|------------|
| POST | `/events/moderation` | `X-Service-Key` (`mod_to_b2b_key`) | Приём события модерации (канон, `status` + `hard_block`) |
| POST | `/moderation/events` | `X-Service-Key` (`mod_to_b2b_key`) | Приём события по OpenAPI → 204, ошибки входных данных → 400 |
| POST | `/queue/claim` | JWT модератора | Взять тикет в работу |
| POST | `/tickets/{ticket_id}/approve` | JWT модератора | Одобрить тикет (MOD-3) |
| POST | `/tickets/{ticket_id}/block` | JWT модератора | Блокировка тикета по причинам из справочника (MOD-4/MOD-5) |
| POST | `/b2b/events` | `X-Service-Key` (`b2b_to_mod_key`) | События B2B → Moderation по OpenAPI |
| POST | `/events/product` | `X-Service-Key` (`b2b_to_mod_key`) | События B2B → Moderation по каноничному маршруту |

Опубликованный маршрут `/moderation/events` требует для блокировки ID причины из справочника, а для каждого замечания — строковый комментарий. После `HARD_BLOCKED` штатные решения сохраняют статус и замечания. При применении блокировки B2B отправляет `PRODUCT_BLOCKED` в `POST /api/v1/b2b/events` сервиса B2C через outbox.

Одобрение тикета принимает необязательное поле `comment` и возвращает `TicketResponse` со статусом `APPROVED`. Товар получает `MODERATED` после доставки события в `POST /api/v1/moderation/events` B2B. Правка продавца во время проверки делает прежнюю версию недоступной для одобрения, а событие `PRODUCT_EDITED` возвращает тикет в очередь.
Блокировка тикета принимает `blocking_reason_ids`, необязательные `comment` и `field_reports` с полями `field_path`, `message` и `severity`. Ответ содержит `TicketResponse`. При наличии жёсткой причины она становится основной в сообщении B2B. Все выбранные причины и замечания сохраняются в тикете. Статус товара меняется после доставки `BLOCKED` в `POST /api/v1/moderation/events`.

**Порядок предусловий decline:** 404 (нет карточки) → 409 (`HARD_BLOCKED`) → 409 (не `IN_REVIEW`) → 403 (чужой модератор) → 400 (причина не найдена).
**Эффект:** карточка → `HARD_BLOCKED`/`BLOCKED`; событие `BLOCKED` (`hard_block`, `blocking_reason`, `field_reports`) в outbox→B2B; `Product.status` → `HARD_BLOCKED`/`BLOCKED`.

**`POST /events/product`:** `EDITED` на `HARD_BLOCKED` → игнор (200); `DELETED` удаляет карточку (даже `HARD_BLOCKED`); `CREATED` создаёт `PENDING` (дубль → 400). **Ошибки:** 400 (невалидное/дубль), 401.

## Схема БД

Таблицы (миграции 001–009):

- **sellers** — `id (PK)`, `email`, `created_at`
- **categories** — `id (PK)`, `name`, `parent_id (FK)`, `is_active`, `level`, `path`, `created_at`
- **products** — `id (PK)`, `seller_id (FK)`, `category_id (FK)`, `title`, `slug`, `description`, `status`, `deleted`, `blocking_reason_id`, `moderator_comment`, `created_at`, `updated_at`
- **product_images** — `id (PK)`, `product_id (FK)`, `url`, `ordering`
- **product_characteristics** — `id (PK)`, `product_id (FK)`, `name`, `value`
- **skus** — `id (PK)`, `product_id (FK)`, `name`, `price`, `cost_price`, `discount`, `image`, `active_quantity`, `reserved_quantity`, `created_at`, `updated_at`
- **sku_characteristics** — `id (PK)`, `sku_id (FK)`, `name`, `value`
- **reserve_operations** — операции резерва/унрезерва (аудит склада)
- **processed_events** — обработанные события (идемпотентность приёма модерации)
- **product_moderation** — карточка модерации (`status`, `moderator_id`, `date_moderation`, `moderator_comment`, `blocking_reason_id`, `field_reports`)
- **product_blocking_reasons** — справочник причин (`code`, `title`, `hard_block`); сид в 009: 3 hard (`COUNTERFEIT`, `FORBIDDEN_GOODS`, `COPYRIGHT`) + soft
- **cart_items** — позиции корзины
- **orders** / **order_items** — заказы (`status`, `buyer_id`, суммы, позиции)
- **outbox_events** — `id (PK)`, `event_type`, `aggregate_id`, `payload (JSONB)`, `service_key`, `target_url`, `created_at`, `processed_at`, `retry_count`

### Статусы (enums)

- **ProductStatus:** `CREATED`, `ON_MODERATION`, `MODERATED`, `BLOCKED`, `HARD_BLOCKED`
- **OrderStatus:** `CREATED`, `PAID`, `ASSEMBLING`, `DELIVERING`, `DELIVERED`, `CANCELLED`, `CANCEL_PENDING`
- **ModerationStatus:** `PENDING`, `IN_REVIEW`, `MODERATED`, `BLOCKED`, `HARD_BLOCKED`

## Переменные окружения

| Переменная | По умолчанию | Описание |
|------------|--------------|----------|
| `DATABASE_URL` | `postgresql+asyncpg://postgres:postgres@localhost:5432/neomarket` | Async-строка подключения к PostgreSQL |
| `JWT_SECRET` | `dev-secret-change-in-production` | Секрет подписи JWT |
| `JWT_ALGORITHM` | `HS256` | Алгоритм JWT |
| `JWT_EXPIRES_MINUTES` | `30` | Время жизни токена |
| `APP_HOST` | `0.0.0.0` | Хост сервера |
| `APP_PORT` | `8000` | Порт сервера |
| `DEBUG` | `false` | Режим отладки (SQL echo) |
| `MODERATION_SERVICE_URL` | `http://moderation:8000` | URL сервиса Moderation |
| `B2B_TO_MOD_KEY` | `dev-b2b-to-mod-key` | Service-key B2B→Moderation |
| `MOD_TO_B2B_KEY` | `dev-mod-to-b2b-key` | Service-key Moderation→B2B |
| `B2B_SERVICE_URL` | `http://b2b:8000` | URL сервиса B2B (для доставки событий Moderation) |
| `B2C_SERVICE_URL` | `http://b2c:8000` | URL сервиса B2C |
| `B2C_TO_B2B_KEY` | Значение `B2B_TO_B2C_KEY` | Входящий ключ запросов B2C |
| `B2B_TO_B2C_KEY` | `dev-b2b-to-b2c-key` | Service-key B2B→B2C |
| `CATALOG_B2B_UNAVAILABLE` | `false` | Имитация недоступности B2B для каталога (тесты/ops) |
| `B2B_UNAVAILABLE` | `false` | Имитация недоступности B2B для checkout (тесты/ops) |

## Архитектурные решения (ADR)

### Хранение характеристик
Отдельная таблица `product_characteristics` (нормализация 3NF): простая фильтрация через `JOIN` + `WHERE name = ... AND value = ...`, эффективные стандартные индексы по `(product_id, name)`. Альтернативы (JSONB, EAV) отвергнуты — сложнее запросы/сопровождение.

### Два режима доступа к `GET /products/{id}`
Один обработчик выбирает режим доступа по `X-Service-Key` или JWT. Для межсервисного чтения используется отдельная модель карточки. Общие поля SKU строятся из одной модели, а себестоимость и резерв добавляются при формировании ответа продавцу.

### Outbox-паттерн для событий
События в Moderation/B2C публикуются через таблицу `outbox_events` с `idempotency_key`, что гарантирует доставку и защиту от дублей при ретраях.

### Терминальная блокировка `HARD_BLOCKED`
Терминальный enum-статус + проверки на всех мутирующих endpoint'ах (PATCH/DELETE товара, POST SKU → 403) как единый источник правды. Moderation ставит `HARD_BLOCKED` только из `IN_REVIEW`, игнорирует `EDITED`, удаляет по `DELETED`. Снятие — только суперадмин через Django Admin (вне скоупа MVP). Альтернативы (флаг `is_terminal`, отдельная таблица-архив) отвергнуты — риск рассинхронизации и сложность аудита.

## Definition of Done (DoD)

### B2B-1: Создание товара — `test_products.py`
- [x] Создание в статусе `CREATED`, необязательные `images` и `slug` по OpenAPI, проверка категории
- [x] `seller_id` только из JWT `sub` (защита от IDOR)

### B2B-2: Создание SKU — `test_skus.py`
- [x] `first_sku_transitions_product_to_on_moderation`, `first_sku_emits_created_event_to_moderation`, `second_sku_no_state_change`, `second_sku_transitions_moderated_product_to_on_moderation_and_emits_edited`, `add_sku_to_hard_blocked_returns_403`, `create_sku_accepts_minimal_request`
- [x] Товар без SKU не уходит на модерацию (ответственность B2B-2)

### B2B-5: Просмотр карточки товара — `test_products.py`
- [x] `get_moderated`, `get_blocked`, `get_others`, `get_nonexistent`
- [x] Чужой товар → 404 (не 403)
- [x] `cost_price`/`reserved_quantity` только в seller-режиме

### B2C-3: Карточка товара для B2C — `test_product_card.py`
- [x] Публичный доступ, обязательные поля товара и SKU, видимость остатков, 404 и отсутствие закрытых полей

### Каталог — `test_catalog.py`
- [x] Публичный доступ, фильтры, сортировки, пагинация, фасеты и ответы 400/404/502

### Корзина — `test_cart.py`
- [x] Чтение, изменение по SKU, валидация, проверка остатков, вход и явное слияние

### Резерв склада — `test_inventory.py`
- [x] reserve/unreserve, атомарность смешанного запроса, конкурентные повторы, ключи и доставка событий

### Заказы — `test_orders.py`, `test_order_cancel.py`
- [x] 10 тестов оформления: создание, идемпотентность, 400/409/422/503
- [x] Отмена и повторное снятие резерва, конкурентные запросы, адрес, 404 и 409

### Модерация: приём событий — `test_moderation.py`
- [x] `POST /events/moderation` и `/moderation/events`, идемпотентность, терминальность, проверка решения и доставка в B2C

### Модерация: одобрение (MOD-3) — `test_moderation_approve.py`
- [x] Назначение из очереди, одобрение, HTTP-доставка в B2B, видимость в каталоге и защита от одобрения устаревшей версии

### Модерация: жёсткая блокировка (MOD-5) — `test_moderation_hard_block.py`
- [x] `hard_block_transitions_to_terminal_and_emits_event`
- [x] `hard_block_event_carries_hard_block_true`
- [x] `any_modify_on_hard_blocked_returns_403` (PATCH/DELETE товара + POST SKU)
- [x] `edited_event_on_hard_blocked_is_ignored`
- [x] `deleted_event_removes_hard_blocked`
- [x] soft-block → `BLOCKED`; повторный decline → 409; чужой модератор → 403; неизвестная причина → 400

### Общее
- [x] `pytest` — 95 тестов проходят
- [x] Приложение стартует в `docker-compose up`; create product/sku → 201
- [x] `ruff` по изменённым файлам — только принятый базовый уровень (B008/TRY003)
