# Полная карта проекта — AImanager (WB Review AI)

> Снято 2026-11-22 на commit `ebfe6ab` (126 тестов зелёные). База для всех правок.
> Цель кампании — `docs/GOAL.md` · визуальная карта — `docs/architecture-map.html` · проблемы — `docs/AUDIT-2026-11.md` · продуктовый смысл — `docs/STRATEGY.md`.
> Известные разрывы помечены кодами P0-x / P1-x / P2-x из аудита.

---

## 0. Quick reference

| Аспект | Значение |
|---|---|
| Версия | `0.1.0` (`src/wb_web/__init__.py:3`) |
| Вход | FastAPI `create_app` (`main.py:29`), 54 HTTP-роута + `/static` |
| Процессы | `app` (web+API), `worker` (generation/publish), `db`, `caddy` |
| Данные | PostgreSQL, 9 таблиц, 9 линейных Alembic-миграций |
| Внешние системы | WB API, Ozon Seller API, LLM (managed/BYOK), SMTP, Sentry, GitHub Actions |
| Точки отказа | P0-1 (вход), P0-2 (воркер не публикует), P0-3 (сайт врёт), P0-4 (нет денег) |
| Тесты | 21 файл, 126 тестов; нет тестов publish-контура воркера и реальных миграций |

---

## 1. Инвентарь модулей — `src/wb_web/`

