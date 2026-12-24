# Stock reconciliation for an isolated UNF profile

Stock imports accept absolute quantities. An old UNF export can otherwise
overwrite the reduction Core applies after a checkout consumes reserved stock.
The guard is scoped to a single stock row, tenant, and verified UNF source.
It has no registrations on installation. The public stock request and
idempotency contract stay the same. Apply migration `0094_unf_stock_reconciliation`
before starting this Core. For custom PostgreSQL grants, give the Core runtime
`SELECT`, `INSERT` and `UPDATE` on `unf_stock_guards` and `unf_stock_movements`.
The tenant policies limit both tables, including when a runtime role has a
broader `DELETE` grant. A normal import still uses the same role and API key.

An authorized server-side process can opt in using
`UNF_STOCK_GUARD_ENABLED=1` in SaaS and the reconciliation service in
`src/core/services/unf_stock_reconciliation.py`. It must confirm the
baseline quantity and independently verify the UNF source. It calls
`enable` inside the tenant database transaction for an existing stock row.
There is no public writer for this configuration, no automatic binding and
no new UNF client protocol in this phase.

A regular absolute snapshot may retain the quantity or lower it, including
an explicit zero. A higher amount returns the indexed batch error
`unf_stock_reconciliation_required`. A replay of an accepted older
idempotency key can return its historical result without writing again.
A different key does not bypass the guard. Other stock rows, warehouses,
tenants, and ordinary self-hosted checkout keep their usual behavior.

Core records a movement when a held checkout becomes consumed under the
same stock lock. Core does not record an inventory movement for a released
unpaid hold or a monetary refund. The movement belongs to the registered
source and the order. The service retains the movement until an authorized
server-side source check confirms that UNF reflected it in its own inventory.
An imported unposted UNF document does not supply that confirmation.

The authorized process uses `inspect` to obtain the exact scope, current
revision, and outstanding movement identifiers. After verifying them in
the UNF journal, it calls `reconcile` with that revision, the same scope,
the confirmed movement identifiers, and the verified absolute balance.
A matching balance does not deduct the sale again. A new restock requires
another verified call at the resulting revision, with no outstanding
movements. The normal absolute batch remains unable to raise the amount
after reconciliation. Core cannot independently establish whether UNF gave
the source evidence. Do not expose this service as an endpoint that accepts
an assertion from the client. An old decrease can still hide available stock after a verified
restock. A source revision covering the snapshot and verified movements is
needed to reject both old increases and old decreases. The first stage allows
safe decreases, including zero, without that protocol.

`disable` refuses while there are outstanding movements. The guarded stock
row remains fenced after disable to protect it from delayed legacy writes.
Removing the environment setting prevents new operator operations and does
not remove the fence. Re-enabling requires a new `enable` call with the current
`expected_inactive_revision` and verified balance. Repeating the original
enrollment cannot re-enable a disabled row. Move an old source to a new profile only after its
delivery queue and credentials have been closed and a separate archive
procedure has been agreed. Migration rollback is available on an empty
guard schema and blocks after registration to preserve the evidence.

The active stock writers are the batch route, three seller catalog writes and
reservation settlement. The legacy `StocksRepository.upsert_many` has no
application entry point. Any new stock writer must use the same guard.
