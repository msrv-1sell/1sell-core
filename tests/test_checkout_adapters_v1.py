"""Independent installed adapters through real HTTP entry points and PostgreSQL."""

from base64 import urlsafe_b64encode
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from importlib.metadata import distribution
import json
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from sqlalchemy import text

from src.core.db import session_scope
from src.core.repositories.access_tokens import AccessTokensRepository
from test_agent_checkout import checkout  # noqa: F401
from test_checkout_providers import publish
from test_sale_terms_acceptance import configured_sale
from test_payment_reconciliation import runtime_role  # noqa: F401
from test_saas_order_checkout import ORDERS, storefront  # noqa: F401

FRONT = "/internal/v1/storefront/checkout-adapters"


def seller(shop):
    return f"/internal/v1/seller/shops/{shop}/checkout-adapters"


@pytest.fixture
def isolated(storefront, monkeypatch):  # noqa: F811
    _, shop, offer, *_ = storefront
    other = f"other-{shop}"
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1", "1")
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_CURRENCY_SCALES", '{"EUR":2,"JPY":0}')
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_INSTALLED", "payment:fixture-pay@1.0.0,payment:fixture-pay@1.0.1,shipping:fixture-ship@1.0.0")
    monkeypatch.setenv("CHECKOUT_ADAPTERS_V1_SHOPS", json.dumps({tenant: ["shipping:fixture-ship", "payment:fixture-pay"]
                                                              for tenant in (shop, other)}))
    monkeypatch.setenv("CHECKOUT_PROVIDER_ENCRYPTION_KEY", urlsafe_b64encode(bytes(range(32))).decode())
    terms = publish(shop, configured_sale())
    publish(other, configured_sale())
    credentials = {}
    user_ids = {}
    for tenant in (shop, other):
        with session_scope(tenant_id=tenant) as session:
            if tenant == shop:
                session.execute(text("UPDATE stocks SET qty=8 WHERE offer_id=:offer"), {"offer": offer})
            owner = session.scalar(text("INSERT INTO users (email,is_confirmed) VALUES (:email,true) RETURNING id"),
                                   {"email": f"{tenant}-checkout-fixture@example.test"})
            value = token_urlsafe(32)
            AccessTokensRepository(session).create(owner, value, datetime.now(timezone.utc) + timedelta(minutes=5))
            session.execute(text("INSERT INTO seller_memberships (tenant_id,user_id,role) VALUES (:tenant,:owner,'owner')"),
                            {"tenant":tenant,"owner":owner})
            credentials[tenant] = {"Authorization":f"Bearer {value}"}
            user_ids[tenant] = owner
    client = storefront[0]
    path = seller(shop) + "/logistics"
    metrics = {"length_mm":50,"width_mm":50,"height_mm":10,"weight_g":50}
    metrics_response=client.put(f"{path}/offers/{offer}",headers=credentials[shop],json=metrics)
    assert metrics_response.status_code==200,metrics_response.text
    size = {"length_mm":50,"width_mm":50,"height_mm":20}
    response = client.put(path+"/packaging",headers=credentials[shop],json={"expected_version":None,
                          "origin":"Berlin warehouse","warehouse_id":"main","inner":size,"outer":size,
                          "tare_g":10,"max_gross_g":200})
    assert response.status_code==200,response.text
    try:
        yield storefront, terms, credentials
    finally:
        for tenant in (shop, other):
            with session_scope(tenant_id=tenant) as session:
                for name in ("checkout_adapter_receipt_events", "checkout_adapter_refunds", "checkout_adapter_operations",
                             "checkout_adapter_quotes", "checkout_adapter_profiles", "checkout_packaging_rules"):
                    session.execute(text(f"DELETE FROM {name} WHERE tenant_id=:tenant"), {"tenant":tenant})
                session.execute(text("DELETE FROM users WHERE id=:uid"), {"uid":user_ids[tenant]})


