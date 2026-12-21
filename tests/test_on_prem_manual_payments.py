import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import text

from src.core.db import session_scope
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.services.agent_stock_cleanup import cleanup_agent_stock_once

from test_on_prem_checkout import ORDERS, SELLER, attempt, bearer, expire, offline, state, submit


pytestmark = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="DB tests are optional")
SETTINGS = f"{SELLER}/checkout/manual-payment-settings"
OPTIONS = "/internal/on-prem/checkout-options"
INSTRUCTION = "Synthetic transfer instructions 050"


@pytest.fixture
def manual_checkout(offline):
    client, secret, users, offer = offline
    with session_scope(tenant_id="default") as session:
        before = dict(session.execute(text("SELECT * FROM on_prem_manual_payment_settings")).mappings().one())
        user = session.scalar(text("INSERT INTO users (email, is_confirmed) VALUES (:email,true) RETURNING id"),
                              {"email": f"{uuid4().hex}@example.com"})
        token = token_urlsafe(32)
        AccessTokensRepository(session).create(user, token, datetime.now(timezone.utc) + timedelta(minutes=10))
        session.execute(text("INSERT INTO seller_memberships (tenant_id, user_id, role) VALUES ('default',:id,'owner')"),
                        {"id": user})
    try:
        yield client, secret, {**users, "owner": bearer(token)}, offer, user
    finally:
        with session_scope(tenant_id="default") as session:
            session.execute(text("DELETE FROM seller_memberships WHERE tenant_id='default' AND user_id=:id"), {"id": user})
            session.execute(text("""
                INSERT INTO on_prem_manual_payment_settings
                    (tenant_id, version, receipt_enabled, receipt_hours, transfer_enabled, transfer_hours,
                     transfer_instructions, transfer_require_confirmation)
                VALUES (:tenant_id, :version, :receipt_enabled, :receipt_hours, :transfer_enabled, :transfer_hours,
                        :transfer_instructions, :transfer_require_confirmation)
                ON CONFLICT (tenant_id) DO UPDATE SET version=EXCLUDED.version,
                    receipt_enabled=EXCLUDED.receipt_enabled, receipt_hours=EXCLUDED.receipt_hours,
                    transfer_enabled=EXCLUDED.transfer_enabled, transfer_hours=EXCLUDED.transfer_hours,
                    transfer_instructions=EXCLUDED.transfer_instructions,
                    transfer_require_confirmation=EXCLUDED.transfer_require_confirmation
            """), before)


def settings_body(version, *, instructions=INSTRUCTION, receipt_enabled=True, transfer_enabled=True,
                  require_confirmation=True, receipt_hours=24, transfer_hours=72):
    return {
        "expected_version": version, "on_receipt": {"enabled": receipt_enabled, "reserve_hours": receipt_hours},
        "bank_transfer": {"enabled": transfer_enabled, "reserve_hours": transfer_hours, "instructions": instructions,
                          "require_confirmation_before_packing": require_confirmation},
    }


def options(client, secret):
    return client.get(OPTIONS, headers={"X-1sell-Checkout-Secret": secret})


def receipt(client, who, order_id):
    return client.get(f"{SELLER}/orders/{order_id}/manual-payment", headers=who)


def confirm(client, who, order_id, key="synthetic-receipt", amount="19.99", currency="RUB"):
    return client.post(f"{SELLER}/orders/{order_id}/manual-payment/confirm",
                       headers={**who, "Idempotency-Key": key}, json={"amount": amount, "currency": currency})


def transfer_order(client, secret, who, offer, *, require_confirmation=True):
    saved = client.put(SETTINGS, headers=who["owner"], json=settings_body(1, require_confirmation=require_confirmation))
    assert saved.status_code == 200
    payload = attempt(offer, payment_method="bank_transfer", payment_settings_version=saved.json()["version"])
    return payload


