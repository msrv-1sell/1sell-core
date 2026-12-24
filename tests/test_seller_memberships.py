from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from src.core import db
from src.core.app import create_app
from src.core.repositories.access_tokens import AccessTokensRepository


@pytest.fixture
def seller_shops(monkeypatch, setup_test_database):
    marker = uuid4().hex
    shops = [f"seller-{letter}-{marker}" for letter in ("a", "b")]
    runtime_role = f"seller_test_{marker}"
    accounts = {}
    with db.session_scope(tenant_id="") as session:
        for shop in shops:
            session.execute(text("INSERT INTO tenants (id, name) VALUES (:id, :id)"), {"id": shop})
        for name in ("owner_a", "owner_b", "active", "revoked", "expired"):
            email = f"{name}-{marker}@example.com"
            user_id = session.scalar(text("""
                INSERT INTO users (email, is_confirmed) VALUES (:email, true) RETURNING id
            """), {"email": email})
            token = uuid4().hex
            AccessTokensRepository(session).create(
                user_id, token, datetime.now(timezone.utc) + timedelta(minutes=10),
            )
            accounts[name] = (email, user_id, {"Authorization": f"Bearer {token}"})

    with db._engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE ROLE {runtime_role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        conn.exec_driver_sql(f"GRANT {runtime_role} TO CURRENT_USER")
        conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA public TO {runtime_role}")
        conn.exec_driver_sql(
            f"GRANT SELECT, UPDATE ON tenants, users TO {runtime_role}"
        )
        conn.exec_driver_sql(f"GRANT SELECT, UPDATE ON access_tokens TO {runtime_role}")
        conn.exec_driver_sql(
            f"GRANT SELECT, INSERT, UPDATE ON seller_memberships, seller_invitations TO {runtime_role}"
        )
        conn.exec_driver_sql(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON saas_connector_owner_revisions TO {runtime_role}"
        )
        conn.exec_driver_sql(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON saas_connector_assignments, "
            f"saas_connector_assignment_revocations, saas_extension_enrollments, "
            f"saas_extension_enrollment_registered, saas_studio_purchase_shops TO {runtime_role}"
        )
        conn.exec_driver_sql(f"GRANT SELECT ON api_keys, unf_stock_guards TO {runtime_role}")
        conn.exec_driver_sql(f"GRANT SELECT ON storefront_studio_designs TO {runtime_role}")
        conn.exec_driver_sql(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON storefront_appearance, storefront_appearance_publications, "
            f"storefront_appearance_templates, connector_jobs TO {runtime_role}"
        )

    def use_role(session, transaction, connection):
        connection.exec_driver_sql(f"SET LOCAL ROLE {runtime_role}")

    monkeypatch.setenv("INTEGRATION_ACCESS_MODE", "saas")
    monkeypatch.setenv("ENV", "test")
    event.listen(db._SessionLocal, "after_begin", use_role)
    try:
        yield shops, accounts
    finally:
        event.remove(db._SessionLocal, "after_begin", use_role)
        with db._engine.begin() as conn:
            for shop in shops:
                conn.execute(text("DELETE FROM tenants WHERE id = :id"), {"id": shop})
            for _, user_id, _ in accounts.values():
                conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
            conn.exec_driver_sql(f"DROP OWNED BY {runtime_role}")
            conn.exec_driver_sql(f"DROP ROLE {runtime_role}")


def test_seller_invitation_and_membership_lifecycle(seller_shops):
    (shop_a, shop_b), accounts = seller_shops
    owner_a = accounts["owner_a"][2]
    owner_b = accounts["owner_b"][2]
    active = accounts["active"][2]
    revoked = accounts["revoked"][2]
    revoked_id = accounts["revoked"][1]
    client = TestClient(create_app())
    shops_url = "/api/v1/seller/shops"
    a, b = f"{shops_url}/{shop_a}", f"{shops_url}/{shop_b}"

    def issue_owner(shop, name):
        return client.post("/admin/seller/invitations", data={
            "tenant_id": shop, "email": accounts[name][0],
        })

    def accept(shop_url, response, headers):
        assert response.status_code == 201, response.text
        assert response.headers["Cache-Control"] == "no-store"
        return client.post(f"{shop_url}/invitations/accept", headers=headers, json={
            "token": response.json()["token"],
        })

    assert client.get(shops_url, headers={"X-User-Id": str(accounts["owner_a"][1])}).status_code == 401
    first = issue_owner(shop_a, "owner_a")
    assert accept(b, first, owner_a).status_code == 404
    assert accept(a, first, active).status_code == 403
    assert accept(a, first, owner_a).json()["role"] == "owner"
    assert accept(a, first, owner_a).status_code == 409
    assert issue_owner(shop_a, "owner_b").status_code == 409
    assert accept(b, issue_owner(shop_b, "owner_b"), owner_b).json()["role"] == "owner"
    assert client.post(f"{b}/invitations", headers=owner_a, json={
        "email": accounts["active"][0],
    }).status_code == 403

    for name in ("active", "revoked"):
        invitation = client.post(f"{a}/invitations", headers=owner_a, json={"email": accounts[name][0]})
        assert accept(a, invitation, accounts[name][2]).json()["role"] == "staff"

    assert client.get(shops_url, headers=active).json() == [
        {"tenant_id": shop_a, "name": shop_a, "role": "staff"},
    ]
    assert client.get(f"{a}/access?operation=orders.write", headers=active).status_code == 200
    assert client.get(f"{a}/access?operation=staff.manage", headers=active).status_code == 403
    assert client.get(f"{b}/access", headers={**active, "X-Tenant-Id": shop_a}).status_code == 403
    assert client.delete(f"{b}/staff/{revoked_id}", headers=owner_b).status_code == 404
    assert client.delete(f"{a}/staff/{revoked_id}", headers=active).status_code == 403
    assert client.delete(f"{a}/staff/{revoked_id}", headers=owner_a).status_code == 204
    assert client.get(f"{a}/access", headers=revoked).status_code == 403
    assert client.get(shops_url, headers=revoked).json() == []

    duplicate = client.post(f"{a}/invitations", headers=owner_a, json={"email": accounts["revoked"][0]})
    assert accept(a, duplicate, revoked).json()["error"]["code"] == "seller_membership_exists"

    expiring = client.post(f"{a}/invitations", headers=owner_a, json={"email": accounts["expired"][0]})
    digest = sha256(expiring.json()["token"].encode()).hexdigest()
    with db.session_scope(tenant_id=shop_a) as session:
        assert session.execute(text("""
            UPDATE seller_invitations SET expires_at = clock_timestamp() - interval '1 second'
            WHERE token_hash = :digest
        """), {"digest": digest}).rowcount == 1
    assert accept(a, expiring, accounts["expired"][2]).status_code == 410

    with db.session_scope(tenant_id=shop_a) as session:
        session.execute(text("UPDATE tenants SET enabled = false WHERE id = :id"), {"id": shop_a})
    assert client.get(f"{a}/access", headers=active).status_code == 403
    assert client.get(shops_url, headers=active).json() == []
    assert client.get(f"{b}/access", headers=owner_b).status_code == 200