def profile(kind, name, version=None, *, currency="EUR", adapter_version="1.0.0"):
    return {"expected_version":version,"kind":kind,"adapter_id":"fixture-pay" if kind=="payment" else "fixture-ship",
            "adapter_version":adapter_version,"country":"DE","currency":currency,"settings":{"account":name},
            "secrets":{"credential":"synthetic-private-key-27"}}


def put(client, tenant, auth, identity, body):
    reply = client.put(f"{seller(tenant)}/{identity}", headers=auth, json=body)
    assert reply.status_code == 200, reply.text
    assert "synthetic-private-key-27" not in reply.text and reply.headers["Cache-Control"] in {"no-store", "private, no-store"}
    return reply.json()["version"]


def test_installed_payment_and_shipping_preserve_history_after_lost_reply(isolated, monkeypatch):
    import fixture_pay
    import fixture_pay_v2
    import fixture_ship

    assert distribution("fixture-pay").version == distribution("fixture-ship").version == "1.0.0"
    assert distribution("fixture-pay-v2").version == "1.0.1"
    fixture_pay.calls.clear()
    fixture_pay_v2.calls.clear()
    fixture_ship.calls.clear()
    (client, shop, offer, host, foreign, *_), terms, owners = isolated
    other = f"other-{shop}"
    pay, pay_alt, ship, foreign_pay = (str(uuid4()) for _ in range(4))
    pv = put(client, shop, owners[shop], pay, profile("payment", "main"))
    alternate_version=put(client, shop, owners[shop], pay_alt, profile("payment", "second"))
    sv = put(client, shop, owners[shop], ship, profile("shipping", "warehouse"))
    put(client, other, owners[other], foreign_pay, profile("payment", "foreign"))
    leaked = client.post(f"{seller(shop)}/{pay}/check", headers=owners[shop], json={**profile("payment", "invalid"),
                         "secrets":{"credential":["synthetic-private-key-27"]}})
    assert leaked.status_code == 422 and "synthetic-private-key-27" not in leaked.text
    assert client.get(seller(shop), headers=owners[other]).status_code == 403
    snapshot = client.get(seller(shop), headers=owners[shop]).json()
    assert {row["adapter_id"] for row in snapshot["adapters"]} == {"fixture-pay","fixture-ship"}
    assert {row["profile_id"] for row in client.get(FRONT,headers=host).json()["choices"]} == {pay,pay_alt,ship}
    assert {row["profile_id"] for row in client.get(FRONT,headers=foreign).json()["choices"]} == {foreign_pay}
    assert "/internal/v1/storefront/checkout-adapters" not in client.get("/openapi.json").json()["paths"]
    quote_body={"profile_id":ship,"profile_version":sv,"method_id":"collect","destination":"Berlin","items":[{"offer_id":offer,"qty":1}]}
    quoted=client.post(FRONT+"/shipping/quotes", headers=host, json=quote_body)
    assert quoted.status_code == 200, quoted.text
    quote = quoted.json()
    assert quote["currency"] == "EUR" and quote["amount"] == "7.50" and "quote_ref" not in quote
    chosen={"items":[{"offer_id":offer,"qty":1,"price":0.01}],"guest_email":"fixture@example.test","total":0.01,
            "fulfillment_method":"carrier","shipping_quote_id":quote["quote_id"],"pickup_point_code":"P1",
            "recipient_name":"Fixture Recipient","recipient_phone":"+491234567890","sale_terms_acceptance":{"version":terms}}
    assert client.post(ORDERS, headers=foreign, json=chosen).status_code in {409,422}
    bought=client.post(ORDERS, headers={**host,"Idempotency-Key":"neutral-checkout"},json=chosen)
    assert bought.status_code == 201,bought.text
    assert bought.json()["total"] == 27.49 and bought.json()["currency"] == "EUR"
    order=bought.json()["id"]
    target=f"{FRONT}/orders/{order}/payment"
    shipment=f"{seller(shop)}/orders/{order}/shipment"
    guest={**host,"X-Guest-Order-Session":bought.headers["X-Guest-Order-Session"]}
    selection={"profile_id":pay,"profile_version":pv,"method_id":"card"}
    assert client.post(target,headers=host,json=selection).status_code == 401
    assert client.post(target,headers={**guest,**foreign},json=selection).status_code == 404
    assert client.post(shipment,headers=owners[shop]).status_code == 409
    first=client.post(target,headers=guest,json=selection)
    assert first.status_code == 200 and first.json()["status"] == "unknown",first.text
    assert client.get(target,headers=guest).json() == {**first.json(), "refunds": [], "refund_summary":{
        "currency":"EUR", "refunded_amount":"0.00", "pending_amount":"0.00"}}
    assert len(fixture_pay.calls) == 1
    assert client.post(target,headers=guest,json={"profile_id":pay_alt,"profile_version":alternate_version,"method_id":"card"}).status_code == 409
    second_version=put(client,shop,owners[shop],pay,profile("payment","next",pv,adapter_version="1.0.1"))
    disabled=client.post(f"{seller(shop)}/{pay}/disable",headers=owners[shop],json={"expected_version":second_version})
    assert disabled.status_code == 200
    with monkeypatch.context() as control:
        control.setenv("CHECKOUT_ADAPTERS_V1_INSTALLED", "payment:fixture-pay@1.0.1,shipping:fixture-ship@1.0.0")
        missing_pin=client.post(target,headers=guest,json=selection)
        assert missing_pin.status_code==503 and missing_pin.json()["error"]["code"]=="checkout_adapter_unavailable"
        assert fixture_pay_v2.calls==[]
    paid=client.post(target,headers=guest,json=selection)
    assert paid.status_code == 200 and paid.json()["status"] == "succeeded",paid.text
    assert paid.json()["operation_id"] == first.json()["operation_id"] and paid.json()["profile_version"] == pv
    old=client.get(f"{ORDERS}/{order}/checkout/payment",headers=guest)
    assert old.status_code == 200 and old.json()["payment_status"] == "succeeded",old.text
    assert client.post(target,headers=guest,json=selection).json() == paid.json()
    assert [(row[0], row[2:]) for row in fixture_pay.calls] == [("start",(pv,"main")),("lookup",(pv,"main"))]
    assert fixture_pay_v2.calls==[]
    assert client.post(f"{seller(shop)}/{ship}/disable",headers=owners[shop],json={"expected_version":sv}).status_code == 200
    started=client.post(shipment,headers=owners[shop])
    assert started.status_code == 200 and started.json()["status"] == "unknown",started.text
    assert client.get(shipment,headers=owners[shop]).json() == started.json()
    assert client.post(FRONT+"/shipping/quotes",headers=host,json=quote_body).status_code == 503
    recovered=client.post(shipment,headers=owners[shop])
    assert recovered.status_code == 200 and recovered.json()["status"] == "created",recovered.text
    assert recovered.json()["operation_id"] == started.json()["operation_id"] and recovered.json()["profile_version"] == sv
    assert recovered.json()["tracking_number"] == "tracking-fixture"
    assert [row[0] for row in fixture_ship.calls] == ["quote","start","lookup"]
    assert all("Fixture Recipient" not in response.text for response in (started,recovered))
    with session_scope(tenant_id=shop) as session:
        attrs={"tenant":shop,"order":order}
        assert session.execute(text("SELECT status,total FROM orders WHERE tenant_id=:tenant AND id=:order"),attrs).one() == ("paid",Decimal("27.49"))
        assert session.execute(text("SELECT state FROM agent_stock_reservations WHERE tenant_id=:tenant AND order_id=:order"),attrs).scalar_one() == "consumed"
        assert session.execute(text("SELECT count(*) FROM checkout_adapter_operations WHERE tenant_id=:tenant AND order_id=:order"),attrs).scalar_one() == 2
        assert session.execute(text("SELECT count(*) FROM payments WHERE tenant_id=:tenant AND order_id=:order"),attrs).scalar_one() == 1


