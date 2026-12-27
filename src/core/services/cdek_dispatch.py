"""Private, authenticated checkout data. Never serialize this envelope into an API response."""

from __future__ import annotations

import base64
import hmac
import json
import os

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


def make_dispatch(session, tenant_id, config, quantities, name, phone, address):
    names = dict(session.execute(text("""
        SELECT f.id,p.title FROM offers f JOIN products p ON f.product_id=p.id
        WHERE f.id=ANY(:ids) AND p.tenant_id=:tenant
    """), {"ids": list(quantities), "tenant": tenant_id}).all())
    return config.port.adapter.format_dispatch(
        config.profile, quantities, names, {"name": name, "phone": phone, "address": address},
        profile_fingerprint=config.fingerprint,
    )
