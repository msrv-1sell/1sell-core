from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from time import monotonic, sleep
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src.core import db
from src.core.services.saas_connector_assignments import (
    ConnectorAssignment,
    VerifiedPurchase,
    recheck_assignment,
    revoke_assignment,
    save_assignment,
)
from src.core.services.saas_connector_ownership import OwnerCheckError, begin_owner_check

from test_saas_connector_ownership import PRODUCT, owners
from test_seller_memberships import seller_shops


FLAG = "SAAS_CONNECTOR_ASSIGNMENTS_ENABLED"


@pytest.fixture
def shops(owners, monkeypatch):  # noqa: F811
    shop_ids, accounts, tokens = owners
    monkeypatch.setenv(FLAG, "1")
    try:
        yield shop_ids, accounts, tokens
    finally:
        with db._engine.begin() as conn:
            for shop in shop_ids:
                conn.execute(text("DELETE FROM saas_connector_assignment_revocations WHERE tenant_id=:shop"), {"shop": shop})
                conn.execute(text("DELETE FROM saas_connector_assignments WHERE tenant_id=:shop"), {"shop": shop})


def purchase(shop, accounts, tokens, *, account="owner_a", reference="synthetic-purchase", product=PRODUCT):
    check = begin_owner_check(shop, product, access_token=tokens[account])
    assignment = ConnectorAssignment(shop, product, check.scope.assignment_id, str(check.owner_revision), reference)
    return check, VerifiedPurchase(assignment, accounts[account][1])


def test_assignment_repeat_is_safe_and_periodic_check_needs_no_seller_session(shops, monkeypatch):
    (first, _), accounts, tokens = shops
    check, decision = purchase(first, accounts, tokens)
    assignment = decision.assignment
    monkeypatch.delenv(FLAG)
    with pytest.raises(OwnerCheckError, match="connector_assignment_unavailable"):
        save_assignment(check, decision, access_token=tokens["owner_a"])
    monkeypatch.setenv(FLAG, "1")
    for token in ("", tokens["active"], tokens["owner_b"]):
        with pytest.raises(OwnerCheckError, match="connector_owner_check_denied"):
            save_assignment(check, decision, access_token=token)
    assert save_assignment(check, decision, access_token=tokens["owner_a"]) == assignment
    assert save_assignment(check, decision, access_token=tokens["owner_a"]) == assignment
    assert assignment.issuance_ready is False
    with db._engine.begin() as conn:
        conn.execute(text("UPDATE access_tokens SET revoked_at=now() WHERE user_id=:user"), {"user": accounts["owner_a"][1]})
    assert recheck_assignment(assignment, decision) == assignment
    with pytest.raises(OwnerCheckError, match="connector_owner_check_denied"):
        save_assignment(check, decision, access_token=tokens["owner_a"])
    with db.session_scope(tenant_id=first) as session:
        row, = session.execute(text("SELECT * FROM saas_connector_assignments")).mappings().all()
        assert set(row) == {"tenant_id", "product_id", "assignment_id", "owner_revision", "purchase_ref"}
        assert session.execute(text("UPDATE saas_connector_assignments SET purchase_ref='changed'")).rowcount == 0
        assert session.execute(text("DELETE FROM saas_connector_assignments")).rowcount == 0
    monkeypatch.delenv(FLAG)
    with pytest.raises(OwnerCheckError, match="connector_assignment_unavailable"):
        recheck_assignment(assignment, decision)


@pytest.mark.parametrize("invalid", ["0", "01", "-1", "+1", "1.0", "9223372036854775808", 1, True])
def test_noncanonical_revisions_are_rejected(invalid):
    with pytest.raises(OwnerCheckError, match="connector_assignment_invalid"):
        ConnectorAssignment("synthetic-shop", PRODUCT, uuid4(), invalid, "synthetic-purchase")