| Модуль | Ответственность | Ключевые файлы / символы |
|---|---|---|
| `core/` | Сквозная инфраструктура: настройки, подписанные cookie, Fernet/хэш секретов, JSON-логи, SMTP/console mailer, event spine | `config.py:10` `Settings` (env/.env, `lru_cache:45`); `session.py:16-58` `sign_session`/`verify_session`, cookie `aim_session`, TTL 14 дн; `security.py:19-54` `SecretEncryptor`, `hash_token`, `mask_secret`; `logging.py:40-65` `JsonFormatter` (allow-list + редакция); `mailer.py:22-69` `send_magic_link`; `events.py:15-33` `track()` (глотает ошибки БД) |
| `db/` | Async SQLAlchemy engine/session + 9 ORM-таблиц | `base.py:15-31` `get_engine` (lazy, `pool_pre_ping`), `get_sessionmaker`, `get_session`; `models.py` — см. §3 |
| `auth/` | Magic-link, бутстреп юзера, сессионные зависимости, tenant-скоупинг | `service.py:28` `ensure_user`, `:61` `login_direct` (**P0-1**), `:69` `request_magic_link`, `:106` `verify_magic_link`; `deps.py:22-56` `get_current_user`/`CurrentUser`, `get_current_shop`/`CurrentShop` (404 на чужой магазин); `routes.py:22` router `/auth` |
| `billing/` | Машина состояний доступа, каталог тарифов, ручная активация, абстракция оплаты | `access.py:52` `compute_access`, `:92` `resolve_access`, `:106` `require_active_access`/`ActiveAccess`, `GRACE_DAYS=7 (:26)`; `plans.py:11-47` `PLANS`, `normalize_plan`; `activate.py:24` `activate_subscription`; `provider.py:29` `ManualProvider`, `:52` `get_provider` (только `manual` — **P0-4**) |
| `shops/` | Tenant-scoped CRUD магазинов, WB/Ozon-креды, BYOK AI-конфиг | `routes.py:26` router `/shops`; `:38` `_public` (маски); `:63` create, `:107` list, `:125` verify, `:144` sync, `:160` get, `:219` get AI, `:224` PATCH AI; `:165-177` `AIConfigBody` (SSRF — **P1-1**) |
| `queue/` | Атомарный claim/lease + идемпотентная публикация | `claim.py:13` `CLAIMABLE_STATES=("approved",)` (**P0-2**), `:16` `claim_next_task` (`FOR UPDATE SKIP LOCKED`); `publish.py:52` `publication_marker_for`, `:71` `publish_review` (marker до POST, remote-recheck, без blind retry) |
| `reviews/` | JSON API workflow отзывов | `routes.py:23` router `/shops/{id}/reviews`; `:56` list, `:72` generate, `:99` approve, `:112` skip (**P2-2**, нет гейта), `:122` publish |
| `wb/` | Клиент WB API, DTO/ошибки, sync, адаптер публикации | `client.py:45-47` base URLs, `:52` `RetryPolicy`, `:67` `WildberriesClient` (`validate_token:123`, `iter_feedbacks:192`, `answer_feedback:258`, `_request:343`); `sync.py:31` `build_client_for_shop`, `:51` verify, `:69` sync; `adapter.py:44` `WBReviewsAdapter` |
| `ozon/` | Клиент Ozon Seller API, sync, адаптер | `client.py:12` `API_BASE`, `:81` `OzonClient` (`from_shop:103`, `iter_new_reviews:176`, `has_own_comment:193`, `create_comment:197`); `sync.py:22` verify, `:39` sync; `adapter.py:12` `OzonReviewsAdapter` |
| `ai/` | BYOK + managed генерация, провайдеры, quality gate, промпт | `generate.py:47` `build_provider_for_shop`, `:129` `generate_for_review`, `:75` `_generated_today`; `engine.py:116` `validate_generated_text`, `:155` `AIEngine.generate`; `managed.py:16` `ManagedProvider`, `:41` `build_managed_provider`; `providers.py:68/128/184` OpenAI / OpenAI-compatible / Ollama; `prompt.py:42` `build_instructions`, `:89` `build_input` |
| `niches/` | 7 YAML «паков общения» + загрузчик | `loader.py:18` `NichePack`, `:45` `load_pack`, `:84` `get_packs_for_shop`, `:93` `needs_manual_review`; паки: `base`, `clothing`, `cosmetics`, `electronics`, `grocery`, `home`, `kids` (все v1) |
| `admin/` | Авторизация админки (env-роли + TOTP), аудит, JSON API | `deps.py:23-37` `owner_emails`/`role_for_email`, `:40` `get_or_create_admin_user`, `:60` `admin_2fa_cookie_valid`, `:68` `require_owner`; `totp.py:12-36`; `audit.py:20` `sanitize`, `:33` `record_admin_action`; `routes.py:18` router `/admin` |
| `web/` | Серверный Jinja PRG-фронтенд (без JS-фреймворка), 30 роутов | `routes.py:54` router + `Jinja2Templates`; `_ctx:104`, `_require_access:119`, `_admin_guard:150`, `_owned_shop:353`, `_owned_review:504` |
| `worker.py` | Фон generation/publish (`python -m wb_web.worker`) | `:25` `publish_sweep`, `:42` `process_generation_queue`, `:79` `run_once`, `:85` `main_loop` (**P0-2**: `run_once(None)`) |
| `main.py` | Фабрика приложения, роуты, middleware, health | `:29` `create_app`, `:32-35` Sentry, `:38-43` routers/static, `:49` request-id, `:69` `/healthz`, `:73` `/readyz` |
| `stats.py` | Read-only аналитика | `:14` `_count_events`, `:23` `client_stats`, `:43` `admin_sales` (MRR из `PRICE_*`, по умолчанию 0 — **P0-4**) |
| `templates/` (11) + `static/style.css` | Jinja-страницы | `base`, `login`, `dashboard`, `shops`, `shop_ai`, `reviews`, `stats`, `billing`, `admin`, `admin_setup`, `admin_2fa` |

---

## 2. HTTP-поверхность (54 роута)

Гейты: **P** = публичный; **S** = подписанная cookie `aim_session`; **A** = `ActiveAccess` (402 при блокировке); **ADM** = админ (email из `OWNER_EMAILS` + TOTP + purpose-cookie); **OWNER** = ADM + `role=="owner"`. Все мутации в `web/` повторно проверяют доступ на сервере (`web/routes.py:3-5`). Чтение по дизайну не гейтится подпиской (`billing/access.py:9-10`).

### Ядро (`main.py`)
| Метод | Путь | Назначение | Гейт |
|---|---|---|---|
| GET | `/healthz` | liveness, версия | P |
| GET | `/readyz` | `SELECT 1`, 503 при отказе БД | P |
| mount | `/static` | CSS | P |

### Auth (`auth/routes.py`, `/auth`)
| Метод | Путь | Назначение | Гейт |
|---|---|---|---|
| POST | `/auth/request` | выдать magic-link (anti-enumeration, `dev_token` не в проде) | P |
| POST | `/auth/verify` | принять токен, поставить cookie | P |
| POST | `/auth/logout` | удалить cookie | P/S |
| GET | `/auth/link` | клик из письма, consumes token → `/app` | P |
| GET | `/auth/me` | identity + access + subscription | S |

