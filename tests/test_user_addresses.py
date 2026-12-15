from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import MetaData, Table, select

from src.core.app import create_app
from src.core.db import session_scope
from src.core.repositories.access_tokens import AccessTokensRepository
from src.core.repositories.user_addresses import UserAddressesRepository
from src.core.repositories.users import UsersRepository


client = TestClient(create_app())


def _create_user(email: str | None = None, *, confirmed: bool = True) -> int:
    with session_scope() as session:
        repo = UsersRepository(session)
        user_email = email or f"test-user-{uuid.uuid4().hex[:8]}@example.com"
        user_id = repo.create(user_email)
        if confirmed:
            repo.confirm(user_id)
    return int(user_id)


def _address_headers(user_id: int) -> dict[str, str]:
    token = uuid.uuid4().hex
    with session_scope() as session:
        AccessTokensRepository(session).create(user_id, token, datetime.now(timezone.utc) + timedelta(minutes=10))
    return {"Authorization": f"Bearer {token}"}


def _insert_address(user_id: int, display: str, *, is_default: bool = False) -> None:
    with session_scope() as session:
        repo = UserAddressesRepository(session)
        repo.create(
            {
                "user_id": user_id,
                "tenant_id": "default",
                "display": display,
                "country": "RU",
                "postal_code": None,
                "region": None,
                "city": None,
                "street": None,
                "house": None,
                "block": None,
                "apartment": None,
                "meta": {},
                "is_default": is_default,
            }
        )


def _get_address_row(address_id: int) -> dict[str, Any] | None:
    with session_scope() as session:
        md = MetaData()
        table = Table("user_addresses", md, autoload_with=session.bind)
        row = session.execute(select(table).where(table.c.id == address_id)).mappings().first()
        return dict(row) if row else None


def test_list_user_addresses_requires_authentication() -> None:
    response = client.get("/api/v1/account/addresses")
    assert response.status_code == 401


def test_create_first_address_becomes_default() -> None:
    user_id = _create_user()

    payload = {
        "display": "Москва, Красная площадь, 1",
        "country": "ru",
        "postal_code": "101000",
        "meta": {"fias_id": "0c5b2444"},
    }

    response = client.post(
        "/api/v1/account/addresses",
        json=payload,
        headers=_address_headers(user_id),
    )

    assert response.status_code == 201
    data = response.json()
    assert data["is_default"] is True
    assert data["country"] == "RU"
    assert data["meta"] == {"fias_id": "0c5b2444"}

    list_response = client.get("/api/v1/account/addresses", headers=_address_headers(user_id))
    assert list_response.status_code == 200
    addresses = list_response.json()
    assert len(addresses) == 1
    assert addresses[0]["is_default"] is True


def test_switch_default_address() -> None:
    user_id = _create_user()

    first = client.post(
        "/api/v1/account/addresses",
        json={"display": "Addr1", "country": "RU"},
        headers=_address_headers(user_id),
    ).json()

    second = client.post(
        "/api/v1/account/addresses",
        json={"display": "Addr2", "country": "RU", "is_default": False},
        headers=_address_headers(user_id),
    ).json()

    patch_resp = client.patch(
        f"/api/v1/account/addresses/{second['id']}",
        json={"is_default": True},
        headers=_address_headers(user_id),
    )
    assert patch_resp.status_code == 200
    patched = patch_resp.json()
    assert patched["is_default"] is True

    list_resp = client.get("/api/v1/account/addresses", headers=_address_headers(user_id))
    flags = {addr["id"]: addr["is_default"] for addr in list_resp.json()}
    assert flags[second["id"]] is True
    assert flags[first["id"]] is False


