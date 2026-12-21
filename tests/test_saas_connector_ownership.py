from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from src.core import db
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.services import seller_memberships
from src.core.services.saas_connector_ownership import OwnerCheckError, begin_owner_check, recheck_owner

from test_seller_memberships import seller_shops


FLAG = "SAAS_CONNECTOR_OWNER_CHECK_ENABLED"
PRODUCT = "connector.ozon"


@pytest.fixture
def owners(seller_shops, monkeypatch):  # noqa: F811
    (first, second), accounts = seller_shops
    for shop, entries in ((first, (("owner_a", "owner"), ("active", "staff"))), (second, (("owner_b", "owner"),))):
        with db.session_scope(tenant_id=shop) as session:
            session.execute(text("""
                INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:shop, :user, :role)
            """), [{"shop": shop, "user": accounts[name][1], "role": role} for name, role in entries])
    monkeypatch.setenv("SAAS_LEGAL_MODE", "pilot")
    monkeypatch.setenv(FLAG, "1")
    tokens = {name: details[2]["Authorization"].removeprefix("Bearer ") for name, details in accounts.items()}
    return (first, second), accounts, tokens


def test_current_ownership_has_a_fresh_immutable_scope_and_cannot_authorize_issuance(owners):
    (first, second), accounts, tokens = owners
    check = begin_owner_check(first, PRODUCT, access_token=tokens["owner_a"])
    assert check.scope.tenant_id == first and check.scope.product_id == PRODUCT
    assert check.scope.assignment_id.version == 4
    assert check.owner_revision > 0
    assert check.issuance_ready is False
    assert check.scope != begin_owner_check(first, PRODUCT, access_token=tokens["owner_a"]).scope
    assert begin_owner_check(second, "connector.wildberries", access_token=tokens["owner_b"]).scope.tenant_id == second
    assert tokens["owner_a"] not in repr(check)
    assert accounts["owner_a"][0] not in repr(check)
    assert "_principal" not in repr(check)
    recheck_owner(check, check.scope, access_token=tokens["owner_a"])
    recheck_owner(check, check.scope, access_token=tokens["owner_a"])
    with pytest.raises(FrozenInstanceError):
        check.scope.product_id = "connector.wildberries"
    for changed in (
        replace(check.scope, tenant_id=second),
        replace(check.scope, product_id="connector.yandex-market"),
        replace(check.scope, assignment_id=uuid4()),
    ):
        with pytest.raises(OwnerCheckError, match="connector_owner_scope_changed"):
            recheck_owner(check, changed, access_token=tokens["owner_a"])


def test_disabled_and_ineligible_requests_fail_closed(owners, monkeypatch):
    (first, second), _, tokens = owners
    for token in ("", "invalid", tokens["active"], tokens["owner_b"]):
        with pytest.raises(OwnerCheckError, match="connector_owner_check_denied"):
            begin_owner_check(first, PRODUCT, access_token=token)
    with pytest.raises(OwnerCheckError, match="connector_owner_check_denied"):
        begin_owner_check(second, PRODUCT, access_token=tokens["owner_a"])
    with pytest.raises(OwnerCheckError, match="connector_owner_check_denied"):
        begin_owner_check(first, "connector.unapproved", access_token=tokens["owner_a"])

    check = begin_owner_check(first, PRODUCT, access_token=tokens["owner_a"])
    for flag in (None, "0", "true"):
        if flag is None:
            monkeypatch.delenv(FLAG)
        else:
            monkeypatch.setenv(FLAG, flag)
        with pytest.raises(OwnerCheckError, match="connector_owner_check_unavailable"):
            begin_owner_check(first, PRODUCT, access_token=tokens["owner_a"])
        with pytest.raises(OwnerCheckError, match="connector_owner_check_unavailable"):
            recheck_owner(check, check.scope, access_token=tokens["owner_a"])
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    monkeypatch.delenv("SAAS_LEGAL_STORES", raising=False)
    with pytest.raises(OwnerCheckError, match="connector_owner_check_denied"):
        recheck_owner(check, check.scope, access_token=tokens["owner_a"])
    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "on-prem")
    with pytest.raises(OwnerCheckError, match="connector_owner_check_unavailable"):
        recheck_owner(check, check.scope, access_token=tokens["owner_a"])


@pytest.mark.parametrize("ended_by", ["expiry", "logout", "unconfirmed", "disabled_shop", "lost_permission"])
def test_recheck_reads_live_session_account_shop_and_permissions(owners, monkeypatch, ended_by):
    (first, _), accounts, tokens = owners
    check = begin_owner_check(first, PRODUCT, access_token=tokens["owner_a"])
    owner = accounts["owner_a"][1]
    with db._engine.begin() as conn:
        if ended_by == "expiry":
            conn.execute(text("UPDATE access_tokens SET expires_at = now() WHERE user_id = :user"), {"user": owner})
        elif ended_by == "logout":
            conn.execute(text("UPDATE access_tokens SET revoked_at = now() WHERE user_id = :user"), {"user": owner})
        elif ended_by == "unconfirmed":
            conn.execute(text("UPDATE users SET is_confirmed = false WHERE id = :user"), {"user": owner})
        elif ended_by == "disabled_shop":
            conn.execute(text("UPDATE tenants SET enabled = false WHERE id = :shop"), {"shop": first})
    if ended_by == "lost_permission":
        monkeypatch.setitem(seller_memberships.ROLE_OPERATIONS, "owner", ("orders.read",))

    with pytest.raises(OwnerCheckError, match="connector_owner_check_denied"):
        recheck_owner(check, check.scope, access_token=tokens["owner_a"])
    with pytest.raises(OwnerCheckError, match="connector_owner_check_denied"):
        begin_owner_check(first, PRODUCT, access_token=tokens["owner_a"])


