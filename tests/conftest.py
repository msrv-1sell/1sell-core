"""
Pytest configuration and fixtures
"""
import logging
import os
import sys
from uuid import uuid4

import pytest

from alembic import command
from alembic.config import Config
from sqlalchemy import event, text

from src.core import db
from src.core.db import session_scope

os.environ.setdefault("ACCESS_TTL_SECONDS", "900")
os.environ.setdefault("REFRESH_TTL_SECONDS", "2592000")
os.environ.setdefault("ENV", "test")
os.environ.setdefault("AUTH_MODE", "otp+password")

# Глушим SMTP настройки в тестовой среде
os.environ["SMTP_HOST"] = ""
os.environ["SMTP_PORT"] = "465"
os.environ["SMTP_USERNAME"] = ""
os.environ["SMTP_PASSWORD"] = ""
os.environ.setdefault("MAIL_FROM", "")


pytest_plugins = ("pytest_asyncio",)


@pytest.fixture
def preserve_logging():
    names = ("", "app.http", "app.slow", "httpx", "uvicorn.access")
    loggers = [logging.getLogger(name) for name in names]
    settings = [
        (logger.handlers[:], logger.level, logger.propagate, logger.disabled)
        for logger in loggers
    ]
    try:
        yield
    finally:
        for logger, (handlers, level, propagate, disabled) in zip(loggers, settings):
            logger.handlers = handlers
            logger.setLevel(level)
            logger.propagate = propagate
            logger.disabled = disabled


@pytest.fixture
def publish_batch_catalog():
    def publish(client, count, *, with_offers=False):
        prefix = uuid4().hex
        product_ids = [f"batch-product-{prefix}-{i}" for i in range(count)]
        response = client.post("/api/v1/products:batch", json=[
            {"id": product_id, "external_id": product_id, "title": f"Test product {i}"}
            for i, product_id in enumerate(product_ids)
        ])
        assert response.status_code == 200 and response.json()["succeeded"] == count, response.text

        offer_ids = []
        if with_offers:
            offer_ids = [f"batch-offer-{prefix}-{i}" for i in range(count)]
            response = client.post("/api/v1/offers:batch", json=[
                {"id": offer_id, "product_id": product_id, "sku": offer_id}
                for product_id, offer_id in zip(product_ids, offer_ids)
            ])
            assert response.status_code == 200 and response.json()["succeeded"] == count, response.text
        return product_ids, offer_ids

    return publish


@pytest.fixture(autouse=True)
def reset_auth_ttl(monkeypatch):
    """Сбрасывает TTL токенов на дефолтные значения перед каждым тестом"""
    monkeypatch.setenv("ACCESS_TTL_SECONDS", "900")
    monkeypatch.setenv("REFRESH_TTL_SECONDS", "2592000")


# Global flag to ensure seed runs only once
_seed_executed = False


@pytest.fixture(autouse=True)
def hosting_invoice_runtime_role(request, setup_test_database):
    """Exercise invoice RLS even when the synthetic database uses an admin login."""
    if request.node.path.name not in {
        "test_hosting_invoices.py", "test_saas_self_service.py", "test_seller_agent_access.py", "test_storefront_mcp.py",
        "test_seller_sync_retry.py", "test_cdek_shipments.py", "test_saas_tariff_packs.py", "test_seller_catalog_ai.py",
    }:
        yield
        return

    role = f"hosting_invoice_test_{uuid4().hex}"
    with db._engine.begin() as connection:
        bypasses_rls = connection.scalar(text("""
            SELECT rolsuper OR rolbypassrls FROM pg_catalog.pg_roles WHERE rolname = current_user
        """))
        if bypasses_rls:
            connection.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
            connection.exec_driver_sql(f"GRANT {role} TO CURRENT_USER")
            connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {role}")
            connection.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}")
            connection.exec_driver_sql(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}")

    if not bypasses_rls:
        yield
        return

    def apply_runtime_role(session, transaction, connection):
        connection.exec_driver_sql(f"SET LOCAL ROLE {role}")

    event.listen(db._SessionLocal, "after_begin", apply_runtime_role)
    try:
        yield
    finally:
        event.remove(db._SessionLocal, "after_begin", apply_runtime_role)
        with db._engine.begin() as connection:
            connection.exec_driver_sql(f"DROP OWNED BY {role}")
            connection.exec_driver_sql(f"DROP ROLE {role}")