### Shops JSON (`shops/routes.py`, `/shops`)
| Метод | Путь | Назначение | Гейт |
|---|---|---|---|
| POST | `/shops` | создать магазин (WB-токен или Ozon-креды, Fernet) | S+A (:64) |
| GET | `/shops` | список своих | S |
| POST | `/shops/{id}/verify` | ping маркетплейса → seller name | S+A (:126) |
| POST | `/shops/{id}/sync` | забрать неотвеченные отзывы → upsert | S+A (:145) |
| GET | `/shops/{id}` | один магазин (секреты замаскированы) | S |
| GET | `/shops/{id}/ai` | AI-конфиг (ключ замаскирован) | S |
| PATCH | `/shops/{id}/ai` | обновить AI-конфиг, включая `provider/base_url/api_key` — **P1-1** | S+A (:226) |

### Reviews JSON (`reviews/routes.py`, `/shops/{id}/reviews`)
| Метод | Путь | Назначение | Гейт |
|---|---|---|---|
| GET | `.../reviews` | список с `state/limit/offset` | S |
| POST | `.../{rid}/generate` | LLM-генерация, 429 на дневном лимите | S+A (:77) |
| POST | `.../{rid}/approve` | `generated → approved` | S+A (:100) |
| POST | `.../{rid}/skip` | → `skipped`, **P2-2: без гейта** | S |
| POST | `.../{rid}/publish` | адаптер по `shop.marketplace`, требует `approved` | S+A (:123) |

### Admin JSON (`admin/routes.py`, `/admin`)
`GET /admin/summary`, `GET /admin/users` (чтение); `POST /admin/users/{id}/activate`, `POST /admin/shops/{id}/kill-switch`, `POST /admin/users/{id}/active` (мутации). Все `require_owner` (`admin/deps.py:68-78`).

### Web / HTMX (`web/routes.py`, без префикса)
| Метод | Путь | Назначение | Гейт |
|---|---|---|---|
| GET | `/` | redirect `/app` или `/login` | P |
| GET/POST | `/login` | страница / сабмит (direct-login `:209-214` — **P0-1**) | P |
| GET | `/app` | дашборд-счётчики | S |
| GET/POST | `/app/shops` | список / создать магазин | S / S+A |
| POST | `/app/shops/{id}/verify`, `/sync` | операции маркетплейса | S+A |
| GET/POST | `/app/shops/{id}/ai` | настройки ИИ (клиент не меняет provider/model/key) | S / S+A |
| GET | `/app/reviews` | список отзывов с фильтрами | S |
| POST | `/app/shops/{id}/reviews/{rid}/{generate,edit,approve,skip,publish}` | workflow | S+A, кроме `skip` (**P2-2**) |
| GET | `/app/stats`, `/app/billing` | аналитика / тарифы | S |
| POST | `/app/billing/request` | лог заявки, flash | S |
| GET/POST | `/app/admin/setup` | TOTP enrollment + QR | S (роль по email) |
| GET/POST | `/app/admin/2fa` | TOTP challenge | S + роль |
| GET | `/app/admin` | консоль (users, sales, LLM providers, audit) | ADM (:720-729) |
| POST | `/app/admin/llm/{add,toggle,delete,edit}` | managed LLM CRUD | OWNER (:806,835,855,884) |
| POST | `/app/admin/users/{id}/activate`, `/toggle` | подписка/юзер | OWNER (:919,943) |

---

## 3. Модель данных и миграции

