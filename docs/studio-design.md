# Studio Pro authoring and release rights

Studio authoring uses the declarative `studio-design-v1` schema. Core verifies product references against the current shop and sends only identifiers, titles and safe same-shop media paths for preview. Agent changes are private drafts. The release package and its renderer are delivered separately.

## Cabinet and agent API

Use `/internal/v1/seller/shops/{tenant_id}/studio-design` with the shop's seller Bearer. An agent may use the existing seller MCP grant token with the `appearance_draft` block for authoring. Owner permissions and active sessions are checked on each action. The Studio authoring routes are internal to the cabinet.

| Operation | Input | Result |
| --- | --- | --- |
| `GET` | — | Draft, published design, their UUIDs, up to 20 history entries, `can_publish`, `can_restore_standard`, `can_attach_license`, and `license` |
| `GET /products` | Optional `limit` from 1 to 50 | Same-shop preview products |
| `GET /preview` | — | A safe preview using the draft, published design, or a starting design generated from the shop's products |
| `POST /preview` | `{design}` | `{design,products}` without writes |
| `POST /validate` | `{design}` or `{draft_version}` | `{valid:true}` and the draft UUID if supplied |
| `POST /diff` | `{design}` | `{published_version,changes}` with named fields and before/after values |
| `PUT /draft` | `{expected_draft_version,design}` | Current editor state. Use `null` for the first draft |
| `POST /suggest` | `{text,expected_draft_version}` | `{design}` as a candidate. The owner needs the `appearance_draft` block and configured AI budget |
| `POST /publish` | `{draft_version,expected_published_version,confirmed:true}` | Editor state after an atomic, explicitly confirmed publication |
| `POST /restore` | `{target_version,expected_published_version,confirmed:true}` | Editor state after restoring to a new history entry. `target_version:null` switches to standard |
| `POST /license/start` | — | `{assignment_id,code,expires_at}` for this shop and owner session |
| `POST /license/confirm` | `{assignment_id}` | Current editor state after confirming a verified right in the original session |

Publication and restore require a live owner session. An outdated draft or publication UUID returns 409. Invalid designs and unavailable products return 422 without echoing the submitted values. Compare designs by JSON values, as PostgreSQL can change object key order.

The `license` object shows a positive or negative verified status, term or perpetual kind, allowed display and publication, version and separate UTC limits for access, display, updates and confirmation. A null license means the service has no verified decision for the selected release. Confirmed ownership of a shop and confirmation of payment are separate checks. One purchase can have separate verified assignments for several owned shops.

The AI endpoint shares the ordinary shop budget and sends the owner's instruction and bounded operation rules. It matches a named collection locally by its Russian or English title. The cabinet should disclose usage before calling the endpoint. The candidate must go through the ordinary compare, preview, save and explicit publish steps.

`GET /api/v1/meta/appearance` includes the validated `studio_design` object only for the current editorial publication with a verified release and permission to display. The response has the existing publication UUID and `settings.storefront_id` and `settings.storefront_version`. Disabled, changed ownership, revoked rights, mismatched versions and expired confirmation use the standard layout. The shop's content and publication history are retained. The renderer must also match its installed release and otherwise use the standard layout. Seller history entries include `storefront_id` and `storefront_version`. Both values are null for the standard appearance without a selected template.

## Trusted release inputs

Set `STUDIO_DESIGN_ENABLED=1` for authoring and separately enable release verification with `STUDIO_RELEASE_ENABLED=1`. The latter requires an operator-assigned `STUDIO_RELEASE_SERVICE_ID`, absolute local paths in `STUDIO_RELEASE_PUBLIC_KEY_FILE` and `STUDIO_RELEASE_PINS_FILE`, and the installation UUIDv4 in `STUDIO_RELEASE_INSTALLATION_ID` for self-hosted mode. Use a separate pinned issuer public key from commercial release verification. Keep the files outside the checkout and give the Core process read access only.

