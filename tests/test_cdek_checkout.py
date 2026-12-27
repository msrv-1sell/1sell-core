"""Storefront -> actual Core payment verification -> merchant shipment, synthetic HTTP only."""

# ruff: noqa: F401, F811 -- pytest fixtures imported from the existing checkout suites
import json

import httpx
import pytest
from sqlalchemy import text
from test_agent_checkout import checkout
from test_cdek_shipments import PDF, PHONE, PRIVATE, CdekClient, Simulator
from test_checkout_providers import (
    PROVIDERS,
    REFUNDS,
    carrier,
    carrier_order,
    checkout_sellers,
    request_quote,
)
from test_saas_order_checkout import ORDERS, storefront
from test_seller_checkout_providers import (
    draft_cdek,
    draft_yk,
    endpoint,
    management,
    versioned_yookassa,
)
from test_storefront_order_payment import GUEST_SESSION

from src.core.db import session_scope
from src.core.services.checkout_legacy_ports import legacy_port

pytestmark = pytest.mark.skipif(
    not hasattr(CdekClient, "create_shipment"), reason="CDEK 0.2.0 required"
)


@pytest.fixture
def dispatch(management, monkeypatch):
    (_client, shop, _offer, _host, _, _, _, _), _sellers = management
    remote = Simulator()
    transports = []

    def network(request):
        if request.url.path == "/v2/calculator/tariff":
            assert json.loads(request.content)["packages"][0]["weight"] == 500
            return httpx.Response(
                200, json={"currency": "RUB", "total_sum": 345.50, "period_min": 1, "period_max": 2}
            )
        if request.url.path == "/v2/deliverypoints":
            return httpx.Response(
                200,
                json=[
                    {
                        "type": "PVZ",
                        "is_handout": True,
                        "code": "MSK1",
                        "location": {"city_code": 44, "address": "Synthetic PVZ"},
                    }
                ],
            )
        return remote(request)

    port = legacy_port("shipping").adapter
    make_client = type(port).make_client

    def mock_client(adapter, settings, credentials, **kwargs):
        account = credentials["client_id"] if isinstance(credentials, dict) else credentials.client_id.get_secret_value()
        transports.append(account)
        return make_client(adapter, settings, credentials, **kwargs, transport=httpx.MockTransport(network))

    monkeypatch.setattr(type(port), "make_client", mock_client)
    yield (*management, remote, transports)
    with session_scope(tenant_id=shop) as s:
        s.execute(text("DELETE FROM cdek_shipments WHERE tenant_id=:shop"), {"shop": shop})


def configure(dispatch, rate):
    (client, shop, offer, host, *_, terms), sellers, _remote, _transports = dispatch
    options = (
        {"shipment_point": "TEST1"} if rate in {136, 137} else {"origin_address": "PRIVATEORIGIN"}
    )
    body = draft_cdek(offer, tariff_code=rate, **options)
    setup = client.put(endpoint(shop, "cdek"), headers=sellers["owner"], json=body)
    assert setup.status_code == 200, setup.text
    mode = "door" if rate in {137, 139} else "pickup_point"
    discover = client.get(PROVIDERS, headers=host)
    assert discover.json()["shipping"][0]["delivery_mode"] == mode
    assert "PRIVATEORIGIN" not in discover.text
    quote = request_quote(client, host, offer)
    assert quote.status_code == 200, quote.text
    assert quote.json()["delivery_mode"] == mode
    assert bool(quote.json()["points"]) == (mode == "pickup_point")
    data = carrier_order(
        offer, quote.json()["quote_id"], terms, recipient_name=PRIVATE, recipient_phone=PHONE
    )
    if mode == "door":
        del data["pickup_point_code"]
        data["recipient_address"] = "PRIVATEDEST"
    return data, setup.json()["version"]