### Таблицы (`db/models.py`)
| Таблица | Ключевое |
|---|---|
| `users` (:36) | `email` unique+index, `is_active`, `trial_ends_at`, `created_at`; каскад `shops` (:45), одна `subscription` (:46) |
| `magic_link_tokens` (:49) | FK→users CASCADE+index, `token_hash` unique, `expires_at`, `consumed_at` |
| `shops` (:60) | FK `owner_id` CASCADE+index; `wb_token_encrypted` (Fernet), `wb_seller_name`, `niche_ids` JSON, `mode` (manual/semi/auto), `is_active`, `automation_paused` (kill-switch), `wb_sandbox`, `marketplace` (wb/ozon), `ozon_client_id`, `ozon_api_key_encrypted`, 12 полей `ai_*` (:79-90); каскад `reviews` |
| `subscriptions` (:97) | FK `user_id` unique; `plan` (trial/starter/pro/business), `status` (active/grace/read_only/cancelled), `provider`, `external_id`, `current_period_end` |
| `reviews` (:114) | unique `(shop_id, wb_review_id)` (:116); `state` index; `claimed_at`/`claim_expires_at`/`claim_token` (:123-125); `publication_marker` (:127); текст/рейтинг/товар/`review_meta` JSON; usage `ai_model`, `ai_tokens_total`, `generated_at`, `published_at`, `error` |
| `admin_audit_log` (:145) | `actor_admin_id` (int, **фактически `User.id` — P2-4**), `action`, `target`, `detail` JSON, `ip`, индексы |
| `product_events` (:158) | append-only `event`, `user_id`, `shop_id`, `event_meta` JSON, `created_at` — всё проиндексировано |
| `admin_users` (:171) | `email` unique, `role` (owner/support), `totp_secret_encrypted`, `totp_enabled` |
| `llm_providers` (:184) | `label`, `base_url`, `api_key_encrypted`, `models` JSON (порядок fallback), `priority`, `enabled` |

### Alembic (9 миграций, линейная цепочка)
| Revision / файл | Изменение |
|---|---|
| `0cf9cb6be4d9` `...0217_init...` | users, magic_link_tokens, shops, subscriptions, reviews + базовые индексы/FK (:22-92) |
| `7ec07b2148a1` `...0250_add_admin_audit_log` | admin_audit_log + 2 индекса |
| `09a2ce03138a` `...0252_claim_lease_publication_marker` | 4 колонки lease/marker в reviews |
| `8d16d9e361a3` `...0259_shops_wb_sandbox` | `shops.wb_sandbox` NOT NULL без default |
| `9c38d11992c7` `...0307_byok_ai_config` | 3 usage-колонки review + 12 `ai_*` магазина (NOT NULL без default) |
| `869dd6676b6a` `...0331_product_events` | product_events + 4 индекса |
| `074d1ad0cb20` `...0338_admin_users_totp` | admin_users + unique email |
| `5fdc27d91050` `...0405_marketplace_ozon` | `marketplace`, `ozon_client_id`, `ozon_api_key_encrypted` (NOT NULL без default) |
| `c1a2b3d4e5f6` `20261122_0400_llm_providers_managed` | creates `llm_providers`; `UPDATE shops SET ai_provider='managed'` (:32); downgrade хардкодит `openai`/`''` (:36). Head. |

`env.py:21` URL из настроек; async engine `:43-47`. `alembic.ini:6` — timestamped шаблон файлов.

**Расхождения модель/миграции и известные проблемы:**
- Pivot-разрыв: миграция `c1a2b3d4e5f6:32` переводит все магазины на `managed`, но `AIConfigBody.provider` Literal (`shops/routes.py:166`) исключает `managed`, а `build_provider_for_shop` его отвергает (`ai/generate.py:70-72`); только `generate_for_review` ветвится на `build_managed_provider` (`ai/generate.py:147-148`) — **P2-7**.
- Несколько NOT NULL-колонок добавлены без `server_default`/бэкфилла — `alembic upgrade head` падает на непустой БД; это жёсткая зависимость старта (`docker-compose.prod.yml:36`) — **P1-6**.
- Нет FK `admin_audit_log.actor_admin_id → admin_users`; пишется `User.id` — **P2-4**.
- `reviews.product_category` есть в модели и init-миграции, но не заполняется ни одним sync-путем. `publishing` — живое состояние в коде, но отсутствует в docstring модели (`db/models.py:4`).

---

## 4. Фоны и потоки

**Состояния и переходы** (`db/models.py:4`: `new → queued → generated → approved → published` или `skipped/failed`; код добавляет `publishing`):

| Переход | Где |
|---|---|
| `new` при fetch | `wb/sync.py:104`, `ozon/sync.py:82` |
| `new → generated` | `ai/generate.py:165` (также ручной edit `web/routes.py:553-555`) |
| `generated → approved` | `reviews/routes.py:106`, `web/routes.py:568` |
| `approved → publishing` + marker **до** POST | `queue/publish.py:99-106` |
| `publishing → published` | `queue/publish.py:119`; remote-recheck `:83-90` |
| `→ failed` | `queue/publish.py:96` (safety), `:116` (4xx клиента) |
| `publishing` остаётся при transient | `queue/publish.py:111-114` (`ambiguous`) |
| `→ skipped` | `reviews/routes.py:117`, `web/routes.py:580` |
| lease записан (state не меняется) | `queue/claim.py:37-58` |