def test_stale_cross_shop_and_expired_choices_leave_stock_unreserved(isolated):
    (client, shop, offer, host, foreign, *_), terms, owners = isolated
    identity = str(uuid4())
    old_version = put(client, shop, owners[shop], identity, profile("shipping", "warehouse"))
    data = {"profile_id":identity,"profile_version":old_version,"method_id":"collect","destination":"Berlin",
            "items":[{"offer_id":offer,"qty":1}]}
    target = FRONT + "/shipping/quotes"
    old_quote = client.post(target, headers=host, json=data).json()["quote_id"]
    assert client.post(target,headers=foreign,json=data).status_code == 503
    current_version = put(client, shop, owners[shop], identity, profile("shipping", "next",old_version))
    assert client.post(target,headers=host,json=data).status_code == 409
    current_quote = client.post(target,headers=host,json={**data,"profile_version":current_version}).json()["quote_id"]
    with session_scope(tenant_id=shop) as session:
        session.execute(text("UPDATE checkout_adapter_quotes SET expires_at=now()-interval '1 second' WHERE id=:id"),
                        {"id":current_quote.removeprefix("v1a_")})
    selected = {"items":[{"offer_id":offer,"qty":1}],"fulfillment_method":"carrier","pickup_point_code":"P1",
                "guest_email":"fixture@example.test","recipient_name":"Fixture","recipient_phone":"+491234567890",
                "sale_terms_acceptance":{"version":terms}}
    for key in (old_quote,current_quote):
        reply=client.post(ORDERS,headers=host,json={**selected,"shipping_quote_id":key})
        assert reply.status_code == 409, reply.text
    with session_scope(tenant_id=shop) as session:
        for table in ("orders","payments","agent_stock_reservations","checkout_adapter_operations"):
            assert session.scalar(text(f"SELECT count(*) FROM {table} WHERE tenant_id=:tenant"),{"tenant":shop}) == 0


