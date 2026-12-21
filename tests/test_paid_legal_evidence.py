from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

import pytest
from sqlalchemy import text

from src.core import db
from src.core.api import seller_operations
from src.core.db import session_scope
from src.core.services import paid_legal, saas_legal
from test_saas_legal import assert_error
from test_saas_legal_controls import OPERATOR, store_policy
from test_saas_self_service import account, saas, shop


CMS = {**OPERATOR, "Content-Type": "application/pkcs7-mime"}


def openssl(*command, data=None):
    return subprocess.run(["openssl", *map(str, command)], input=data, capture_output=True, check=True).stdout


@pytest.fixture(scope="module")
def signers(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.skip("OpenSSL CMS executable is unavailable")
    directory = tmp_path_factory.mktemp("paid_legal_signers")
    result = {}
    for scope in ("contracts", "bank", "other"):
        cert, key = [directory / f"{scope}-{kind}.pem" for kind in ("cert", "key")]
        if cert.exists():
            raise AssertionError("Use a disposable certificate directory")
        openssl("req", "-x509", "-nodes", "-newkey", "rsa:2048", "-sha256", "-days", 2,
                "-subj", f"/CN=Synthetic {scope}", "-keyout", key, "-out", cert)
        result[scope] = (cert, key)
    return result


def signed(pair, claims):
    cert, key = pair
    return openssl("cms", "-sign", "-binary", "-nodetach", "-outform", "DER", "-md", "sha256",
                   "-signer", cert, "-inkey", key, data=json.dumps(claims).encode())


@pytest.fixture
def trial(saas, signers, monkeypatch):
    monkeypatch.setenv("SAAS_LEGAL_MODE", "pilot")
    monkeypatch.setenv("SAAS_PRO_MONTHLY_KOPECKS", "269000")
    client = saas[0]
    owner, foreign = account(saas, "evidence-owner"), account(saas, "evidence-foreign")
    a, b = [shop(saas, label, headers)["tenant_id"] for label, headers in (("evidence-a", owner), ("evidence-b", foreign))]
    with session_scope(tenant_id=a) as session:
        user = session.scalar(text("SELECT user_id FROM seller_memberships WHERE tenant_id=:tenant"), {"tenant": a})
    config = {"audience": "synthetic-installation", "contracts_certificate": str(signers["contracts"][0]),
              "settlement_certificate": str(signers["bank"][0]), "pro_revision": {"version": "TEST-A", "sha256": "a" * 64},
              "enterprise_revision": {"version": "TEST-E", "sha256": "e" * 64}}
    monkeypatch.setenv("SAAS_LEGAL_STORES", json.dumps({a: store_policy(), b: store_policy()}))
    now = datetime.now(timezone.utc)
    yield client, a, b, owner, foreign, user, config, now
    # These append-only tables are cleaned using the disposable test database owner.
    with db._engine.begin() as conn:
        for table in ("hosting_invoice_settlements", "hosting_legal_verifications"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id IN (:a, :b)"), {"a": a, "b": b})


def offer_claims(trial):
    _, a, _, _, _, owner_id, config, now = trial
    start = now.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1)
    return {"audience": config["audience"], "kind": "hosting-contract-verification-v1", "evidence_id": str(uuid4()),
            "tenant_id": a, "plan": "pro", "owner_user_id": owner_id, "sequence": 1,
            "issued_at": (now - timedelta(minutes=5)).isoformat(), "valid_until": (now + timedelta(minutes=20)).isoformat(),
            "authority_valid_until": (now + timedelta(minutes=10)).isoformat(), "authority_sha256": "b" * 64,
            "store_policy_sha256": paid_legal.store_policy_digest(saas_legal.StorePolicy.model_validate(store_policy()["policy"])),
            "document_sha256": "c" * 64, "revision": config["pro_revision"], "currency": "RUB", "amount_kopecks": 269000,
            "period_start": start.isoformat(), "period_end": end.isoformat(), "term": "monthly"}


def operator(tenant):
    return f"/internal/v1/billing/tenants/{tenant}"


def seller(tenant):
    return f"/api/v1/seller/shops/{tenant}/hosting"


def required(monkeypatch, config):
    monkeypatch.setenv("SAAS_LEGAL_MODE", "required")
    monkeypatch.setenv("SAAS_PAID_LEGAL_CONFIG", json.dumps(config))


def test_signed_pro_status_stale_permissions_and_legacy_refusal(trial, signers, monkeypatch):
    client, a, b, owner, foreign, _, config, now = trial
    path = f"{operator(a)}/legal/pro/verify"
    status = seller(a) + "/legal"
    claims = offer_claims(trial)
    document = signed(signers["contracts"], claims)
    assert client.get(status, headers=owner).json()["pro"]["status"] == "not_available"
    assert_error(client.post(path, headers=CMS, content=document), 403, "seller_paid_legal_unavailable")
    required(monkeypatch, config)
    assert client.get(status, headers=owner).json()["pro"]["reason"] == "seller_paid_offer_missing"
    assert client.get(status, headers=foreign).status_code == 403
    assert client.get(status).status_code == 401
    assert_error(client.post(path, headers=owner, content=document), 401, "unauthorized")
    assert_error(client.post(path, headers=CMS, content=b"x" * (32768 + 1)), 413, "seller_paid_evidence_too_large")
    assert_error(client.post(path, headers=OPERATOR, content=document), 415, "seller_paid_evidence_media_type")
    assert_error(client.post(path, headers=CMS, content=signed(signers["other"], claims)), 422,
                 "seller_paid_evidence_invalid")
    assert_error(client.post(f"{operator(b)}/legal/pro/verify", headers=CMS, content=document), 422,
                 "seller_paid_evidence_invalid")
    for changes, code in (({"amount_kopecks": 1}, "seller_paid_offer_changed"),
                          ({"period_end": (now + timedelta(days=70)).isoformat()}, "seller_paid_offer_changed"),
                          ({"owner_user_id": claims["owner_user_id"] + 100000}, "seller_paid_authority_changed")):
        assert_error(client.post(path, headers=CMS, content=signed(signers["contracts"], {**claims, **changes})), 409, code)

    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda _: client.post(path, headers=CMS, content=document), range(2)))
    assert [reply.status_code for reply in answers] == [200, 200], [reply.text for reply in answers]
    positive = answers[0].json()
    assert positive == answers[1].json() == client.get(status, headers=owner).json()["pro"]
    assert positive["status"] == "verified" and positive["currency"] == "RUB"
    assert datetime.fromisoformat(positive["valid_until"]) == datetime.fromisoformat(claims["authority_valid_until"])
    assert set(positive) == {"status", "reason", "version", "amount_kopecks", "currency", "period_start", "period_end", "valid_until"}
    assert client.get(status, headers=owner).headers["cache-control"] == "private, no-store"
    assert client.get(seller(b) + "/legal", headers=foreign).json()["pro"]["status"] == "missing"
    assert_error(client.post(seller(a) + "/invoices", headers=owner, json={
        "amount_kopecks": "269000", "period_start": claims["period_start"], "period_end": claims["period_end"],
    }), 403, "seller_paid_legal_unavailable")
    assert_error(client.post(f"{operator(a)}/invoices", headers=OPERATOR, json={
        "external_number": "synthetic-new", "amount_kopecks": 269000, "plan": "pro",
        "period_start": claims["period_start"], "period_end": claims["period_end"],
    }), 403, "seller_paid_legal_unavailable")
    assert "/api/v1/seller/shops/{tenant_id}/hosting/legal" not in client.get("/openapi.json").json()["paths"]
    assert client.get(seller(a), headers=owner).json()["plan"] == "free"
    assert client.get(seller(a), headers=owner).json()["invoices"] == []

    updated = {**claims, "evidence_id": str(uuid4()), "sequence": 2}
    assert client.post(path, headers=CMS, content=signed(signers["contracts"], updated)).status_code == 200
    assert_error(client.post(path, headers=CMS, content=document), 409, "seller_paid_evidence_conflict")
    monkeypatch.setenv("SAAS_PRO_MONTHLY_KOPECKS", "270000")
    stale = client.get(status, headers=owner).json()["pro"]
    assert stale["status"] == "stale" and stale["valid_until"] is None
    monkeypatch.setenv("SAAS_PRO_MONTHLY_KOPECKS", "269000")
    required(monkeypatch, {**config, "pro_revision": {"version": "TEST-B", "sha256": "d" * 64}})
    assert client.get(status, headers=owner).json()["pro"]["reason"] == "seller_paid_offer_changed"
    required(monkeypatch, {**config, "revoked_authorities": [claims["authority_sha256"]]})
    assert client.get(status, headers=owner).json()["pro"]["reason"] == "seller_paid_authority_changed"

    class ExpiredClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(claims["authority_valid_until"])

    required(monkeypatch, config)
    monkeypatch.setattr(seller_operations, "datetime", ExpiredClock)
    assert client.get(status, headers=owner).json()["pro"]["status"] == "expired"


