# NeoMarket

## Где искать требования

- В корне лежат референсные OpenAPI по схеме `[service].yaml` (`b2b.yaml`, `b2c.yaml`, `moderation.yaml`) и каноничные сценарии `*-flows.md`. Начинай с операции и связанных схем OpenAPI, затем сверяй бизнес-сценарий по соответствующему flow.
- Эти файлы исключены из Git. Если их нет в рабочем дереве, для B2B используй [neomarket-protocols](https://github.com/URFU2026-NeoMarket/neomarket-protocols/blob/main/b2b/openapi.yaml) и [neomarket-canon](https://github.com/URFU2026-NeoMarket/neomarket-canon/blob/main/flows/b2b-flows.md#create-product). Фиксируй расхождения между OpenAPI, flow, README и тестами. Для US-B2B-01 решение по расхождению приведено ниже.

## Структура и проверки

- Один FastAPI-процесс (`src.main:app`) обслуживает маршруты товаров, SKU, склада, каталога, корзины, заказов и модерации. HTTP-обработчики лежат в `src/routes/`, схемы Pydantic v2 — в `src/schemas/`, бизнес-логика — в `src/services/`, модели SQLAlchemy 2 — в `src/models/`.
- Аутентификация по JWT и смежные зависимости находятся в `src/auth/dependencies.py`. За формат HTTP-ошибок и преобразование ошибок валидации отвечает `src/main.py`.
- Локальный запуск с PostgreSQL описан в `README.md`. Миграции Alembic находятся в `migrations/versions/`. Используй Python 3.11+.
- API-тесты в `tests/` используют HTTPX с ASGITransport и SQLite в памяти. Переиспользуй фикстуры из `tests/conftest.py`. При настройке окружения для тестов установи `aiosqlite` дополнительно к `requirements.txt`.
- Для создания товара запускай `python -m pytest tests/test_products.py tests/test_validation.py -q`, для полной проверки — `python -m pytest -q`. Проверка линтером — `ruff check src tests`. Если используется локальное окружение `.venv`, запускай команды из него. Если окружение задаёт `DEBUG=release`, запусти pytest с `DEBUG=false`.

## Текущая правка US-B2B-01

- `POST /api/v1/products` проходит через `src/schemas/product.py` → `src/routes/products.py` → `src/services/product_service.py`. Сверяй `components.schemas.ProductCreate` в `b2b.yaml` и раздел `create-product` в `b2b-flows.md`.
- По итогам ревью для тела запроса действует OpenAPI. Обязательны `title`, `description` и `category_id`. Запрос без `images`, с `images: []` и с переданным `slug` должен возвращать 201. `slug` допускает строку и `null`. Проверяй переданный строковый `slug` и в сохранённой карточке. Требование минимум одного изображения в flow отражает прежнее ожидание. Все три случая из ревью покрывает `test_create_product_accepts_optional_images_and_slug`.
- Сохрани подтверждённое поведение. `seller_id` берётся только из `sub` проверенного JWT. Товар создаётся в `CREATED` с `skus: []` и без отправки на модерацию. Переход при первом SKU относится к US-B2B-02. Отсутствующий `category_id`, невалидный UUID и UUID несуществующей категории дают 400 с описанием причины. При ошибке категории карточка не сохраняется.
- Для пересдачи приложи результаты GitHub Actions или лог pytest в описание PR, если CI отсутствует. В описании PR по исходному заданию нужен ADR на 3–5 предложений. Сравни JSON-поле, отдельную таблицу и EAV по сложности фильтрации и добавлению характеристик. Текущая реализация хранит характеристики в `product_characteristics`.
