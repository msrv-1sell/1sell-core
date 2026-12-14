"""Private, authenticated checkout data. Never serialize this envelope into an API response."""

from __future__ import annotations

import base64
import hmac
import json
import os
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import text


def _cipher(key: bytes) -> AESGCM:
    return AESGCM(hmac.digest(key, b"onesell-cdek-dispatch-v1", "sha256"))


def _aad(tenant_id, order_id, shipping):
    fields = {k: v for k, v in shipping.items() if k != "dispatch"}
    return json.dumps([tenant_id, order_id, fields], sort_keys=True, separators=(",", ":")).encode()


def seal(key, tenant_id, order_id, shipping, dispatch):
    nonce = os.urandom(12)
    blob = _cipher(key).encrypt(
        nonce, json.dumps(dispatch).encode(), _aad(tenant_id, order_id, shipping)
    )
    return base64.b64encode(nonce + blob).decode()


def unseal(key, tenant_id, order_id, shipping):
    try:
        blob = base64.b64decode(shipping["dispatch"], validate=True)
        return json.loads(
            _cipher(key).decrypt(blob[:12], blob[12:], _aad(tenant_id, order_id, shipping))
        )
    except (InvalidTag, ValueError, TypeError, KeyError, RecursionError):
        return None


def _name(value):
    if not isinstance(value, str) or not value.isprintable() or not 1 <= len(value.strip()) <= 255:
        raise ValueError("invalid_dispatch")
    return value.strip()


def make_dispatch(session, tenant_id, config, quantities, name, phone, address):
    profile = config.profile
    if not isinstance(phone, str) or not re.fullmatch(r"\+[1-9][0-9]{7,14}", phone):
        raise ValueError("invalid_dispatch")
    if profile.delivery_mode == "door":
        address = _name(address)
    elif address is not None:
        raise ValueError("invalid_dispatch")
    names = dict(
        session.execute(
            text("""
        SELECT f.id,p.title FROM offers f JOIN products p ON f.product_id=p.id
        WHERE f.id=ANY(:ids) AND p.tenant_id=:tenant
    """),
            {"ids": list(quantities), "tenant": tenant_id},
        ).all()
    )
    packages = []
    for offer, qty in sorted(quantities.items()):
        if offer not in names or len(offer) > 64:
            raise ValueError("invalid_dispatch")
        box = profile.packages[offer]
        for _ in range(int(qty)):
            packages.append(
                {
                    **box.model_dump(),
                    "offer_id": offer,
                    "name": _name(names[offer]),
                    "item_weight": box.weight,
                }
            )
    return {
        "recipient_name": _name(name),
        "recipient_phone": phone,
        "destination_address": address,
        "origin_city_code": profile.origin_city_code,
        "shipment_point": profile.shipment_point,
        "origin_address": profile.origin_address,
        "profile_hash": config.fingerprint,
        "packages": packages,
    }