def test_settings_are_owner_only_and_preview_never_includes_instructions(manual_checkout):
    client, secret, who, _, _ = manual_checkout
    assert options(client, secret).json() == {"version": 1, "methods": [{"method": "on_receipt", "reserve_hours": 24}]}
    assert client.get(SETTINGS, headers=who["seller"]).status_code == 403
    assert client.put(SETTINGS, headers=who["seller"], json=settings_body(1)).status_code == 403
    assert client.get(OPTIONS).status_code == 404
    for data in (
        settings_body(1, instructions="  "),
        settings_body(1, receipt_enabled=False, transfer_enabled=False),
        settings_body(1, receipt_hours=True),
        settings_body(1, transfer_hours=721),
    ):
        failure = client.put(SETTINGS, headers=who["owner"], json=data)
        assert failure.status_code == 422 and INSTRUCTION not in failure.text
    assert client.get(SETTINGS, headers=who["owner"]).json()["version"] == 1
    assert client.put(SETTINGS, headers=who["owner"], json=settings_body(1)).json()["version"] == 2
    assert client.put(SETTINGS, headers=who["owner"], json=settings_body(1)).status_code == 409
    assert client.put(SETTINGS, headers=who["owner"], json=settings_body(2)).json()["version"] == 2
    preview = options(client, secret)
    assert preview.json() == {"version": 2, "methods": [
        {"method": "on_receipt", "reserve_hours": 24}, {"method": "bank_transfer", "reserve_hours": 72},
    ]}
    assert preview.headers["Cache-Control"] == "private, no-store"
    assert INSTRUCTION not in preview.text


def test_snapshot_survives_settings_change_and_stays_private(manual_checkout):
    client, secret, who, offer, _ = manual_checkout
    body = transfer_order(client, secret, who, offer)
    guest = {"X-Guest-Order-Session": token_urlsafe(32)}
    response = submit(client, secret, body, guest)
    assert response.status_code == 201
    order_id = body["id"]
    snapshot = response.json()["manual_payment"]
    assert snapshot["instructions"] == INSTRUCTION
    assert datetime.fromisoformat(snapshot["reserve_until"]) - datetime.fromisoformat(response.json()["created_at"]) == timedelta(hours=72)
    assert client.put(SETTINGS, headers=who["owner"], json=settings_body(2, instructions="New fixture")).status_code == 200
    assert submit(client, secret, body, guest).json() == response.json()
    assert submit(client, secret, {**body, "payment_method": "on_receipt"}, guest).status_code == 409
    stale = submit(client, secret, {**body, "id": f"web-{uuid4().hex}"}, guest)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "manual_payment_settings_changed"
    old_client = submit(client, secret, attempt(offer), guest)
    assert old_client.status_code == 409

    url = f"/internal/on-prem/orders/{order_id}/manual-payment"
    authenticated = {"X-1sell-Checkout-Secret": secret}
    assert client.get(url, headers={**authenticated, **guest}).json()["manual_payment"] == snapshot
    assert client.get(url, headers={**authenticated, "X-Guest-Order-Session": token_urlsafe(32)}).status_code == 404
    assert client.get(url, headers={**authenticated, **who["stranger"]}).status_code == 404
    assert INSTRUCTION not in receipt(client, who["seller"], order_id).text
    assert INSTRUCTION not in client.get(f"{ORDERS}/{order_id}", headers=who["buyer"]).text