def test_concurrent_checkout_lookup_uses_the_same_durable_operation(isolated, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from fixture_pay import Payment, calls

    (client, shop, offer, host, *_), terms, owners = isolated
    identity = str(uuid4())
    version = put(client, shop, owners[shop], identity, profile("payment", "main"))
    bought = client.post(ORDERS, headers=host, json={"items":[{"offer_id":offer,"qty":1}],
                         "fulfillment_method":"pickup","sale_terms_acceptance":{"version":terms}})
    assert bought.status_code == 201,bought.text
    path=f"{FRONT}/orders/{bought.json()['id']}/payment"
    guest={**host,"X-Guest-Order-Session":bought.headers["X-Guest-Order-Session"]}
    selection={"profile_id":identity,"profile_version":version,"method_id":"card"}
    entered, finish = Event(), Event()
    initial = Payment.start_payment
    calls.clear()

    def slow_start(self, context, request):
        entered.set()
        assert finish.wait(5)
        return initial(self, context, request)

    monkeypatch.setattr(Payment,"start_payment",slow_start)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task=pool.submit(client.post,path,headers=guest,json=selection)
        try:
            assert entered.wait(5)
            simultaneous=client.post(path,headers=guest,json=selection)
            assert simultaneous.status_code==200 and simultaneous.json()["status"]=="unknown",simultaneous.text
        finally:
            finish.set()
        original=task.result(timeout=6)
    paid=client.post(path,headers=guest,json=selection)
    assert paid.status_code==200 and paid.json()["status"]=="succeeded",paid.text
    assert {row.json()["operation_id"] for row in (original,simultaneous,paid)} == {paid.json()["operation_id"]}
    assert [row[0] for row in calls]==["lookup","start","lookup"]


def test_two_parcels_two_shipments_and_itemized_refunds(isolated, monkeypatch, runtime_role):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from fixture_pay import Payment, refund_calls
    from fixture_ship import calls as shipment_calls

    (client, shop, offer, host, foreign, integration, _), terms, owners = isolated
    other_offer = offer.replace("offer-", "alt-", 1)
    source = offer.removeprefix("offer-")
    with session_scope(tenant_id=shop) as session:
        assert session.execute(text("SELECT rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user")).one()==(False,False)
        session.execute(text("UPDATE prices SET currency='EUR',amount=11.00 WHERE offer_id=:offer"), {"offer":other_offer})
    pay, ship = (str(uuid4()) for _ in range(2))
    pv=put(client,shop,owners[shop],pay,profile("payment","main"))
    sv=put(client,shop,owners[shop],ship,profile("shipping","main"))
    data={"profile_id":ship,"profile_version":sv,"method_id":"collect","destination":"Berlin",
          "items":[{"offer_id":offer,"qty":2},{"offer_id":other_offer,"qty":1}]}
    target=FRONT+"/shipping/quotes"
    missing=client.post(target,headers=host,json=data)
    assert missing.status_code == 503 and missing.json()["error"]["code"]=="shipping_logistics_unavailable",missing.text
    imported=client.post("/api/v1/offers:batch",headers={**integration,"Idempotency-Key":"neutral-measure"},json=[{
        "id":other_offer,"product_id":source,"sku":"sku-2","weight":0.050,
        "dimensions":{"length":5,"width":5,"height":1,"unit":"cm","weight_unit":"kg"},
    }])
    assert imported.status_code==200 and imported.json()["succeeded"]==1,imported.text
    quote=client.post(target,headers=host,json=data)
    assert quote.status_code==200,quote.text
    offer_quote=quote.json()
    assert (offer_quote["min_days"],offer_quote["max_days"],offer_quote["points"][0]["address"])==(3,5,"Test pickup in Berlin")
    first,second=offer_quote["parcels"]
    assert first["contents"]=={other_offer:1,offer:1} and first["gross_weight_g"]==110
    assert second["contents"]=={offer:1} and second["gross_weight_g"]==60
    assert all(parcel["volumetric_weight_g"]==50 for parcel in (first,second))
    body={"items":data["items"],"fulfillment_method":"carrier","shipping_quote_id":offer_quote["quote_id"],
          "pickup_point_code":"P1","recipient_name":"Fixture","recipient_phone":"+491234567890",
          "guest_email":"fixture@example.test","sale_terms_acceptance":{"version":terms}}
    metrics_path=f"{seller(shop)}/logistics/offers/{offer}"
    def dimensions(length):
        reply=client.put(metrics_path,headers=owners[shop],json={"length_mm":length,"width_mm":50,"height_mm":10,"weight_g":50})
        assert reply.status_code==200,reply.text
    dimensions(51)
    stale=client.post(ORDERS,headers=host,json=body)
    assert stale.status_code==409,stale.text
    exceeded=client.post(target,headers=host,json=data)
    assert exceeded.status_code==422 and exceeded.json()["error"]["code"]=="shipping_packaging_limit",exceeded.text
    dimensions(50)
    assert client.post(ORDERS,headers=host,json=body).status_code==409
    refreshed=client.post(target,headers=host,json=data)
    assert refreshed.status_code==200,refreshed.text
    bought=client.post(ORDERS,headers=host,json={**body,"shipping_quote_id":refreshed.json()["quote_id"]})
    assert bought.status_code==201 and bought.json()["total"]==58.98,bought.text
    order=bought.json()["id"]
    guest={**host,"X-Guest-Order-Session":bought.headers["X-Guest-Order-Session"]}
    payment=f"{FRONT}/orders/{order}/payment"
    method={"profile_id":pay,"profile_version":pv,"method_id":"card"}
    assert client.post(payment,headers=guest,json=method).json()["status"]=="unknown"
    verified=client.post(payment,headers=guest,json=method)
    assert verified.json()["status"]=="succeeded" and verified.json()["receipt_status"]=="succeeded",verified.text
    seller_order=f"{seller(shop)}/orders/{order}"
    assert client.post(seller_order+"/shipment",headers=owners[shop]).status_code==409
    shipment_calls.clear()
    for box in (first,second):
        path=seller_order+"/shipments/"+box["id"]
        start=client.post(path,headers=owners[shop])
        assert start.status_code==200 and start.json()["status"]=="unknown",start.text
        recovered=client.post(path,headers=owners[shop])
        assert recovered.status_code==200 and recovered.json()["status"]=="created",recovered.text
        assert recovered.json()["shipment_id"]==box["id"] and recovered.json()["operation_id"]==start.json()["operation_id"]
    assert [row[0] for row in shipment_calls]==["start","lookup","start","lookup"]
    buyer_path=f"{FRONT}/orders/{order}/shipments"
    assert len(client.get(buyer_path,headers=guest).json()["shipments"])==2
    assert client.get(buyer_path,headers={**guest,**foreign}).status_code==404

    refund_calls.clear()
    returns=seller_order+"/refunds"
    initial=client.get(returns,headers=owners[shop]).json()
    assert initial["remaining_amount"]=="58.98"
    primary=next(line["line_id"] for line in initial["available_lines"] if line["amount"]=="39.98")
    alternate=next(line["line_id"] for line in initial["available_lines"] if line["amount"]=="11.00")
    request1={"lines":[{"line_id":primary,"quantity":"1"},{"line_id":"delivery","quantity":"0.4"}]}
    request2={"lines":[{"line_id":alternate,"quantity":"1"},{"line_id":"delivery","quantity":"0.2"}]}
    def post(key, payload):
        return client.post(returns,headers={**owners[shop],"Idempotency-Key":key},json=payload)
    entered, finish=Event(), Event()
    original=Payment.start_refund
    def slow_refund(self, context, payload):
        if payload["amount"]=="23.19" and not refund_calls:
            entered.set()
            assert finish.wait(5)
        return original(self, context, payload)
    monkeypatch.setattr(Payment,"start_refund",slow_refund)
    with ThreadPoolExecutor(max_workers=1) as pool:
        delayed=pool.submit(post,"first",request1)
        try:
            assert entered.wait(5)
            conflict=post("cannot-over-allocate",{"lines":[{"line_id":primary,"quantity":"2"}]})
            assert conflict.status_code==409,conflict.text
            assert client.get(returns,headers=owners[shop]).json()["remaining_amount"]=="35.79"
        finally:
            finish.set()
        pending=delayed.result(timeout=6)
    assert pending.status_code==200 and pending.json()["status"]=="pending",pending.text
    assert post("first",request2).status_code==409
    partial=post("first",request1)
    assert partial.json()["status"]=="succeeded" and partial.json()["receipt_status"]=="pending",partial.text
    fiscal=post("first",request1)
    assert fiscal.json()["receipt_status"]=="succeeded" and fiscal.json()["refund_id"]==partial.json()["refund_id"]
    further=post("second",request2)
    assert further.json()["amount"]=="12.60" and post("second",request2).json()["status"]=="succeeded",further.text
    last=post("rest",{"full":True})
    assert last.json()["amount"]=="23.19" and post("rest",{"full":True}).json()["status"]=="succeeded",last.text
    assert post("another",{"full":True}).status_code==409
    final=client.get(returns,headers=owners[shop]).json()
    assert final["remaining_amount"]=="0.00" and {row["amount"] for row in final["refunds"]}=={"23.19","12.60"}
    assert len(final["refunds"])==3 and sum(row[0]=="start" for row in refund_calls)==3
    assert len(client.get(buyer_path,headers=guest).json()["shipments"])==2
    assert client.get(payment,headers=guest).json()["refund_summary"] == {
        "currency":"EUR","refunded_amount":"58.98","pending_amount":"0.00"}


@pytest.fixture
def currency_shop(isolated):
    (client, main_shop, _, main_host, host, *_), _, owners = isolated
    tenant = f"other-{main_shop}"
    identity = uuid4().hex
    with session_scope(tenant_id=tenant) as session:
        params = {"tenant":tenant,"id":identity}
        session.execute(text("INSERT INTO products(id,external_id,title,tenant_id) VALUES (:id,:id,'Test currency SKU',:tenant)"),params)
        session.execute(text("INSERT INTO offers(id,product_id,sku) VALUES (:id,:id,'yen-sku')"),params)
        session.execute(text("INSERT INTO stocks(offer_id,warehouse_id,qty) VALUES (:id,'main',4)"),params)
        session.execute(text("INSERT INTO prices(offer_id,price_type,amount,currency) VALUES (:id,'regular',1100,'JPY')"),params)
        terms = session.scalar(text("SELECT version FROM store_sale_terms WHERE tenant_id=:tenant"),params)
    try:
        yield client,tenant,identity,host,main_host,terms,owners
    finally:
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("DELETE FROM order_items WHERE tenant_id=:tenant"),params)
            for table, field in (("stocks","offer_id"),("prices","offer_id"),("offers","id"),("products","id")):
                session.execute(text(f"DELETE FROM {table} WHERE {field}=:id"),params)