def test_scope_and_foreign_purchase_cannot_be_substituted(shops):
    (first, second), accounts, tokens = shops
    check, decision = purchase(first, accounts, tokens)
    original = decision.assignment
    for change in (
        {"assignment_id": uuid4()},
        {"tenant_id": second},
        {"product_id": "connector.yandex-market"},
        {"owner_revision": str(int(original.owner_revision) + 1)},
    ):
        forged = replace(decision, assignment=replace(original, **change))
        with pytest.raises(OwnerCheckError, match="connector_assignment_conflict"):
            save_assignment(check, forged, access_token=tokens["owner_a"])
    with pytest.raises(OwnerCheckError, match="connector_purchase_owner_mismatch"):
        save_assignment(check, replace(decision, owner_user_id=accounts["owner_b"][1]), access_token=tokens["owner_a"])
    save_assignment(check, decision, access_token=tokens["owner_a"])
    changed = replace(original, purchase_ref="different-reference")
    with pytest.raises(OwnerCheckError, match="connector_assignment_conflict"):
        save_assignment(check, replace(decision, assignment=changed), access_token=tokens["owner_a"])
    with pytest.raises(OwnerCheckError, match="connector_assignment_conflict"):
        recheck_assignment(original, replace(decision, assignment=changed))
    with pytest.raises(OwnerCheckError, match="connector_assignment_conflict"):
        recheck_assignment(changed, replace(decision, assignment=changed))
    with db.session_scope(tenant_id=second) as session:
        assert session.scalar(text("SELECT count(*) FROM saas_connector_assignments")) == 0


def test_revoking_one_shop_does_not_reopen_on_exact_retry_or_affect_the_other(shops):
    (first, second), accounts, tokens = shops
    with db._engine.begin() as conn:
        conn.execute(text("UPDATE seller_memberships SET user_id=:user WHERE tenant_id=:shop AND role='owner'"),
                     {"shop": second, "user": accounts["owner_a"][1]})
    check_a, purchase_a = purchase(first, accounts, tokens)
    check_b, purchase_b = purchase(second, accounts, tokens)
    assignment_a = save_assignment(check_a, purchase_a, access_token=tokens["owner_a"])
    assignment_b = save_assignment(check_b, purchase_b, access_token=tokens["owner_a"])
    assert assignment_a.purchase_ref == assignment_b.purchase_ref
    assert "owner_user_id" not in repr(purchase_a)
    assert assignment_a.purchase_ref not in repr(purchase_a)
    revoke_assignment(assignment_a)
    revoke_assignment(assignment_a)
    with pytest.raises(OwnerCheckError, match="connector_assignment_revoked"):
        recheck_assignment(assignment_a, purchase_a)
    with pytest.raises(OwnerCheckError, match="connector_assignment_revoked"):
        save_assignment(check_a, purchase_a, access_token=tokens["owner_a"])
    fresh_check, same_revision = purchase(first, accounts, tokens)
    with pytest.raises(OwnerCheckError, match="connector_assignment_conflict"):
        save_assignment(fresh_check, same_revision, access_token=tokens["owner_a"])
    assert recheck_assignment(assignment_b, purchase_b) == assignment_b
    with db.session_scope(tenant_id=first) as session:
        assert session.scalar(text("SELECT count(*) FROM saas_connector_assignment_revocations")) == 1
        assert session.execute(text("DELETE FROM saas_connector_assignment_revocations")).rowcount == 0
    with db.session_scope(tenant_id=second) as session:
        assert session.scalar(text("SELECT count(*) FROM saas_connector_assignment_revocations")) == 0
    with db._engine.begin() as conn:
        with pytest.raises(DBAPIError) as denied, conn.begin_nested():
            conn.execute(text("DELETE FROM tenants WHERE id=:shop"), {"shop": first})
        assert denied.value.orig.pgcode == "23503"