def test_same_user_cannot_rebind_an_attempt_to_a_new_session(owners):
    (first, _), accounts, tokens = owners
    check = begin_owner_check(first, PRODUCT, access_token=tokens["owner_a"])
    new_token = token_urlsafe(32)
    with db._engine.begin() as conn, Session(bind=conn) as session:
        AccessTokensRepository(session).create(
            accounts["owner_a"][1], new_token, datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        session.commit()
    assert begin_owner_check(first, PRODUCT, access_token=new_token).scope != check.scope
    with pytest.raises(OwnerCheckError, match="connector_owner_check_denied"):
        recheck_owner(check, check.scope, access_token=new_token)


def test_owner_transfer_invalidates_the_old_principal_and_does_not_move_the_assignment(owners):
    (first, second), accounts, tokens = owners
    previous = begin_owner_check(first, PRODUCT, access_token=tokens["owner_a"])
    elsewhere = begin_owner_check(second, PRODUCT, access_token=tokens["owner_b"])
    with db._engine.begin() as conn:
        conn.execute(text("""
            UPDATE seller_memberships SET role = 'staff' WHERE tenant_id = :shop AND user_id = :user
        """), {"shop": first, "user": accounts["owner_a"][1]})
        conn.execute(text("""
            INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:shop, :user, 'owner')
        """), {"shop": first, "user": accounts["owner_b"][1]})
    with pytest.raises(OwnerCheckError, match="connector_owner_check_denied"):
        recheck_owner(previous, previous.scope, access_token=tokens["owner_a"])
    with pytest.raises(OwnerCheckError, match="connector_owner_revision_changed"):
        recheck_owner(previous, previous.scope, access_token=tokens["owner_b"])
    transferred = begin_owner_check(first, PRODUCT, access_token=tokens["owner_b"])
    assert transferred.owner_revision > previous.owner_revision
    assert transferred.scope != previous.scope
    recheck_owner(elsewhere, elsewhere.scope, access_token=tokens["owner_b"])

    with db._engine.begin() as conn:
        for account, role in (("owner_b", "staff"), ("owner_a", "owner")):
            conn.execute(text("""
                UPDATE seller_memberships SET role = :role WHERE tenant_id = :shop AND user_id = :user
            """), {"shop": first, "user": accounts[account][1], "role": role})
    restored = begin_owner_check(first, PRODUCT, access_token=tokens["owner_a"])
    assert restored.owner_revision > transferred.owner_revision
    assert restored.issuance_ready is False
    with pytest.raises(OwnerCheckError, match="connector_owner_revision_changed"):
        recheck_owner(previous, previous.scope, access_token=tokens["owner_a"])


def test_staff_and_noop_owner_updates_leave_revision_and_runtime_cannot_write_it(owners):
    (first, second), accounts, tokens = owners
    current = begin_owner_check(first, PRODUCT, access_token=tokens["owner_a"])
    with db._engine.begin() as conn:
        conn.execute(text("""
            UPDATE seller_memberships SET revoked_at = now() WHERE tenant_id = :shop AND user_id = :user
        """), {"shop": first, "user": accounts["active"][1]})
        conn.execute(text("""
            UPDATE seller_memberships SET role = 'owner' WHERE tenant_id = :shop AND user_id = :user
        """), {"shop": first, "user": accounts["owner_a"][1]})
    recheck_owner(current, current.scope, access_token=tokens["owner_a"])
    with db.session_scope(tenant_id=first) as session:
        assert session.execute(text("SELECT tenant_id, revision FROM saas_connector_owner_revisions")).all() == [
            (first, current.owner_revision)
        ]
        assert session.execute(text("UPDATE saas_connector_owner_revisions SET revision = 42")).rowcount == 0
        assert session.execute(text("DELETE FROM saas_connector_owner_revisions")).rowcount == 0
        with pytest.raises(DBAPIError) as denied, session.begin_nested():
            session.execute(text("INSERT INTO saas_connector_owner_revisions VALUES (:tenant, 42)"), {"tenant": second})
        assert denied.value.orig.pgcode == "42501"
    with db.session_scope(tenant_id="") as session:
        assert session.execute(text("SELECT tenant_id FROM saas_connector_owner_revisions")).all() == []
    recheck_owner(current, current.scope, access_token=tokens["owner_a"])


def test_removing_and_reappointing_the_same_owner_advances_only_on_commit(owners):
    (first, _), accounts, tokens = owners
    current = begin_owner_check(first, PRODUCT, access_token=tokens["owner_a"])
    with db._engine.connect() as conn:
        for commit in (False, True):
            with conn.begin() as transaction:
                scope = {"shop": first, "user": accounts["owner_a"][1]}
                conn.execute(text("DELETE FROM seller_memberships WHERE tenant_id = :shop AND user_id = :user"), scope)
                conn.execute(text("""
                    INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES (:shop, :user, 'owner')
                """), scope)
                assert conn.scalar(text("""
                    SELECT revision FROM saas_connector_owner_revisions WHERE tenant_id = :shop
                """), scope) > current.owner_revision
                # Another transaction reads the committed version and owner together.
                recheck_owner(current, current.scope, access_token=tokens["owner_a"])
                if not commit:
                    transaction.rollback()
    with pytest.raises(OwnerCheckError, match="connector_owner_revision_changed"):
        recheck_owner(current, current.scope, access_token=tokens["owner_a"])
    assert begin_owner_check(first, PRODUCT, access_token=tokens["owner_a"]).owner_revision > current.owner_revision