@pytest.fixture(autouse=True)
def clean_database(hosting_invoice_runtime_role):
    """
    Fixture to clean database between tests
    """
    yield
    
    # Clean up after test
    try:
        from src.core.db import session_scope
        from sqlalchemy import MetaData, Table, delete
        
        with session_scope() as s:
            md = MetaData()
            
            # Clean cart-related tables
            tables_to_clean = [
                'cart_items',
                'carts',
                'idempotency_keys',
                'user_addresses',
                'email_outbox',
                'email_otps',
                'access_tokens',
                'refresh_tokens',
                'password_resets',
            ]
            for table_name in tables_to_clean:
                try:
                    table = Table(table_name, md, autoload_with=s.bind)
                    s.execute(delete(table))
                except Exception:
                    pass  # Table might not exist
            
            s.commit()
    except Exception:
        pass  # Don't fail tests if cleanup fails


@pytest.fixture(scope="session", autouse=True)
def setup_test_database():
    """
    Fixture to setup test database before running tests.
    This runs once per test session.
    """
    global _seed_executed

    # Ensure migrations are applied for each test session
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    try:
        cfg = Config(os.path.join(project_root, "alembic.ini"))
        cfg.set_main_option("script_location", os.path.join(project_root, "alembic"))
        cfg.set_main_option("prepend_sys_path", project_root)
        # In-process migrations must preserve pytest's logging configuration.
        cfg.attributes["configure_logging"] = False
        command.upgrade(cfg, "head")
    except Exception as exc:
        print(f"⚠️  Warning: alembic upgrade failed: {exc}")
        _ensure_payment_schema()
    else:
        _ensure_payment_schema()
    
    # Only run if RUN_DB_TESTS is set
    if os.getenv("RUN_DB_TESTS") != "1":
        return
    
    # Only seed once per test session
    if _seed_executed:
        print("\n♻️  Database already seeded, skipping...\n")
        yield
        return
    
    _seed_executed = True
    
    # Seed the database with test data
    # Import and run the seeder directly to ensure it runs in test context
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
    
    try:
        from scripts.seed_clothing_store import main as seed_main
        print("\n🌱 Seeding test database...")
        result = seed_main()
        if result != 0:
            print("⚠️  Warning: Seed script returned non-zero exit code")
        print("✅ Test database seeded\n")
    except Exception as e:
        print(f"❌ Error seeding test database: {e}")
        # Don't fail - data might already exist from CI seed step
    
    yield
# Helper to ensure new payment tables/columns exist in test DB
def _ensure_payment_schema() -> None:
    ddl_statements = [
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS currency VARCHAR(3) NOT NULL DEFAULT 'RUB'",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS provider VARCHAR(64) NOT NULL DEFAULT 'dev'",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS provider_intent_id VARCHAR(128)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS client_secret VARCHAR(256)",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS provider_payload JSONB NOT NULL DEFAULT '{}'::jsonb",
        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS next_action JSONB",
        "ALTER TABLE payments ALTER COLUMN updated_at SET DEFAULT CURRENT_TIMESTAMP",
        """
        CREATE TABLE IF NOT EXISTS payment_events (
            id BIGSERIAL PRIMARY KEY,
            payment_id TEXT NOT NULL REFERENCES payments(id) ON DELETE CASCADE,
            event_type VARCHAR(64) NOT NULL,
            provider_event_id VARCHAR(128),
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS payment_refunds (
            id TEXT PRIMARY KEY,
            payment_id TEXT NOT NULL REFERENCES payments(id) ON DELETE CASCADE,
            amount NUMERIC(12,2) NOT NULL,
            currency VARCHAR(3) NOT NULL DEFAULT 'RUB',
            status VARCHAR(32) NOT NULL,
            provider_refund_id VARCHAR(128),
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
    ]

    with session_scope() as s:
        for stmt in ddl_statements:
            s.execute(text(stmt))
        s.commit()
    
    # Cleanup after tests (optional)
    # We don't clean up because other tests might need the data