def test_signed_enterprise_is_evidence_only_and_revoked_signer_fails(trial, signers, monkeypatch):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    client, a, _, owner, _, _, config, _ = trial
    required(monkeypatch, config)
    path = f"{operator(a)}/legal/enterprise/verify"
    claims = {**offer_claims(trial), "plan": "enterprise", "term": "individual", "revision": config["enterprise_revision"]}
    assert_error(client.post(path, headers=CMS, content=signed(signers["contracts"], claims)), 422,
                 "seller_paid_evidence_invalid")
    claims["enterprise"] = {key + "_sha256": "e" * 64 for key in ("agreement", "limits", "sla", "settlement", "processing")}
    document = signed(signers["contracts"], claims)
    assert client.post(path, headers=CMS, content=document).json()["status"] == "verified"
    assert_error(client.put(operator(a) + "/plan", headers=OPERATOR, json={"plan": "enterprise"}), 403,
                 "seller_paid_legal_unavailable")
    assert client.get(seller(a), headers=owner).json()["plan"] == "free"
    signer = x509.load_pem_x509_certificate(Path(config["contracts_certificate"]).read_bytes())
    required(monkeypatch, {**config, "revoked_certificates": [signer.fingerprint(hashes.SHA256()).hex()]})
    assert client.get(seller(a) + "/legal", headers=owner).json()["enterprise"]["status"] == "not_available"
    assert_error(client.post(path, headers=CMS, content=document), 403, "seller_paid_legal_unavailable")