@pytest.mark.parametrize("rate", [136, 137, 138, 139])
def test_paid_order_to_label_and_independent_refund(dispatch, versioned_yookassa, rate, caplog):
    (
        (client, shop, offer, host, _foreign, integration, _buyer, _terms),
        sellers,
        remote,
        transports,
    ) = dispatch
    _, payments, _refunds, _ = versioned_yookassa
    staff = sellers["staff"]
    owner = sellers["owner"]
    check = client.put(endpoint(shop, "yookassa"), headers=owner, json=draft_yk())
    assert check.status_code == 200, check.text
    data, version = configure(dispatch, rate)
    headers = {**host, "Idempotency-Key": "dispatch-one"}
    created = client.post(ORDERS, headers=headers, json=data)
    assert created.status_code == 201, created.text
    order = created.json()["id"]
    guest = {**host, GUEST_SESSION: created.headers[GUEST_SESSION]}
    repeat = client.post(ORDERS, headers={**headers, **guest}, json=data)
    assert repeat.status_code == 201 and repeat.json() == {**created.json(), "guest_email": None}
    assert (
        client.post(
            ORDERS, headers={**headers, **guest}, json={**data, "recipient_name": "Other"}
        ).status_code
        == 409
    )
    params = {"order_id": order}
    path = f"/api/v1/seller/shops/{shop}/orders"
    target = path + "/shipment"
    assert client.post(target, headers=staff, params=params).status_code == 409
    assert not remote.calls
    payment = f"{ORDERS}/{order}/checkout/payment"
    started = client.post(payment, headers=guest)
    assert started.status_code == 200 and started.json()["payment_status"] == "requires_action", (
        started.text
    )
    payment_id = started.json()["payment_id"]
    assert client.post(target, headers=staff, params=params).status_code == 409
    record = payments["verified-payment-1"]
    assert record["body"]["amount"]["value"] == "1596.00"
    assert [line["amount"]["value"] for line in record["body"]["receipt"]["items"]] == [
        "1250.50",
        "345.50",
    ]
    record["response"].update(status="succeeded", receipt_registration="succeeded")
    paid = client.get(payment, headers=guest)
    assert paid.json()["payment_status"] == "succeeded", paid.text
    assert not remote.calls
    remote.lost = remote.invisible = True
    launched = client.post(target, headers=staff, params=params)
    assert launched.status_code == 200, launched.text
    assert launched.json()["status"] == "UNKNOWN"
    assert client.post(target, headers=staff, params=params).json() == launched.json()
    assert remote.calls.count(("POST", "/v2/orders")) == 1
    assert remote.last_body["recipient"] == {"name": PRIVATE, "phones": [{"number": PHONE}]}
    if rate in {137, 139}:
        assert remote.last_body["to_location"] == {"code": 44, "address": "PRIVATEDEST"}
    else:
        assert remote.last_body["delivery_point"] == "MSK1"
    if rate in {138, 139}:
        assert remote.last_body["from_location"]["address"] == "PRIVATEORIGIN"
    with session_scope(tenant_id=shop) as s:
        shipping = s.scalar(
            text("SELECT shipping FROM order_deliveries WHERE order_id=:order"), {"order": order}
        )
        assert isinstance(shipping["dispatch"], str)
        snapshot = (
            s.execute(text("SELECT * FROM cdek_shipments WHERE order_id=:order"), {"order": order})
            .mappings()
            .one()
        )
        assert str(snapshot["profile_version"]) == version
    other = draft_cdek(offer, version, shipment_point="ALT")
    other["credentials"] = {**other["credentials"], "client_id": "changed"}
    rotated = client.put(endpoint(shop, "cdek"), headers=owner, json=other)
    assert rotated.status_code == 200, rotated.text
    disabled = client.post(
        endpoint(shop, "cdek") + "/disable",
        headers=owner,
        json={"expected_version": rotated.json()["version"]},
    )
    assert disabled.status_code == 200
    remote.invisible = False
    synced = client.post(target + "/sync", headers=staff, params=params)
    assert synced.status_code == 200 and synced.json()["status"] == "CREATED", synced.text
    assert transports[-1] == "test-cdek-client-id"
    assert client.post(target + "/label", headers=staff, params=params).status_code == 202
    label = client.get(target + "/label", headers=staff, params=params)
    assert label.status_code == 200 and label.content == PDF
    assert "no-store" in label.headers["cache-control"]
    refund = client.post(
        REFUNDS,
        headers={**integration, "Idempotency-Key": "refund-one"},
        json={"payment_id": payment_id, "amount": "1596.00"},
    )
    assert refund.status_code == 201 and refund.json()["status"] == "pending", refund.text
    assert client.get(target, headers=staff, params=params).json()["refund_review_required"]
    assert not any(m == "DELETE" for m, _ in remote.calls)
    assert (
        client.post(target + "/cancel", headers=staff, params=params).json()["status"]
        == "CANCEL_PENDING"
    )
    remote.status = "REMOVED"
    final = client.post(target + "/sync", headers=staff, params=params)
    assert final.json()["status"] == "REMOVED" and not final.json()["refund_review_required"]
    detail = client.get(path + "/detail", headers=staff, params=params)
    listing = client.get(path, headers=staff)
    assert detail.status_code == listing.status_code == 200
    for secret in (PRIVATE, PHONE, "PRIVATEORIGIN", "PRIVATEDEST"):
        assert secret not in (
            created.text
            + repeat.text
            + detail.text
            + listing.text
            + synced.text
            + final.text
            + repr(snapshot)
            + repr(shipping)
            + caplog.text
        )