def test_owner_transfer_back_requires_a_new_assignment_under_a_new_revision(shops):
    (first, _), accounts, tokens = shops
    check, decision = purchase(first, accounts, tokens)
    original = save_assignment(check, decision, access_token=tokens["owner_a"])
    with db._engine.begin() as conn:
        conn.execute(text("UPDATE seller_memberships SET user_id=:user WHERE tenant_id=:shop AND role='owner'"),
                     {"shop": first, "user": accounts["owner_b"][1]})
    with pytest.raises(OwnerCheckError, match="connector_owner_revision_changed"):
        recheck_assignment(original, decision)
    with db._engine.begin() as conn:
        conn.execute(text("UPDATE seller_memberships SET user_id=:user WHERE tenant_id=:shop AND role='owner'"),
                     {"shop": first, "user": accounts["owner_a"][1]})
    with pytest.raises(OwnerCheckError, match="connector_owner_revision_changed"):
        recheck_assignment(original, decision)
    with pytest.raises(OwnerCheckError, match="connector_owner_revision_changed"):
        save_assignment(check, decision, access_token=tokens["owner_a"])
    next_check, next_purchase = purchase(first, accounts, tokens)
    updated = save_assignment(next_check, next_purchase, access_token=tokens["owner_a"])
    assert updated.assignment_id != original.assignment_id
    assert int(updated.owner_revision) > int(original.owner_revision)
    assert recheck_assignment(updated, next_purchase) == updated
    revoke_assignment(original)
    assert recheck_assignment(updated, next_purchase) == updated


def test_missing_current_owner_denies_regular_recheck_but_allows_targeted_revocation(shops):
    (first, _), accounts, tokens = shops
    check, decision = purchase(first, accounts, tokens)
    original = save_assignment(check, decision, access_token=tokens["owner_a"])
    with db._engine.begin() as conn:
        conn.execute(text("UPDATE seller_memberships SET role='staff' WHERE tenant_id=:shop AND role='owner'"),
                     {"shop": first})
    with pytest.raises(OwnerCheckError, match="connector_owner_check_denied"):
        recheck_assignment(original, decision)
    revoke_assignment(original)
    with pytest.raises(OwnerCheckError, match="connector_assignment_revoked"):
        recheck_assignment(original, decision)


def test_concurrent_repeats_and_competing_scopes_create_one_row(shops):
    (first, _), accounts, tokens = shops
    check, decision = purchase(first, accounts, tokens)
    other_check, other_decision = purchase(first, accounts, tokens)
    gate = Barrier(3)

    def save(candidate, purchase_result):
        gate.wait(timeout=5)
        try:
            return save_assignment(candidate, purchase_result, access_token=tokens["owner_a"])
        except OwnerCheckError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(save, check, decision) for _ in range(2)]
        futures.append(pool.submit(save, other_check, other_decision))
        results = [future.result(timeout=15) for future in futures]
    bound = {result for result in results if isinstance(result, ConnectorAssignment)}
    assert len(bound) == 1
    assert "connector_assignment_conflict" in results
    with db.session_scope(tenant_id=first) as session:
        assert session.scalar(text("SELECT count(*) FROM saas_connector_assignments")) == 1


def test_save_waiting_behind_owner_changes_cannot_use_the_old_snapshot(shops):
    (first, _), accounts, tokens = shops
    check, decision = purchase(first, accounts, tokens)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db._engine.begin() as conn:
            for name in ("owner_b", "owner_a"):
                conn.execute(text("UPDATE seller_memberships SET user_id=:user WHERE tenant_id=:shop AND role='owner'"),
                             {"shop": first, "user": accounts[name][1]})
            save = pool.submit(save_assignment, check, decision, access_token=tokens["owner_a"])
            deadline = monotonic() + 5
            while monotonic() < deadline:
                with db._engine.connect() as observer:
                    if observer.scalar(text("""
                        SELECT EXISTS (
                            SELECT FROM pg_stat_activity
                            WHERE datname=current_database() AND wait_event_type='Lock'
                            AND query LIKE '%FOR SHARE OF%' AND query LIKE '%seller_memberships%'
                        )
                    """)):
                        break
                sleep(0.02)
            else:
                pytest.fail("Assignment did not wait for the real ownership row lock")
        with pytest.raises(OwnerCheckError, match="connector_owner_revision_changed"):
            save.result(timeout=10)
    with db.session_scope(tenant_id=first) as session:
        assert session.scalar(text("SELECT count(*) FROM saas_connector_assignments")) == 0