**Sync**: `sync_shop_reviews` (`wb/sync.py:69`) страницами `iter_feedbacks(is_answered=False)`, идемпотентный upsert по `wb_review_id` (:85-108), не трогает workflow-state (:95), эмитит `sync.completed` (:110). Ozon-аналог `ozon/sync.py:39` через `iter_new_reviews`, meta `marketplace: ozon` (:67).

**Generation**: `process_generation_queue(max_items=3)` (`worker.py:42`) выбирает `state='new'` + активные, не-paused, `semi|auto` магазины (:48-61), зовёт `generate_for_review` (:65), сохраняет батч при исключении (:71). `generate_for_review` проверяет `ai_daily_limit` (`ai/generate.py:137-142`), строит контекст (:101), выбирает BYOK vs managed (:146-150), quality gate (`ai/engine.py:159-214`), пишет и эмитит `review.generated` (:160-174).

**Worker loop**: `main_loop` (:85) → `run_once(None)` (:79-82) → generation → `publish_sweep` (:25-39) → `claim_next_task(lease=120)` → `publish_review(session, review, wb)`.

**Известные разрывы (P0-2):**
- Воркер никогда не публикует: `run_once(None)` захардкожен (`worker.py:89`); при `wb is None` `publish_sweep` возвращает `"claimed_no_client"` (:31-33). Никто не строит WB/Ozon-адаптер для воркера; claim'нутые строки висят 120 с и бросаются.
- `publishing` не reclaim'ится: `CLAIMABLE_STATES=("approved",)` (`queue/claim.py:13`, SQL :35-49), оба эндпоинта требуют `approved` (`reviews/routes.py:125`, `web/routes.py:593`) — неоднозначный timeout навсегда заклинивает отзыв. `tests/test_queue.py:161-186` проверяет реконсиляцию прямым вызовом `publish_review` — путь, которого нет в приложении.
- Связанное: воркер обходит биллинг-гейт (`worker.py:48-65`, **P1-5**) и не проверяет `is_active`/`automation_paused` в `publish_sweep` (**P2-9**).

**События** (`core/events.py:15-33`): `user.signup` (`auth/service.py:50`), `user.login` (:65,131), `shop.create` (`web/routes.py:349`), `sync.completed` (оба sync), `review.generated` (`ai/generate.py:168`), `review.approved`/`skipped`/`published` (только web: :570,582,600), `subscription.activated` (`billing/activate.py:72`). JSON approve/publish события не эмитируют.

---

## 5. Внешние границы

| Граница | Конфиг | Подключение |
|---|---|---|
| WB API | Без env-ключей; токен на магазин (`wb_token_encrypted`), флаг `wb_sandbox` | `common-api.wildberries.kg`, `feedbacks-api[.sandbox].wildberries.kg` (`wb/client.py:45-47`); сырой `Authorization` (:365); retry `:52-64`; error→queue `wb/adapter.py:28-41` |
| Ozon API | На магазин: `ozon_client_id` + Fernet `ozon_api_key_encrypted` | `api-seller.ozon.ru` (`ozon/client.py:12`), headers `Client-Id`/`Api-Key` (:121); комментарий не ретраится (:201) |
| LLM BYOK | На магазин: `ai_provider/base_url/model/api_key_encrypted` | `ai/generate.py:47-72`; OpenAI Responses `providers.py:98`, chat-completions :160, Ollama `/api/chat` :208 |
| LLM managed | Таблица `llm_providers` (без env); настраивается в `/app/admin/llm/*` | `ai/managed.py:41-63` грузит enabled по `priority`; fallback только на `AIProviderError` (:36-38 — **P1-4**) |
| SMTP | `MAIL_FROM`, `SMTP_HOST/PORT/USER/PASSWORD/STARTTLS` (`config.py:37-42`) | `core/mailer.py:42-64`; console-бэкенд логирует body preview (:47-51 — **P1-2**) |
| Sentry | `SENTRY_DSN` (`config.py:25`) | `main.py:32-35`, `traces_sample_rate=0.0` (**P2-8**) |
| Caddy | Нет (Caddyfile монтируется read-only) | `docker-compose.prod.yml:51-63`, авто-TLS `Caddyfile:5-7` |
| Postgres | `DATABASE_URL` (`config.py:15`), `POSTGRES_PASSWORD` compose | `db/base.py:18`; `postgresql+asyncpg` |
| Docker | `python:3.12-slim` (`Dockerfile:1`), `postgres:16-alpine`, `caddy:2-alpine` | 4 прод-контейнера: db/app/worker/caddy |
| GitHub Actions | `deploy.yml:36-56`: SSH_HOST/USER/KEY/PORT, FERNET_KEY, SESSION_SECRET, POSTGRES_PASSWORD, OWNER_EMAILS, ADMIN_SUPPORT_EMAILS, SENTRY_DSN, MAIL_FROM, SMTP_*, PRICE_*, DIRECT_LOGIN | `.env` генерится `deploy.yml:74-102`, SSH-деплой :104-143 |

