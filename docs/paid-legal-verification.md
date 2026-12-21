# Verify hosting agreements and reconcile earlier bank operations

The strict SaaS mode can record an operator's verification of a previously signed
agreement. Contracts, signing events and evidence of representation are reviewed
outside Core. The CMS document is an attestation of that review. It is not the
seller's signature or the original agreement. This workflow does not issue invoices,
assign a plan, move funds, or suspend an existing paid period. The previous APIs
continue to refuse new paid operations in `required`. They still return existing
invoices and support authorized retries of previously recorded receipts.

## Trusted operator inputs

The feature requires SaaS, `SAAS_LEGAL_MODE=required`, and `SAAS_PAID_LEGAL_CONFIG`
as a private server-side JSON object. The example uses dummy paths and hashes.

```json
{
  "audience": "synthetic-installation",
  "contracts_certificate": "/etc/onesell/legal/contract-review.pem",
  "settlement_certificate": "/etc/onesell/legal/bank-review.pem",
  "pro_revision": {"version": "TEST-PRO-A", "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
  "enterprise_revision": {"version": "TEST-ENTERPRISE-A", "sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},
  "revoked_certificates": [],
  "revoked_authorities": []
}
```

Each path pins a single dedicated, independently verified PEM signing certificate.
Provision a separate certificate and key for accounting. Core needs read-only
certificates and OpenSSL 3 `cms` on `PATH`. Keep signing keys with their custodians.
The settings contain current approved revisions and revocation lists, not originals.
The route verifies the signature and checks both the certificate validity and the
currently configured trust when recording evidence. Rotate or revoke trust through
operator deployment, preserving the database history. A revoked certificate or
mandate cannot establish a current result. The application does not consult outside
CAs, CRL distribution points or online services. Production needs a managed process
to update the local allowlist, revisions and revocations from checked sources.

## Submit agreement verification

Use `POST /internal/v1/billing/tenants/{tenant_id}/legal/{plan}/verify` with the
existing operator billing bearer role. Send attached-content CMS DER as
`Content-Type: application/pkcs7-mime`, at most 32 KiB. For synthetic test keys a
standard command to prepare the request is:

```sh
openssl cms -sign -binary -nodetach -outform DER -md sha256 \
  -signer contract-review.pem -inkey test-only-key.pem -in evidence.json -out evidence.der
```

The signed JSON object has `kind: "hosting-contract-verification-v1"`, `audience`,
`evidence_id` (UUID), `tenant_id`, `plan` (`pro` or `enterprise`), and a strictly
increasing positive `sequence` for that shop and plan. Include `owner_user_id` (a
currently confirmed owner), `authority_sha256`, `authority_valid_until`,
`store_policy_sha256` (SHA-256 of Core-normalized approved store policy),
`document_sha256` (the signed agreement reviewed outside Core), and
`revision: {"version": ..., "sha256": ...}` matching the configured release.
Include `amount_kopecks` as a positive JSON integer, `currency: "RUB"`,
`issued_at`, `valid_until`, `period_start`, and `period_end`. All dates are ISO 8601
with a UTC offset of zero. Pro takes `term: "monthly"` or `"annual"` and must match
the configured price and calendar length. Enterprise takes `term: "individual"` and
an `enterprise` object with the `agreement_sha256`, `limits_sha256`, `sla_sha256`,
`settlement_sha256` and `processing_sha256` of the reviewed individual documents.
Production collection, independent validity checks for those originals and the
mapping of their clauses to effective Enterprise limits need a separate approved
process. Known draft revisions are rejected.

Only an authenticated owner with `billing.manage` can read
`GET /api/v1/seller/shops/{tenant_id}/hosting/legal`. It returns `{pro, enterprise}`.
Each block has `status`, `reason`, `version`, `amount_kopecks` (decimal string),
`currency`, `period_start`, `period_end`, and `valid_until`. Other than `status`,
values may be `null`. `verified` includes a UTC `valid_until`, the earliest of
certificate, verification, authority and period expiries. Remove the verified
indicator at that boundary, refresh on refocus, and treat unknown expiry, absent
routes and old APIs as unavailable. `missing` uses `seller_paid_offer_missing`,
`stale` uses `seller_paid_offer_changed` or `seller_paid_authority_changed`,
`expired` uses `seller_paid_evidence_expired`, and `not_available` uses
`seller_paid_legal_unavailable`. The response is private and not cacheable.
The original proof is not exposed to the seller.

## Reconcile a previously issued hosting invoice

Use `POST /internal/v1/billing/tenants/{tenant_id}/invoices/{invoice_id}/settlement`
with the billing operator bearer and the separate bank-review signer. It does not
require agreement approval or a currently unrestricted shop. Provide the same
attestation identity envelope (`audience`, `evidence_id`, `tenant_id`, `issued_at`,
`valid_until`) with `kind: "hosting-settlement-verification-v1"`, `invoice_id`,
`invoice_number`, `currency: "RUB"`, `amount_kopecks`, `booked_at`,
`bank_operation_id`, and `operation: "receipt" | "refund"`. A refund also requires
`original_operation_id` matching this invoice's reconciled or legacy recorded
receipt. Confirm actual postings independently before signing. An attestation
must expire no later than 24 hours after issuance. Only a full amount can be
recorded. Partial payments, split transfers, disputed bank data and partial
refunds remain in manual accounting. An exact signed repeat within the validity
window returns the same record; a conflicting operation returns `409`.
The response contains the evidence `id`, `invoice_id`, `operation`,
`amount_kopecks`, `currency` and `booked_at`. It does not confirm a new hosting period.

Operator refusals use `403 seller_paid_legal_unavailable` for missing, disabled or
revoked trust, `422 seller_paid_evidence_invalid` for invalid CMS or binding,
`409 seller_paid_evidence_expired` for expired attestations, and `409` for changes,
conflicts and mismatches. Missing invoices return `404 invoice_not_found`.
Wrong media type and oversized bodies return `415` and `413`. The latter two
checks occur before signature verification.

## Database and recovery

Migration `0085_paid_legal_evidence` adds tenant-isolated, append-only tables in
Core PostgreSQL. Reconciliation claims existing cross-invoice bank-operation
uniqueness. Include the tables, roles and the independently maintained trust
configuration in the existing backup and recovery process. Rehearse a logical
dump and restore with a restricted runtime role before changing a permanent
database. The migration can be reversed while both evidence tables are empty;
a populated ledger prevents downgrade. Preserve the journal on application
rollback and keep strict mode active. Use the same signed bytes for a submission
retry. The original signed documents, consent or qualification evidence, and any
operational record of funds belong in their approved external records systems.