def test_signed_bank_receipt_and_refund_preserve_plan_and_cross_shop_uniqueness(trial, signers, monkeypatch):
    client, a, b, owner, _, _, config, now = trial
    terms = {"external_number": "old-invoice", "plan": "pro", "amount_kopecks": 269000,
             "period_start": (now - timedelta(days=1)).isoformat(), "period_end": (now + timedelta(days=30)).isoformat()}
    invoice_a, invoice_b = [client.post(operator(tenant) + "/invoices", headers=OPERATOR, json=terms).json()["id"]
                            for tenant in (a, b)]
    path_a, path_b = [f"{operator(tenant)}/invoices/{invoice}/settlement" for tenant, invoice in ((a, invoice_a), (b, invoice_b))]
    required(monkeypatch, config)
    monkeypatch.delenv("SAAS_LEGAL_STORES")
    bank_id = "test-" + uuid4().hex
    claims = {"kind": "hosting-settlement-verification-v1", "tenant_id": a, "audience": config["audience"],
              "evidence_id": str(uuid4()), "invoice_id": invoice_a, "invoice_number": terms["external_number"],
              "currency": "RUB", "operation": "receipt", "amount_kopecks": terms["amount_kopecks"],
              "issued_at": now.isoformat(), "booked_at": (now - timedelta(seconds=1)).isoformat(),
              "valid_until": (now + timedelta(hours=1)).isoformat(), "bank_operation_id": bank_id}
    document = signed(signers["bank"], claims)
    assert_error(client.post(path_a, headers=CMS, content=signed(signers["contracts"], claims)), 422,
                 "seller_paid_evidence_invalid")
    assert_error(client.post(path_b, headers=CMS, content=document), 422, "seller_paid_evidence_invalid")
    refund = {**claims, "evidence_id": str(uuid4()), "operation": "refund", "bank_operation_id": "test-" + uuid4().hex,
              "original_operation_id": bank_id, "booked_at": now.isoformat()}
    refund_document = signed(signers["bank"], refund)
    assert_error(client.post(path_a, headers=CMS, content=refund_document), 409, "seller_paid_settlement_mismatch")
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda _: client.post(path_a, headers=CMS, content=document), range(2)))
    assert [reply.status_code for reply in answers] == [200, 200], [reply.text for reply in answers]
    assert answers[0].json() == answers[1].json()
    assert bank_id not in answers[0].text
    assert_error(client.post(path_b, headers=CMS, content=signed(signers["bank"], {
        **claims, "tenant_id": b, "invoice_id": invoice_b, "evidence_id": str(uuid4()),
    })), 409, "bank_operation_already_recorded")
    assert_error(client.post(path_a, headers=CMS, content=signed(signers["bank"], {**refund, "amount_kopecks": 1})),
                 409, "seller_paid_settlement_mismatch")
    first_refund = client.post(path_a, headers=CMS, content=refund_document)
    assert first_refund.status_code == 200 and first_refund.json()["operation"] == "refund"
    assert client.post(path_a, headers=CMS, content=refund_document).json() == first_refund.json()
    assert_error(client.post(f"{operator(a)}/invoices/{invoice_a}/receipt", headers=OPERATOR, json={
        "amount_kopecks": 269000, "bank_operation_id": bank_id,
    }), 403, "seller_paid_legal_unavailable")
    summary = client.get(seller(a), headers=owner).json()
    assert summary["plan"] == "free" and summary["invoices"][0]["period_status"] == "unpaid"
    with session_scope(tenant_id=a) as session:
        assert session.scalar(text("SELECT count(*) FROM hosting_invoice_settlements WHERE tenant_id=:t"), {"t": a}) == 2
        row = session.execute(text("SELECT paid_at, bank_operation_id, received_kopecks FROM hosting_invoices WHERE id=:id"),
                              {"id": invoice_a}).one()
        assert tuple(row) == (None, None, None)
    # A previous image or pilot-mode path cannot claim the standalone bank operation again.
    monkeypatch.setenv("SAAS_LEGAL_MODE", "pilot")
    assert_error(client.post(f"{operator(a)}/invoices/{invoice_a}/receipt", headers=OPERATOR, json={
        "amount_kopecks": 269000, "bank_operation_id": bank_id,
    }), 409, "bank_operation_already_recorded")