---

## 6. Деплой и конфиг

- **`docker-compose.yml`** (база): `db` + `app`; app на `127.0.0.1:8000` (:31), команда `alembic upgrade head && uvicorn …` (:32-33); без worker/Caddy.
- **`docker-compose.prod.yml`**: `db`, `app` (`expose 8000`, `PUBLIC_BASE_URL`, та же команда миграций), **`worker`** (`python -m wb_web.worker --interval 30`, :38-49), **`caddy`** (80/443, монтирует `./Caddyfile` и `./site`, :51-63). Volumes `pgdata`, `caddy_data`, `caddy_config`.
- **`Caddyfile`**: домен `avto-otvetchik.com` + `www` (:9), `encode zstd gzip`; reverse-proxy для `/app*`, `/auth*`, `/admin*`, `/shops*`, `/reviews*`, `/static*`, `/login*`, `/healthz`, `/readyz` (:13-39); static fallback `/srv/site` + `try_files … /index.html` (:42-46); headers HSTS (31536000), `nosniff`, `X-Frame-Options DENY`, Referrer-Policy (:48-53; нет CSP/preload — **P2-11**).
- **`.env.example`** (20 ключей): `APP_ENV`, `DIRECT_LOGIN`, `POSTGRES_PASSWORD`, `DATABASE_URL`, `FERNET_KEY`, `SESSION_SECRET`, `SENTRY_DSN`, `OWNER_EMAILS`, `ADMIN_SUPPORT_EMAILS`, `PUBLIC_BASE_URL`, `MAIL_FROM`, `SMTP_*` (5), `PRICE_STARTER/PRO/BUSINESS`.
- **`ci.yml`**: push `main` + PR; checkout@v4, setup-python@v5 (3.12), `pip install -e ".[dev]"`, `ruff check src tests`, `pytest -q` (:3-26).
- **`deploy.yml`**: push `main`, теги `v*`, `workflow_dispatch`; `concurrency deploy-vps`; job `test` = CI; job `deploy` строит `.env`, scp на VPS, ставит Docker через `curl … | sh` (:115-119), клонирует репо, `git pull`, `docker compose up -d --build`, опрашивает `/healthz` 30× (:133-142). **P0-1**: `DIRECT_LOGIN` дефолт `'true'` (:56, :98).
- **Версии**: `requires-python >=3.12`; range в `pyproject.toml:13-30`; pinned `requirements.txt` (fastapi==0.163.1, SQLAlchemy==2.1.8, cryptography==45.0.7, uvicorn==0.54.0). Dev: pytest 8.3+, pytest-asyncio 0.24+, ruff 0.8+. Pytest `asyncio_mode=auto`; ruff line-length 100.
- **`scripts/eval_llm.py` + `golden_set.json`**: 20 отзывов, оценка managed OpenAI-compatible endpoint через реальный промпт и quality gate.

---

## 7. Карта тестов (21 файл, 126 тестов)