@pytest.mark.parametrize("rate", [136, 139])
def test_invalid_recipient_and_mixed_route(dispatch, rate):
    (client, _, _, host, *_), _, _, _ = dispatch
    data, _ = configure(dispatch, rate)
    for patch in (
        {"recipient_name": " "},
        {"recipient_phone": "bad"},
        {"recipient_name": PRIVATE * 40},
        {"recipient_address": "private"} if rate == 136 else {"pickup_point_code": "MSK1"},
    ):
        response = client.post(ORDERS, headers=host, json={**data, **patch})
        assert response.status_code == 422
        assert PRIVATE not in response.text and PHONE not in response.text
    without = {k: v for k, v in data.items() if not k.startswith("recipient_")}
    assert client.post(ORDERS, headers=host, json=without).status_code == 422


@pytest.mark.parametrize("scenario", ["create", "refund_first", "corrupt_snapshot"])
def test_account_checkout_without_guest_phone(dispatch, versioned_yookassa, scenario):
    (client, shop, _, host, _, integration, buyer, _), sellers, remote, _ = dispatch
    _, payments, _, _ = versioned_yookassa
    config = draft_yk()
    del config["settings"]["receipt"]
    assert (
        client.put(endpoint(shop, "yookassa"), headers=sellers["owner"], json=config).status_code
        == 200
    )
    data, _ = configure(dispatch, 139)
    del data["guest_email"]
    headers = {**host, "Authorization": f"Bearer {buyer}"}
    created = client.post(ORDERS, headers=headers, json=data)
    assert created.status_code == 201
    order = created.json()["id"]
    path = f"{ORDERS}/{order}"
    account = client.get(path, headers=headers)
    assert account.status_code == 200
    for private in (PRIVATE, PHONE, "PRIVATEORIGIN", "PRIVATEDEST", "dispatch"):
        assert private not in account.text + created.text
    with session_scope(tenant_id=shop) as session:
        assert (
            session.execute(
                text("SELECT guest_phone FROM orders WHERE id=:id"), {"id": order}
            ).scalar_one()
            is None
        )
    payment = path + "/checkout/payment"
    started = client.post(payment, headers=headers)
    assert started.status_code == 200
    payments["verified-payment-1"]["response"].update(status="succeeded")
    assert client.get(payment, headers=headers).json()["payment_status"] == "succeeded"
    if scenario == "refund_first":
        refund = client.post(
            REFUNDS,
            headers={**integration, "Idempotency-Key": "refund-before-dispatch"},
            json={"payment_id": started.json()["payment_id"], "amount": "1596.00"},
        )
        assert refund.status_code == 201 and refund.json()["status"] == "pending"
    if scenario == "corrupt_snapshot":
        with session_scope(tenant_id=shop) as session:
            session.execute(
                text("""UPDATE order_deliveries SET shipping=jsonb_set(shipping,'{city_code}','45'::jsonb)
                                  WHERE order_id=:id"""),
                {"id": order},
            )
    result = client.post(
        f"/api/v1/seller/shops/{shop}/orders/shipment",
        headers=sellers["staff"],
        params={"order_id": order},
    )
    if scenario == "create":
        assert result.status_code == 200
        assert remote.last_body["recipient"]["phones"] == [{"number": PHONE}]
    else:
        assert result.status_code == 409 and not remote.calls


def test_private_dispatch_cannot_be_transplanted():
    from src.core.services.cdek_dispatch import seal, unseal

    key = b"synthetic"
    shipping = {"fee": "345.50"}
    dispatch = {"recipient_phone": PHONE}
    shipping["dispatch"] = seal(key, "shop", "order", shipping, dispatch)
    assert unseal(key, "shop", "order", shipping) == dispatch
    assert unseal(key, "other", "order", shipping) is None
    assert unseal(key, "shop", "other", shipping) is None
    assert unseal(b"other", "shop", "order", shipping) is None
