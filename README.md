English · [Русский](README.ru.md)

# 1sell Core

1sell Core is the Python backend for a headless commerce stack. It owns the catalog, prices, inventory, carts, orders and checkout state in PostgreSQL. It provides HTTP APIs for storefronts, seller tools and integrations, and Model Context Protocol (MCP) endpoints for supported buyer and seller workflows.

## The 1sell applications

| Repository | Runs |
| --- | --- |
| [1sell-core](https://github.com/msrv-1sell/1sell-core) | The API, database migrations, background tasks and integration endpoints |
| [1sell-storefront](https://github.com/msrv-1sell/1sell-storefront) | The buyer-facing web application for browsing, account access and checkout |
| [1sell-admin](https://github.com/msrv-1sell/1sell-admin) | The seller dashboard for catalog, order and shop management |

Core can run independently for API development. The storefront and seller dashboard run as separate applications. Their READMEs describe their Node.js requirements and application-specific settings. The web applications own their interface copy and localization. API identifiers stay stable across locales. Catalog content is returned as stored, and some messages, integrations and examples are still Russian-language or market-specific.

## Self-hosted and SaaS modes

The code in this repository is available under the [MIT License](LICENSE). `INTEGRATION_ACCESS_MODE=on-prem` is the default for self-hosted installations and uses your own infrastructure. SaaS order and SKU quotas do not apply in that mode.

`INTEGRATION_ACCESS_MODE=saas` enables store-scoped integration keys and verified storefront hostnames. SaaS onboarding, billing, quotas and operator controls require a configured deployment. Hosted accounts, live provider services and commercial plan eligibility are handled separately by the respective operators.

## Run locally

You need Docker with Compose v2, a shell, `curl`, and free local ports `8000`, `5432` and `6379`. Compose builds the Python 3.11 application and starts PostgreSQL 16 and Redis 7. These commands create a local development stack using the sample configuration. The supplied Compose file publishes all three ports on the host. Run it on a trusted development machine or restrict the bindings before using it on a shared network. See [production and security](#production-and-security) for a deployed instance.

```bash
git clone https://github.com/msrv-1sell/1sell-core.git
cd 1sell-core
cp .env.example .env
docker compose up -d --build app
docker compose exec -T app alembic upgrade head
curl --fail --retry 20 --retry-connrefused --retry-delay 1 http://localhost:8000/readyz
curl --fail http://localhost:8000/healthz
curl --fail 'http://localhost:8000/api/v1/catalog/products?limit=1'
```

`/healthz` checks that the process is responding. `/readyz` checks the database connection. The catalog query returns an empty list on a fresh database. Load the sample catalog into the development database with the seeder.

```bash
docker compose exec -T app python scripts/seed_clothing_store.py
```

Start the Celery worker and scheduler after applying migrations when testing background jobs.

```bash
docker compose up -d --build celery-worker celery-beat
```

Use [`.env.example`](.env.example) to find optional Core settings. Keep your local `.env` out of version control. `docker compose down` stops the stack and keeps its named data volumes.

### Connect the storefront and the seller dashboard

When the web applications run on the same development machine as Core, use the following server settings.

| Application | Setting |
| --- | --- |
| [Storefront](https://github.com/msrv-1sell/1sell-storefront) | `CORE_API_BASE_URL=http://localhost:8000/api/v1` |
| [Seller dashboard](https://github.com/msrv-1sell/1sell-admin) | `CORE_BASE_URL=http://localhost:8000` |

With the Node.js version specified by each application, run `npm ci` and `npm run dev` in each companion checkout. For containers on separate networks, use an address reachable from the web application server. In SaaS, preserve the verified storefront hostname at the ingress and follow each application's instructions for routing requests to Core. An integration key belongs on the server side. A buyer or seller session uses its own credentials.

## API contracts and examples

Use the [OpenAPI document](contracts/http/core.openapi.yaml) and [DTO schemas](contracts/schemas/dto) to build clients. The published [`contracts-v0.1.44` snapshot](https://github.com/msrv-1sell/1sell-core/tree/contracts-v0.1.44) pins both. The [previous `contracts-v0.1.36` snapshot](https://github.com/msrv-1sell/1sell-core/tree/contracts-v0.1.36) remains available for clients pinned to it. Internal operator and seller-dashboard routes can evolve independently of the public contract.

The repository includes sample [product import](docs/examples/products.json) and [order](docs/examples/orders.json) payloads. Validate the OpenAPI file and its references with `python scripts/validate_openapi.py` after installing the requirements, or use the Compose command in [tests and contributions](#tests-and-contributions).

### Seller operations

The seller dashboard uses a Core user session. `/api/v1/seller/shops` lists the shops accessible to that user. The `/access` endpoint under a shop reports the allowed operations. Core checks membership and permissions again at each operation. Staff can manage catalog and order data within their granted scope. Owner-only operations include staff management, export, domain management, integration settings, billing and publishing sale terms. See the [membership and permissions reference in Russian](README.ru.md#членства-продавцов-и-приглашения-plan-saas-031).

### Catalog prices and storefront appearance

Storefront `price_min`, `price_max`, product cards and checkout use the `regular` price. A separate `retail` price facet is available when a shop has imported that price list. A product can match a `retail` range and display a different `regular` price. See [price filters in Russian](README.ru.md#ценовые-фильтры-витрины).

Core versions storefront appearance per shop. A seller can select a supported storefront template, save a draft and explicitly publish it. Public appearance metadata reflects the published version. When a template is withdrawn, the public layout falls back to `standard`. See [the storefront catalog and migration compatibility notes in Russian](README.ru.md#каталог-витрин-и-возврат-core-0141).

See [offline storefront entitlements](docs/offline-storefront-entitlements.md) for the opt-in on-prem installation, seller compatibility fields and isolated example connector.

## Orders, payments and regional adapters

Start or resume payment for a SaaS storefront order with `POST /api/v1/orders/{order_id}/checkout/payment`. Core uses the saved order amount, currency and payment profile. After a provider redirect, read the status with `GET` on the same path. Supported credentials are the buyer's Core session and the `X-Guest-Order-Session` for that guest order. `X-Sale-Terms-Version`, when present on an authorized order read, identifies the version accepted for that order. See [storefront payment details in Russian](README.ru.md#оплата-обычного-заказа-на-витрине-saas).

- The local `dev` payment emulator is for development. YooKassa support in Core targets test accounts. The built-in adapter works without an optional wheel. Supported test paths include payment reconciliation, refunds and receipt-registration status where the adapter reports it.
- CDEK support uses a trusted optional adapter and an approved test profile. Shipping estimates and test dispatch require the appropriate store and product settings. Dispatch and label workflows use adapter version `0.2.0` and the saved order snapshot.
- YooKassa, CDEK and the bundled 1C and marketplace examples are oriented toward the Russian market. Currency handling does not imply support for every country's payment methods, tax rules, receipts, delivery or commercial terms.

See the Russian reference for [test provider configuration](README.ru.md#тестовые-провайдеры-витрины), [seller-managed test profiles](README.ru.md#подключение-тестовых-провайдеров-продавцом), [CDEK dispatch](README.ru.md#тестовые-отправления-сдэк) and [refund receipts](README.ru.md#условные-статусы-erp-и-чек-полного-возврата). Keep provider credentials on the server, and use test profiles in a disposable shop when developing integrations.

## ERP and connector integrations

Use `GET /api/v1/integrations/orders` with an active store-bound Bearer key that has `read` or `readwrite` access. The endpoint derives the shop from the key and requires `INTEGRATION_ORDERS_CURSOR_SECRET`, shared across Core replicas. To sync incrementally, request the first page with your UTC `updated_since` boundary, follow `next_cursor` until it is `null`, and save the returned `watermark` after applying the last page. Apply changes idempotently and replay with a small overlap after a retry. Preserve `currency: null` for orders whose historical currency is unknown. A client can supply `expected_updated_at` to `PATCH /orders/statuses:batch` to detect conflicting updates. See the [ERP delta contract in Russian](README.ru.md#дельта-заказов-для-erp).

The internal Jobs API scopes jobs by store and channel, with idempotent submissions, leased claims, retries and dead-letter inspection. It separates worker credentials from integration and operator credentials. The [example connector](scripts/connector_client.py) and [smoke script](scripts/connector_smoke.py) are intended for a synthetic shop. See [connector jobs in Russian](README.ru.md#очередь-коннекторов) for routes and settings. Extra seller order read channels are operator-configured and grant read access only. See [channel configuration in Russian](README.ru.md#дополнительные-каналы-просмотра-заказов-продавца).

## Model Context Protocol (MCP)

With the storefront proxy configured, a buyer connects to `/mcp` on the shop's domain. In a local Core instance, the buyer endpoint is `http://localhost:8000/mcp/storefront` by default. It uses Streamable HTTP. Core routes buyer tools to the verified shop in SaaS. Applicable shop policies can restrict availability.

| Tools | Purpose |
| --- | --- |
| `search_products`, `get_product` | Browse the catalog where public access is enabled |
| `create_quote`, `get_quote` | Prepare a pickup quote and check its status |
| `purchase_quote`, `get_purchase` | Purchase a buyer-confirmed quote and read the resulting order and payment |

A buyer issues a time-limited, store-scoped grant before an agent can quote or purchase. The buyer reviews the amount and accepts the applicable sale terms at `confirmation_url`. Repeating a completed purchase returns the same order and payment. Seller MCP is a separate, grant-scoped interface for authorized operations. The presence of MCP does not require an external model for these tools. See [buyer MCP configuration in Russian](README.ru.md#mcp-для-покупателей).

## Hosted SaaS controls

- **Onboarding and policy.** `SAAS_LEGAL_MODE=required` gates new Free shops on a confirmed account, an operator-approved package, the exact hostname and two explicit confirmations. A separate six-digit code is tied to that package and account. Migration `0084_seller_legal_receipts` stores the receipt with the shop creation transaction. A store-specific restriction can stop new public activity and preserve access to existing obligations. `pilot` and an unset mode preserve the compatibility flow. See the [Russian onboarding reference and synthetic configuration](README.ru.md#серверный-допуск-saas).
- **Paid plans.** In `required`, Core blocks new Pro and Enterprise obligations and AI pack purchases. A first confirmation for an unpaid existing invoice also stays blocked because setting `paid_at` would activate rights. Previous confirmed operations remain readable and replayable. The [Russian billing reference](README.ru.md#оплаченные-периоды-saas) describes the existing hosted records. The Russian reference uses synthetic pricing for its test configuration.
- **AI features.** Catalog drafts are private to the author until explicitly applied. Model-backed assistance and image features depend on permissions, server configuration and budget. SaaS Free excludes image generation. `required` disables model-backed flows before reservation or provider calls, even after onboarding acceptance. Review [catalog assistant settings in Russian](README.ru.md#помощник-в-карточке-товара) and [quota and usage details in Russian](README.ru.md#квоты-счета-pro-и-пакеты-ии) before enabling a test profile.

## Production and security

- Keep PostgreSQL, Redis, Core administration and internal APIs on a private network. Use TLS at the ingress. For SaaS, verify domain ownership, pass the trusted `Host` to Core and reject requests where it does not match the TLS virtual host. Do not use caller-supplied tenant headers to route hosted storefronts.
- Run the API and workers with a separate PostgreSQL runtime role. The runtime role must have neither `SUPERUSER` nor `BYPASSRLS`, and it must not own application tables or inherit those privileges. Apply migrations with `DB_MIGRATION_USER` and `DB_MIGRATION_PASSWORD`. Grant runtime access to required objects without transferring ownership. See [PostgreSQL role setup in Russian](README.ru.md#роли-postgresql-в-production).
- Self-hosted legacy routes can accept `X-Tenant-Id`; some integration routes accept requests without a key when `API_KEYS` is empty. Limit network access and configure credentials before exposing any integration. Keep API keys, webhook signing and cursor secrets, provider credentials and encryption keys out of Git and client code. Use separate credentials for integrations, buyers, sellers and operators.
- With `ON_PREM_CHECKOUT_ENABLED=1`, self-hosted storefronts place new orders through the internal checkout service. A new order on public `POST /api/v1/orders` requires a configured `API_KEYS` integration credential with `write` or `readwrite`. Configure credentials for importers before enabling reserved checkout. Previous orders can still be replayed when Core can verify the original buyer, guest session or integration access. A legacy guest order without a bound session cannot be replayed through this route.
- Keep development features private. In particular, `ENV=dev` relaxes access to demo operator tools. Use a private media bucket for S3-backed installations and verify authorized reads and restores. Review [store isolation](README.ru.md#изоляция-магазинов-в-saas) and [internal operation secrets](README.ru.md#секреты-внутренних-операций) before deployment.
- Back up the database, media and protected configuration before applying migrations. Test a restore and review migration rollback guards. The onboarding receipt migration refuses a schema downgrade while receipts exist. If an older Core cannot enforce your admission policy, close new onboarding at the ingress before reverting the application.

## Tests and contributions

Use a disposable database for the test suite. The development stack can run the contract validator, the same lint checks as CI, and the PostgreSQL tests.

```bash
docker compose exec -T app python scripts/validate_openapi.py
docker compose exec -T app ruff check --select E9,F63,F7,F82 .
docker compose exec -T app env RUN_DB_TESTS=1 python -m pytest -q
```

Database tests can apply migrations and seed test data. CI uses Python 3.11 and PostgreSQL 16. Two CDEK test modules are collected only when the optional standalone adapter is installed. See the [CI workflow](.github/workflows/ci.yml) and [OpenAPI tests](tests/test_openapi_contract.py) for the maintained checks.

For changes to an API, include the relevant test results and describe any effect on the public schema in the pull request. Use synthetic data for examples and bug reports. Keep private logs, credentials and customer records out of public issues and pull requests.

Detailed operator procedures, migration notes and configuration examples remain in the [full Russian reference](README.ru.md).