def test_full_refund_in_currency_without_fractional_units(currency_shop):
    from fixture_pay_v2 import calls, refund_calls

    client,shop,offer,host,main_host,terms,owners = currency_shop
    calls.clear()
    refund_calls.clear()
    pay=str(uuid4())
    version=put(client,shop,owners[shop],pay,profile("payment","yen",currency="JPY",adapter_version="1.0.1"))
    bought=client.post(ORDERS,headers=host,json={"items":[{"offer_id":offer,"qty":1}],"fulfillment_method":"pickup",
                       "sale_terms_acceptance":{"version":terms}})
    assert bought.status_code==201 and bought.json()["currency"]=="JPY",bought.text
    guest={**host,"X-Guest-Order-Session":bought.headers["X-Guest-Order-Session"]}
    order=bought.json()["id"]
    target=f"{FRONT}/orders/{order}/payment"
    selected={"profile_id":pay,"profile_version":version,"method_id":"card"}
    assert client.post(target,headers={**guest,**main_host},json=selected).status_code==404
    assert client.post(target,headers=guest,json=selected).json()["status"]=="unknown"
    assert client.post(target,headers=guest,json=selected).json()["status"]=="succeeded"
    returns=f"{seller(shop)}/orders/{order}/refunds"
    args={"headers":{**owners[shop],"Idempotency-Key":"full-yen"},"json":{"full":True}}
    pending=client.post(returns,**args)
    assert pending.json()["status"]=="pending" and pending.json()["amount"]=="1100",pending.text
    complete=client.post(returns,**args)
    assert complete.json()["status"]=="succeeded" and complete.json()["currency"]=="JPY",complete.text
    assert complete.json()["refund_id"]==pending.json()["refund_id"]
    assert client.get(target,headers=guest).json()["refund_summary"]=={
        "currency":"JPY","refunded_amount":"1100","pending_amount":"0"}
    assert [(row[0], row[2:]) for row in refund_calls]==[("start",("1100","JPY")),("lookup",("1100","JPY"))]