def test_delete_default_promotes_next() -> None:
    user_id = _create_user()

    first = client.post(
        "/api/v1/account/addresses",
        json={"display": "Addr1", "country": "RU"},
        headers=_address_headers(user_id),
    ).json()

    second = client.post(
        "/api/v1/account/addresses",
        json={"display": "Addr2", "country": "RU"},
        headers=_address_headers(user_id),
    ).json()

    del_resp = client.delete(
        f"/api/v1/account/addresses/{first['id']}",
        headers=_address_headers(user_id),
    )
    assert del_resp.status_code == 204

    list_resp = client.get("/api/v1/account/addresses", headers=_address_headers(user_id))
    addresses = list_resp.json()
    assert len(addresses) == 1
    assert addresses[0]["id"] == second["id"]
    assert addresses[0]["is_default"] is True


def test_address_limit_enforced() -> None:
    user_id = _create_user()

    # Заполняем таблицу напрямую для скорости
    with session_scope() as session:
        repo = UserAddressesRepository(session)
        for i in range(UserAddressesRepository.MAX_ADDRESSES_PER_USER):
            repo.create(
                {
                    "user_id": user_id,
                    "tenant_id": "default",
                    "display": f"Addr {i}",
                    "country": "RU",
                    "postal_code": None,
                    "region": None,
                    "city": None,
                    "street": None,
                    "house": None,
                    "block": None,
                    "apartment": None,
                    "meta": {},
                    "is_default": i == 0,
                }
            )

    resp = client.post(
        "/api/v1/account/addresses",
        json={"display": "Over limit", "country": "RU"},
        headers=_address_headers(user_id),
    )
    assert resp.status_code == 400
    body = resp.json()
    assert body["error"]["message"] == "address_limit_reached"


def test_order_creation_updates_last_used_timestamp() -> None:
    user_id = _create_user()
    address = client.post(
        "/api/v1/account/addresses",
        json={"display": "Addr1", "country": "RU"},
        headers=_address_headers(user_id),
    ).json()

    order_payload = {
        "status": "new",
        "items": [{"offer_id": "MJ001-32-Синий", "qty": 1}],
        "shipping_address_id": address["id"],
    }

    resp = client.post(
        "/api/v1/orders",
        json=order_payload,
        headers={"X-User-Id": str(user_id)},
    )
    assert resp.status_code == 201

    row = _get_address_row(address["id"])
    assert row is not None
    assert row["last_used_at"] is not None


def test_order_creation_with_foreign_address_fails() -> None:
    owner_id = _create_user()
    other_user_id = _create_user()

    address = client.post(
        "/api/v1/account/addresses",
        json={"display": "Addr1", "country": "RU"},
        headers=_address_headers(other_user_id),
    ).json()

    order_payload = {
        "status": "new",
        "items": [{"offer_id": "MJ001-32-Синий", "qty": 1}],
        "shipping_address_id": address["id"],
    }

    resp = client.post(
        "/api/v1/orders",
        json=order_payload,
        headers={"X-User-Id": str(owner_id)},
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["message"] == "address_not_found"



def test_address_identity_uses_a_confirmed_bearer(monkeypatch) -> None:
    monkeypatch.setenv("API_KEYS", "fixture-integration:readwrite")
    owner = _create_user()
    other = _create_user()
    provisional = _create_user(confirmed=False)
    collection = "/api/v1/account/addresses"
    payload = {"display": "Test address", "country": "RU"}
    owner_headers = _address_headers(owner)
    created = client.post(collection, headers=owner_headers, json=payload)
    assert created.status_code == 201
    item = f"{collection}/{created.json()['id']}"
    for headers in ({"X-User-Id": str(owner)}, _address_headers(provisional)):
        assert client.get(collection, headers=headers).status_code == 401
        assert client.post(collection, headers=headers, json=payload).status_code == 401
        assert client.patch(item, headers=headers, json=payload).status_code == 401
        assert client.delete(item, headers=headers).status_code == 401
    other_headers = {**_address_headers(other), "X-User-Id": str(owner)}
    assert client.get(collection, headers=other_headers).json() == []
    assert client.patch(item, headers=other_headers, json=payload).status_code == 404
    assert client.delete(item, headers=other_headers).status_code == 404
    with session_scope() as session:
        AccessTokensRepository(session).revoke_token(owner_headers["Authorization"].removeprefix("Bearer "))
    assert client.get(collection, headers=owner_headers).status_code == 401
