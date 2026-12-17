# Test a storefront entitlement offline

Core 0.1.45 supports an operator-installed right to the bundled Studio Pro
storefront template in on-prem installations. Use this workflow with a
synthetic purchase. Core checks the right and serves an existing
`appearance-v1` layout. It does not import HTML, scripts, stylesheets,
application packages or URLs. A standalone storefront remains unavailable
in the editor.

## Install the trusted inputs

Provision these values in Core and in a separate operator process that runs
the import command.

| Variable | Example or purpose |
| --- | --- |
| `INTEGRATION_ACCESS_MODE` | `on-prem` |
| `STOREFRONT_ENTITLEMENTS_STATE_DIR` | `/var/lib/1sell-storefront-entitlements` |
| `STOREFRONT_ENTITLEMENTS_PUBLIC_KEY_FILE` | `/etc/1sell-entitlements/publisher.pem`, the pinned RSA public key |
| `STOREFRONT_ENTITLEMENTS_PUBLISHER_ID` | Publisher identity verified separately from the package |
| `STOREFRONT_ENTITLEMENTS_INSTALLATION_ID` | The installation's lowercase, canonical UUID |
| `STOREFRONT_ENTITLEMENTS_CARD_FILE` | Optional absolute path to the operator-approved Studio Pro card for a newer release |

Store the issuer public key and installation ID outside the purchased
document. Verify the key independently with the trusted publisher. The
key must be RSA with at least 2048 bits. Provide the publisher's matching
private key only to the publisher.

Make the state directory owned by the operator who runs the import
and grant the Core process read access through a separate group. A
setgid directory with mode `2750` and state files with mode `0640` work
for that setup. Use trusted absolute paths and regular files. Mount the
state directory read-only into the Core service and read-write into
the operator process. Initialize once on a fresh instance, then import the
signed purchase document through stdin.

```sh
python -m src.core.services.storefront_entitlements init
python -m src.core.services.storefront_entitlements import < storefront.signed
```

The importer verifies the signature and checks the publisher, installation,
shop, purchase, Studio Pro version and SHA-256 of the entire approved card.
It records the signed bytes, sequence, terminal state and document digest in
the operator-owned `state.json` under an exclusive lock with an atomic
replacement. An exact replay is safe. A later sequence must preserve the
license, purchase, shop and paid deadline. A newer template release requires
an approved local card and a document signed for its exact version and hash.
Changing the card at an existing version or downgrading an installed version
is rejected.

For a new Studio Pro release, validate the data-only card against the bundled
catalog schema, install it at the configured card path and import the newer
document. A card with the bundled version must equal the bundled card. Use an
atomic replacement in the mounted directory when updating a local card.
For a synthetic refund, import the signed terminal document. A valid
terminal document can record the revocation after the operator removes the
card. An active document cannot reopen a revoked right. Without a replacement
or revocation document, each authorization window ends at most 24 hours
after issuance and never after the purchase expiry.

Keep the state directory, including `.initialized` and `state.json`, with
the installation's trusted backup. Restore the newest state and verify its
watermark before resuming imports. A missing journal in an initialized
directory cannot be silently reinitialized. Treat the trusted state and
configuration as part of the operator's recovery boundary.

## Seller and buyer behavior

The authenticated shop endpoint
`GET /api/v1/seller/shops/{tenant_id}/appearance/storefronts` returns the
optional `selectable` flag on a commercial template in configured on-prem.
Only `true` authorizes its exact ID and version. Free template rules remain
the same, and standalone cards cannot be selected. SaaS and on-prem without
configuration omit the flag.

Draft, image upload, publication and restoration verify the same right.
An unavailable version returns `422 appearance_storefront_unavailable`.
An expired, revoked or damaged right makes public
`GET /api/v1/meta/appearance` use `layout: standard`. The stored appearance and
publication history remain available. A seller can select a free template or
clear the pair. Catalog and order access do not depend on templates.

The private shop access endpoint
`GET /api/v1/seller/shops/{tenant_id}/access` reports server compatibility
only after successful shop authorization. Its
`extension_compatibility` object contains three strings.

```json
{"core":"0.1.45","connector_api":"1","appearance":"appearance-v1"}
```

Use these strings to evaluate the extension's declared compatibility range.
Older Core responses, including 0.1.44, can omit the object. An absent value
does not establish compatibility. The compatibility object does not grant
access or install an extension.

## Exercise a free connector in isolation

The MIT [example connector](https://github.com/msrv-1sell/1sell-connector-template)
processes a local JSON fixture and uses the existing Jobs and order APIs.
Use one disposable on-prem database with a single active synthetic shop
`default`. Keep Core and the worker on an isolated local transport and block
outgoing traffic. Setup and the worker need no provider credentials.

1. Insert the fixture product and stock an offer with ID `example-offer`,
   a regular price and warehouse `main`. Use a synthetic on-prem
   `API_KEYS` data key with `readwrite`. This legacy data key is scoped to the
   disposable instance, so do not share the instance with other shops.
2. With temporary operator access, issue a separate store-bound
   `connector:example` key for Jobs and enqueue a `pull_orders` job for
   `default`, channel `example` and payload
   `{"source_ids":["sample-order-1"]}`.
3. Install the trusted SDK and worker offline. Give the worker
   `CONNECTOR_JOB_KEY` for Jobs and `CONNECTOR_CORE_KEY` for order data. Run
   the worker against this Core and the package's local fixture.
4. Check that the job succeeds, a second run is idle and the order exists
   once. Check that the data key cannot claim jobs and the Jobs key cannot
   use the order data API. Keep the existing payment and shipping switches off.