def test_courier_quote_binds_exact_destination(isolated):
    (client,shop,offer,host,*_),terms,owners=isolated
    identity=str(uuid4())
    version=put(client,shop,owners[shop],identity,profile("shipping","main"))
    reply=client.post(FRONT+"/shipping/quotes",headers=host,json={"profile_id":identity,"profile_version":version,
                      "method_id":"courier","destination":"Berlin, Test 1","items":[{"offer_id":offer,"qty":1}]})
    assert reply.status_code==200 and reply.json()["delivery_mode"]=="door" and reply.json()["points"]==[],reply.text
    body={"items":[{"offer_id":offer,"qty":1}],"fulfillment_method":"carrier","shipping_quote_id":reply.json()["quote_id"],
          "guest_email":"fixture@example.test","recipient_name":"Fixture","recipient_phone":"+491234567890",
          "sale_terms_acceptance":{"version":terms}}
    assert client.post(ORDERS,headers=host,json={**body,"recipient_address":"Berlin, Test 2"}).status_code==409
    accepted=client.post(ORDERS,headers=host,json={**body,"recipient_address":"Berlin, Test 1"})
    assert accepted.status_code==201 and accepted.json()["total"]==28.74,accepted.text


@pytest.mark.parametrize("finish", ["succeeded", "expired", "host_removed"])
def test_pending_payment_keeps_verified_redirect_for_the_live_intent(isolated, monkeypatch, finish):
    from time import monotonic

    import fixture_pay

    from src.core.services import payment_reconciliation

    (client, tenant, offer, host, *_), terms, owners = isolated
    redirect = "https://pay.example.test/session"
    external_id = "verified-fixture-intent"
    change = {"status": "pending", "id": external_id}
    hosts = ["pay.example.test"]
    calls = []
    manifest = fixture_pay.Payment.manifest
    monkeypatch.setattr(fixture_pay.Payment, "manifest", lambda self: {**manifest(self), "redirect_hosts": hosts})

    def start(_self, _context, request):
        calls.append(("start", request["operation_id"]))
        return {"status": "pending", "external_id": external_id, "redirect_url": redirect,
                "amount": request["amount"], "currency": request["currency"]}

    def lookup(_self, _context, request):
        calls.append(("lookup", request["operation_id"]))
        return {"status": change["status"], "external_id": change["id"],
                "amount": request["amount"], "currency": request["currency"]}

    monkeypatch.setattr(fixture_pay.Payment, "start_payment", start)
    monkeypatch.setattr(fixture_pay.Payment, "lookup_payment", lookup)
    identity = str(uuid4())
    version = put(client, tenant, owners[tenant], identity, profile("payment", "returns"))
    body = {"items": [{"offer_id": offer, "qty": 1}], "fulfillment_method": "pickup",
            "sale_terms_acceptance": {"version": terms}}
    placed = client.post(ORDERS, headers=host, json=body)
    assert placed.status_code == 201
    order = placed.json()["id"]
    guest = {**host, "X-Guest-Order-Session": placed.headers["X-Guest-Order-Session"]}
    method = {"profile_id": identity, "profile_version": version, "method_id": "card"}
    path = f"{FRONT}/orders/{order}/payment"
    action = {"type": "redirect", "redirect_url": redirect}
    first = client.post(path, headers=guest, json=method).json()
    assert first["next_action"] == action
    replay = client.post(path, headers=guest, json=method).json()
    assert replay["operation_id"] == first["operation_id"] and replay["next_action"] == action

    monkeypatch.setattr(payment_reconciliation, "maintenance_tenants", lambda: [tenant])
    monkeypatch.setattr(payment_reconciliation, "_installed_position", ("", {}))
    assert payment_reconciliation._scan_installed(monotonic() + 8, 4) == 1
    assert client.get(path, headers=guest).json()["next_action"] == action
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT next_action FROM payments WHERE id=:id"),
                              {"id": first["operation_id"]}) == action

    change["id"] = "unrelated-fixture-intent"
    mismatched = client.post(path, headers=guest, json=method).json()
    assert mismatched["operation_id"] == first["operation_id"] and "next_action" not in mismatched
    change["id"] = external_id
    if finish == "succeeded":
        change["status"] = "succeeded"
    elif finish == "expired":
        with session_scope(tenant_id=tenant) as session:
            session.execute(text("UPDATE agent_stock_reservations SET expires_at=clock_timestamp()-interval '1 second' "
                                 "WHERE tenant_id=:tenant AND order_id=:order"), {"tenant": tenant, "order": order})
        assert "next_action" not in client.get(path, headers=guest).json()
    else:
        hosts.clear()

    final = client.post(path, headers=guest, json=method).json()
    assert final["status"] == ("succeeded" if finish == "succeeded" else "pending")
    assert "next_action" not in final and "next_action" not in client.get(path, headers=guest).json()
    with session_scope(tenant_id=tenant) as session:
        assert session.scalar(text("SELECT next_action FROM payments WHERE id=:id"),
                              {"id": first["operation_id"]}) == {}
    assert calls == [("start", first["operation_id"])] + [("lookup", first["operation_id"])] * 4