| Файл | Покрытие |
|---|---|
| `conftest.py` | temp SQLite на сессию, env-секреты, `Base.metadata.create_all` (:9-32) |
| `test_health.py` | `/healthz` |
| `test_observability.py` | JSON-лог allow-list/редакция, audit sanitize, `/readyz`, request-id |
| `test_security.py` / `test_session.py` | Fernet roundtrip/неверный ключ/маска; sign/verify, tamper/expiry |
| `test_auth.py` / `test_mailer.py` | magic-link flow, trial, истёкший токен; console vs SMTP, prod скрывает `dev_token` |
| `test_billing_access.py` | матрица trial/active/grace/cancelled/read-only |
| `test_shops.py` / `test_reviews_api.py` | шифрование/маска, tenant isolation, write-only ключ; полный JSON-цикл, state guards |
| `test_wb_client.py` / `test_wb_sync.py` | raw token, 401/429 retry, реконсиляция, парсинг; upsert/no-resurrect, гейты |
| `test_ozon.py` | list/retry/no-retry-comment, adapter recheck, sync, verify |
| `test_queue.py` | claim winner/lease/expired reclaim, publish success/remote-answered/ambiguous/client-error/safety |
| `test_worker.py` | semi/auto генерация; manual/paused пропускаются — **нет теста publish-пути** |
| `test_ai_engine.py` / `test_ai_generate.py` / `test_managed_llm.py` / `test_niches.py` | quality gate, дневной лимит, managed fallback, паки/промпт/escalation |
| `test_admin.py` / `test_admin2fa.py` / `test_admin_helpers.py` | owner gate, активация+аудит, kill-switch; TOTP setup/JSON 2FA/support read-only |
| `test_web.py` | login/plan/direct-login, редиректы, web-флоу, billing, admin, static CSS |
| `test_analytics.py` | event tracking, client/admin stats, страница stats |

**Без тестов:** publish-контур воркера (P0-2), managed LLM admin CRUD, реальные Postgres/Alembic-миграции (включая seed-БД), адаптеры эквайринга, реальная SMTP-доставка, Caddy/TLS, rate limiting, атрибуция админ-аудита, утечка токена в логи (P1-2), edit-distance/zero-edit метрики, Ozon publish через JSON.

---

## 8. Доки и лендинг

**`docs/`:** `PLAN.md` — исходный 6-фазный roadmap, тарифы 1/3/10 и 300/1500/5000 (:9-13); `FAZA_0_CHECKLIST.md` — владельческие задачи (юри/base/DNS/IP), открытые вопросы (:40-45); `SECURITY.md` — границы доверия, сессии/секреты/публикация; `DEPLOY_VPS.md` — VPS/DNS/SMTP/деплой/бэкапы (:1-209); `STRATEGY.md` — стратегия 2026-11-22, North Star «zero-edit rate», ось биллинга = кабинеты, 90 дней; `AUDIT-2026-11.md` — аудит с P0/P1/P2; `GOAL.md` — цель кампании; `PROJECT-MAP.md` — этот файл; `architecture-map.html` — визуальная карта. `README.md` всё ещё маркетирует BYOK (:3,8,12) — documentation drift.

**`site/`:** `index.html` (hero, 3 шага, ниши, pricing, FAQ, waitlist); `wildberries.html`, `ozon.html` (честность про Ozon API), `pricing.html` (тарифы + «без наценки/свой ключ» — аудит :54), `faq.html` («не читаем отзывы», 1/3/10 — аудит :56,71); `niche/index.html` + 6 нишевых страниц; `blog/` (3 SEO-статьи); `style.css`, `robots.txt`, `sitemap.xml` (17 URL). **P0-3**: BYOK/«без наценки»/«текст никуда не уезжает» противоречат managed-коду; оферты и политики нет.

---

## 9. Как пользоваться картой при починке

| Слой | Что трогаем по карте | Ссылки на аудит |
|---|---|---|
| 1 · Внешка | `site/*.html`, `docs/DEPLOY_VPS.md`, `Caddyfile`, `.github/workflows/deploy.yml`, `.env.example` | P0-3, P0-4, P2-10, P2-11 |
| 2 · Логика | `web/routes.py:209-214`, `auth/*`, `admin/*`, `worker.py`, `queue/publish.py`, `shops/routes.py:165-177`, `core/mailer.py`, `ai/managed.py` | P0-1, P0-2, P1-1…P1-5 |
| 3 · База | `db/models.py`, `alembic/versions/*`, `billing/plans.py`, `core/events.py`, `stats.py` | P0-4, P1-6, P1-7, P2-4 |
| 4 · Архитектура | `ai/`, `core/logging.py`, `main.py`, `db/base.py`, `niches/loader.py`, `wb/sync.py`, `ozon/sync.py` | P1-3, P1-4, P2-5…P2-11 |