The pin file is JSON with `publisher_id`, `current_version` (the active renderer's numerical version) and a bounded `releases` array. Use the independent trusted release pin for each installed renderer. The pin contains `release_id`, `asset_id`, `version`, `name`, `size`, `sha256`, `commit_sha`, `published_at`, `asset_created_at`, `verified_at` and `available_at`. Only the operator's reviewed releases belong here. The pin identifies archive bytes verified by the installer and cannot be supplied by a shop request.

## Storefront data and switching

The cabinet reads the trusted policy snapshot from `GET /api/v1/seller/shops/{tenant_id}/appearance/storefront-policies`
with `appearance.read`. Match the exact template ID and version for the current and target appearances before offering
a switch or restore. If either exact entry is absent, its data lifecycle is unknown. A policy describes deployment and
storage characteristics, while the editor and license APIs establish the choice and current authority. The snapshot
does not install an application, invoke author code, change shop data or extend an entitlement.

The policy snapshot and schema are copied from one reviewed 1sell Registry commit. To update the
bundle, record the commit and both SHA-256 values in `scripts/storefront-policy-source.json`, then run
`python scripts/sync_storefront_policies.py --registry /path/to/1sell-registry`. The command reads the
pinned Git objects regardless of the registry checkout. Review the pin and both files together. CI and
the image build check them offline. Supplier declarations enter through registry review, so Core needs
neither GitSell credentials nor network access to serve the snapshot.

Studio drafts and published designs remain in Core after switching or losing display rights. A selected design can be
copied as JSON from the authorized editor. It contains presentation settings and product references. Export of the full
history, images, orders or third-party data has a separate lifecycle.

In an isolated acceptance environment, the Core operator can export the pending `request` and its digest, deliver them directly to the trusted publisher, and import the publisher's signed decision. The buyer submits the code to GitSell for the indicated profile and the same seller session confirms the assignment. The signed decision covers the exact store, ownership revision, installation or SaaS instance, assignment and reviewed release.

```sh
python -m src.core.services.studio_release request SHOP_ID ASSIGNMENT_UUID
python -m src.core.services.studio_release import-decision SHOP_ID ASSIGNMENT_UUID VERSION < /private/decision.signed
```

Record the display decision after Core commits the exact publication. A release-only publication decision may allow the write while the public endpoint still shows standard pending the signed display confirmation. Importing decisions is idempotent and newer checked sequences supersede earlier ones, including refusals. Display is bounded by the signed confirmation deadline and current owner revision. An expired decision never permits a new publication. Restore the databases and trusted pin state consistently before resuming the verifier. Migration 0091 refuses downgrade after new records exist.

## Automatic SaaS verification

For the isolated SaaS flow, set `STUDIO_RELEASE_HTTPS_ENABLED=1` with `STUDIO_RELEASE_VERIFIER_ORIGIN`, `STUDIO_RELEASE_VERIFIER_CA_FILE` and the three SaaS credential files below. These settings belong to server processes only. Use separate callback and verifier Bearers and a stable, independently generated 32-byte owner-reference key encoded as 64 lower-case hex characters. Back up the stable key with the trusted configuration. Losing it changes every owner reference and requires controlled re-verification of existing associations. The offline exchange remains available for the separately configured self-hosted profile.

Use the file settings for deployments that capture container configuration.
Set the corresponding original variable only when using the legacy environment source.

| File setting | Contents |
|---|---|
| `STUDIO_RELEASE_VERIFIER_TOKEN_FILE` | SaaS Core-to-verifier Bearer |
| `STUDIO_RELEASE_OWNER_CALLBACK_TOKEN_FILE` | SaaS verifier-to-Core callback Bearer |
| `STUDIO_RELEASE_OWNER_REF_KEY_FILE` | SaaS owner-reference key, 64 lower-case hex characters |
| `STUDIO_RELEASE_MTLS_OWNER_REF_KEY_FILE` | Self-hosted owner-reference key, 64 lower-case hex characters |
| `STUDIO_RELEASE_MTLS_LOCAL_WITNESS_TOKEN_FILE` | Optional rehearsal-only loopback callback Bearer |

Set each file variable to an absolute path, for example
`/run/secrets/1sell-studio/owner-ref-key`. Store a single ASCII value with an
optional terminal LF. Bearers have 32 to 512 characters from `A–Z a–z 0–9 . _ ~ -`.
Use regular files with one link, mode `0400` or `0600`, owned by the account running
Core or the worker. For the standard containers use UID/GID `10001:10001`
and mount the files read-only. Mount the credentials required by each process.
The same file restrictions apply to the existing `STUDIO_RELEASE_MTLS_KEY_FILE` PEM.
If both sources for a setting are supplied, or if the selected value or file is
unusable, the corresponding verification fails closed.

The verifier uses `POST /v1/saas/releases/enroll` and `POST /v1/saas/releases/check`. Core contacts the verifier after releasing its database session. Its private callback `POST /internal/v1/extensions/release-owner-check` checks the profile, current ownership, exact release and request digest. A publication witness also checks the live publication UUID after commit. The callback sends an account reference scoped to the trusted service. The browser and GitSell only receive the one-time enrollment code.

When the verifier declines or reports a newer negative decision, Core suppresses earlier positive evidence. During transport failure, the public response may retain a still-valid decision for the same published release and owner revision. The deadline never moves because of a transport failure. Publication and Studio rollback require fresh online authority in this mode. Restoring standard remains available to the owner. Core refreshes the verified decision on storefront and owner reads. Migration 0092 preserves revocation fencing across restarts.

## Application rollout

Apply `0090_owner_sequence_acl` → `0091_studio_designs` → `0092_studio_peer_denials` with the usual PostgreSQL
migration role. Ordinary storefront and seller reads continue while the database is on 0090 or 0091. Studio authoring
needs 0092. Keep the Studio flags disabled during rollout until the schema and the separately trusted release inputs
are ready. To run a previous Core release with existing Studio history, stop new Studio operations and retain the
database at 0092. Keep legacy demo entitlements disabled during that rollback. An Alembic downgrade with Studio records
is blocked to preserve history. Restore PostgreSQL and its roles together using the existing logical backup.

## Outbound verification on a self-hosted installation

The on-prem delivery profile is opt-in. It uses PostgreSQL at Core's existing migration head,
the same pinned publisher key and release description, and a separate client certificate for
one shop, assignment and exact release. Set the following in the Core and worker processes.
Give Beat the same enable flag. Mount the credentials outside the checkout with read access
for the processes that use them.

| Setting | Required value |
|---|---|
| `INTEGRATION_ACCESS_MODE`, `STUDIO_DESIGN_ENABLED`, `STUDIO_RELEASE_ENABLED` | `on-prem`, `1`, `1` |
| `STUDIO_RELEASE_INSTALLATION_ID`, `STUDIO_RELEASE_SERVICE_ID` | Installation UUIDv4 and independently registered service ID |
| `STUDIO_RELEASE_PUBLIC_KEY_FILE`, `STUDIO_RELEASE_PINS_FILE` | Absolute paths to publisher key and reviewed release pins |
| `STUDIO_RELEASE_MTLS_ENABLED` | `1` enables outbound delivery and closes manual decision imports |
| `STUDIO_RELEASE_MTLS_ORIGIN` | Trusted HTTPS origin with the expected certificate hostname |
| `STUDIO_RELEASE_MTLS_CA_FILE`, `STUDIO_RELEASE_MTLS_CERT_FILE`, `STUDIO_RELEASE_MTLS_KEY_FILE` | Absolute paths to the Hub trust root, installation certificate and a process-owned private key protected as described above |
| `STUDIO_RELEASE_MTLS_SHOP_ID`, `STUDIO_RELEASE_MTLS_ASSIGNMENT_ID`, `STUDIO_RELEASE_MTLS_VERSION` | Exact shop ID, captured assignment UUID, and pinned storefront version without a `v` prefix |
| `STUDIO_RELEASE_MTLS_OWNER_REF_KEY_FILE` | File containing a separate stable 32-byte random key in lowercase hex |

The owner starts the request in the cabinet. A trusted operator binds the assignment and release
to the installation's exact client certificate. The owner confirms from the same unexpired Core
session after binding the purchase. Core sends the existing enrollment request as canonical JSON
to `POST /v1/studio-release/enroll`. The cabinet confirms only after Core verifies the signed
result and checks the owner session again. To use a different assignment or release, provision a
separate reviewed slot and update the configuration. This profile polls one slot per Core worker
configuration.

Beat schedules a read every 30 seconds. Core sends `GET /v1/studio-release/decision.signed`
with no request body. Each request carries a fresh `X-1sell-Studio-Witness` header formed from the
exact local scope, confirmed owner revision and current publication when applicable. The header
is bound to the exact client certificate at the Hub. Its one-use nonce and 15-second lifetime
limit replay. Requests have a four-second total network deadline and never follow redirects.
The issuer's signed decision must also match the installation, shop, assignment, publisher and
release. Core rechecks local scope and publication after the network call. The stored sequence
survives worker and web application restarts.

A fresh mutation grant is required before publication. Until a new publication receives a
matching display decision, customers see the standard layout. A transport outage keeps the last
valid signed display bound, up to 24 hours and the display deadline. Refusals and signed
revocations restore the standard layout while retaining the stored design. The outage never
grants new publishing rights.

The Hub accepts proof from the enrolled Core installation. Its trust depends on the local
administrator protecting the installation certificate, private key, owner-reference key and
database. Control of that host is part of the trust placed in the enrolled installation.
The Hub still independently verifies the purchase and release. Keep all credentials and
documents out of proxy logs and browser responses.

The scheduled client needs outbound access only. Leave `STUDIO_RELEASE_MTLS_LOCAL_WITNESS_TOKEN_FILE` and its legacy counterpart
unset during normal operation. An isolated rehearsal can set a dedicated local Bearer to call
`POST /internal/v1/extensions/onprem-release-owner-check` from loopback for the configured
assignment. Keep Core's internal routes off the public ingress.

In SaaS the exact names matching `studio-lic-[0-9a-f]{32}.1sell.ru` are reserved
for the Studio license service. Keep them out of storefront maps and store
onboarding. The storefront wildcard ingress must exclude these names and route
explicitly registered ones to the dedicated mTLS verifier.

### Preregistered shops on an isolated installation

The release verifier also has an opt-in rehearsal mode for shops approved before the owner
starts enrollment. In the existing on-prem mTLS configuration, set
`STUDIO_RELEASE_MTLS_REGISTERED_STORES_ENABLED=1` and
`STUDIO_RELEASE_MTLS_REGISTERED_STORES` to a nonempty JSON array of unique, exact shop IDs.
Alternatively set `STUDIO_RELEASE_MTLS_REGISTERED_STORES_FILE` to an absolute path
to that array in UTF-8. Choose one source. The configuration document may contain
up to 64 KiB.
Leave `STUDIO_RELEASE_MTLS_SHOP_ID` and `STUDIO_RELEASE_MTLS_ASSIGNMENT_ID` unset.
The installation, client certificate and current pinned release are shared by the listed shops.
Register the same shop IDs and release at the Hub. Its preregistered installation mode is
required for these requests.

The owner starts and confirms each shop separately. Core generates and stores the assignment,
reuses a still-active start request in the same session and keeps that session bound until
confirmation. An open request in another live session cannot be taken over. The Hub verifies
the purchase against each request and keeps the owner reference consistent for the same
purchase on the installation. The existing Beat task checks shops in sequence.
With five or more shops it uses the existing Redis service to serialize runs
and advance a cursor after selecting each shop. A run starts at most sixteen
checks and stops starting checks after sixteen seconds. The next run continues
from the next shop even if a run was delayed or missed. In normal operation a
round takes about 30 seconds per run. Slow checks or an unavailable service
can extend the interval. The signed display deadline still applies. Publication
checks the selected shop synchronously. A missing shop or a changed owner
revision grants no rights.
After a refund, a newly confirmed purchase can authorize a replacement publication. The old
publication remains in history. Showing a replacement requires an explicit publication by
the current owner and a fresh display decision for its new publication UUID.

## Final continuity permit for a self-hosted Studio release

This is a separate operator-approved procedure for permanent service cessation. It retains
a confirmed perpetual installation's exact paid release, including a release acquired in a
paid update window. The owner can display, edit and publish that release's design through the
usual versioned editor. Existing product, cart and order data stay in Core.

Enable `STUDIO_RELEASE_CONTINUITY_ENABLED=1` on the self-hosted Core with the established
installation, Studio release pins and owner-reference key. Use these additional absolute paths:

- `STUDIO_RELEASE_CONTINUITY_PUBLIC_KEY_FILE` points to the independently pinned final
  issuer RSA public key. It is separate from the online decision key.
- `STUDIO_RELEASE_CONTINUITY_TRUST_FILE` contains the exact trusted numeric
  `seller_id`, `repo_id` and `github_repository_id` as a JSON object.
- `STUDIO_RELEASE_CONTINUITY_STATE_DIR` is a private directory owned by the Core runtime
  user, mode `0700`. Keep it and the earlier trusted configuration with the installation's
  backups. The directory is outside public assets and version control.

On the receiver, stop dispatching the Studio schedule by unsetting
`STUDIO_RELEASE_MTLS_ENABLED` **in Beat only** and restart Beat. Keep the existing worker
and other Beat schedules. Wait for already queued Studio tasks to finish or expire and
verify that no Studio refresh is still running. Leave the existing mTLS settings available
to the private Core command. During cutover, pause Studio authoring and finish the
following transfer while the paid release and both verification services are reachable.

```sh
umask 077
python -m src.core.services.studio_release_continuity proof SHOP_ID VERSION > proof-and-anchor.json
jq -er .proof proof-and-anchor.json > installation-proof.signed
jq -er .online_decision proof-and-anchor.json > online-decision.signed
```

The command obtains one fresh online confirmation and checks the actual saved publication
and current owner before signing the proof with the installation certificate's RSA key
of at least 2048 bits. If the installation uses a different key type for ordinary mTLS,
coordinate the registered certificate change with the issuer before cutover.
Transfer the two files over an authorized private channel. The issuer independently checks
the perpetual purchase, paid release, publisher, installation and publication and confirms
cessation before issuing the final permit. Complete this exchange within the proof's
one-minute validity. With the schedule still paused, install the returned permit locally:

```sh
python -m src.core.services.studio_release_continuity install SHOP_ID VERSION < final-permit.signed
```

Core verifies the final issuer, exact publication, assignment, shop, installation, owner
revision, purchased release and the latest stored signed online observation. A concurrent
later observation invalidates the permit and requires a fresh reviewed transition. A
failed transition leaves the ordinary online checks and their existing deadlines
authoritative. Repeating the identical valid import is safe. An older import cannot replace
a higher locally installed sequence. Losing contact or passing the 24-hour online display
bound does not install a permit.

Use the same installed renderer and keep the original release pins. A final permit grants
no access to a new release, a new shop, a new assignment, a different installation or SaaS.
The local owner check and any recorded denial or refund still apply. A disconnected host
cannot learn of a later remote refund. A complete rollback of both the trusted PostgreSQL
and local state backups cannot be detected locally. Keep credentials, proofs and permits out
of shell history, proxy logs, browser responses and public archives.

## Editing and restoring a retained release

Changing the configured latest release keeps an already published Studio design on its
original release and asset. Leave the installed release in the trusted pins while the
store uses it. The private Studio editor reports the latest release separately from the
license for the published release. Design updates use the published release while its
exact right is valid. On-prem mTLS continues to check the pinned installation release.

Use Studio's publication history to restore a saved Studio design, including after
switching to the standard storefront. A restore checks the original publication,
release, assignment and current owner again. It requires explicit confirmation and a
matching current publication version. The owner can still see historical entries whose
release is unavailable, expired or revoked.