def test_confirm_transfer_preserves_expired_hold_and_never_charges_or_consumes_early(manual_checkout):
    client, secret, who, offer, actor = manual_checkout
    body = transfer_order(client, secret, who, offer)
    order_id = body["id"]
    assert submit(client, secret, body, who["buyer"]).status_code == 201
    eligibility = f"{SELLER}/orders/packing-eligibility"
    fulfillment = f"{SELLER}/orders/{order_id}/fulfillment"
    assert client.get(eligibility, params={"order_id": order_id}, headers=who["seller"]).status_code == 404
    assert client.patch(fulfillment, json={"status": "packed"}, headers=who["seller"]).status_code == 409
    staff_view = receipt(client, who["seller"], order_id).json()
    owner_view = receipt(client, who["owner"], order_id).json()
    assert staff_view["can_confirm"] is False and staff_view["capabilities"] == {"orders.manual_payment.confirm": False}
    assert owner_view["can_confirm"] is True and owner_view["capabilities"] == {"orders.manual_payment.confirm": True}
    assert confirm(client, who["seller"], order_id).status_code == 403
    assert confirm(client, who["buyer"], order_id).status_code == 403
    assert confirm(client, who["owner"], order_id, amount="19.98").status_code == 409
    assert confirm(client, who["owner"], order_id, currency="USD").status_code == 409
    accepted = confirm(client, who["owner"], order_id)
    assert accepted.status_code == 200 and accepted.json()["manual_payment"]["status"] == "confirmed"
    assert confirm(client, who["owner"], order_id).json() == accepted.json()
    assert confirm(client, who["owner"], order_id, key="second-key").status_code == 409
    with session_scope(tenant_id="default") as session:
        paid = session.execute(text("""
            SELECT actor_user_id, amount, currency FROM on_prem_manual_payment_confirmations WHERE order_id=:id
        """), {"id": order_id}).one()
        assert paid.actor_user_id == actor and str(paid.amount) == "19.99" and paid.currency == "RUB"
    expire(order_id)
    cleanup_agent_stock_once()
    assert state(order_id, offer) == ("new", "held", 1, 0)
    repeat = submit(client, secret, body, who["buyer"]).json()
    assert repeat["status"] == "new" and repeat["manual_payment"]["reservation_state"] == "active"
    assert repeat["manual_payment"]["reserve_until"] == accepted.json()["manual_payment"]["reserve_until"]
    assert client.post(f"{ORDERS}/{order_id}/cancel", headers=who["buyer"]).status_code == 409
    assert client.get(eligibility, params={"order_id": order_id}, headers=who["seller"]).json() == {
        "can_pack": True, "expires_at": None,
    }
    for _ in range(2):
        assert client.patch(fulfillment, json={"status": "packed"}, headers=who["seller"]).status_code == 200
    assert state(order_id, offer) == ("packed", "consumed", 0, 0)


@pytest.mark.parametrize("bank_transfer", [False, True])
def test_payment_can_be_confirmed_after_delivery_without_second_consumption(manual_checkout, bank_transfer):
    client, secret, who, offer, _ = manual_checkout
    body = transfer_order(client, secret, who, offer, require_confirmation=False) if bank_transfer else attempt(offer)
    assert submit(client, secret, body, who["buyer"]).status_code == 201
    order_id = body["id"]
    for status in ("packed", "shipped", "delivered"):
        assert client.patch(f"{SELLER}/orders/{order_id}/fulfillment", json={"status": status},
                            headers=who["seller"]).status_code == 200
    assert receipt(client, who["owner"], order_id).json()["manual_payment"]["status"] == "pending"
    expire(order_id)
    assert confirm(client, who["owner"], order_id).status_code == 200
    assert state(order_id, offer) == ("delivered", "consumed", 0, 0)


def test_cancellation_and_confirmation_serialize_and_missing_settings_fail_closed(manual_checkout):
    client, secret, who, offer, _ = manual_checkout
    body = attempt(offer)
    assert submit(client, secret, body, who["buyer"]).status_code == 201
    order_id = body["id"]
    with session_scope(tenant_id="default") as session:
        session.execute(text("DELETE FROM on_prem_manual_payment_settings WHERE tenant_id='default'"))
    assert options(client, secret).status_code == 503
    assert submit(client, secret, attempt(offer), who["buyer"]).status_code == 503
    assert submit(client, secret, body, who["buyer"]).status_code == 201

    gate = Barrier(2)

    def cancel():
        gate.wait(timeout=5)
        return client.post(f"{ORDERS}/{order_id}/cancel", headers=who["buyer"])

    def verify():
        gate.wait(timeout=5)
        return confirm(client, who["owner"], order_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancellation, confirmation = pool.submit(cancel), pool.submit(verify)
        cancelled, confirmed = cancellation.result(timeout=15), confirmation.result(timeout=15)
    assert sorted((cancelled.status_code, confirmed.status_code)) == [200, 409]
    expire(order_id)
    cleanup_agent_stock_once()
    outcome = ("new", "held", 1, 0) if confirmed.status_code == 200 else ("cancelled", "released", 1, 0)
    assert state(order_id, offer) == outcome
