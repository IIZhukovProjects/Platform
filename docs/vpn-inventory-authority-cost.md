# VPN inventory authority checks

Relay inventory validates a configured paired transport before exposing its peer
context. The context check and the private endpoint-envelope path share
`TransportCredentials.checked_delivery`: current topology and incarnation, live
host/agent identity, configuration generation/revision, delivery lifetime and
latest sequence, and all prepared credential metadata remain mandatory.

`checked_context` returns only public peer identities. It neither decrypts keys
nor replaces a configured receipt with health evidence. It requires an existing
authority transaction, checks the requested allocation/incarnation, and performs
one complete pair check. Endpoint envelopes additionally require an explicit
owning node; a missing node cannot select the foreign endpoint's private keys.
No authorization result is cached across calls or transactions.

Previously, `RelayDelivery.link_context` called `current` before locating the
paired batch and then repeated `current` inside endpoint authorization. The
context path now locates the current-generation batch, verifies both configured
receipts, and performs the complete checked-delivery validation once.

This reduces duplicate database work while preserving existing lock modes and
transaction boundaries. It does **not** solve general contention on the shared
network authority lock. Inventory timings must distinguish SQL work from waiting
for that lock; lower query counts alone do not prove lower end-to-end latency.
Validate queue/receipt latency and actual HTTP routing before claiming recovery.

## Independent receipt writes

Transport, relay and WG-forward ACKs use a separate receipt transaction. They
take the shared network authority lock and shared row/credential checks, while
locking the exact receipt row `FOR UPDATE` **before** reading its prior JSON.
That transaction commits its one receipt update. It never uses the pure-read
rollback path, issues permissions, changes configuration, or reveals keys.

Grant issue/withdrawal/configuration keep their exclusive network lock. Agent,
host, workload and account changes must still wait on the checked shared row
locks. A user-owned transport ACK also holds the shared identity lock, excluding
logout and role/session changes through commit. Lease checks and exact native
receipt validation remain inside the transaction.

Independent receipt rows can now be checked and committed concurrently without
excluding all inventory readers. Two endpoints updating one transport receipt
serialize their JSON merge, as do repeated/conflicting ACKs of one job. Real
PostgreSQL regression tests exercise overlap, revocation after either/both ACKs,
paired JSON updates, conflicting immutable receipts and concurrent logout.
Readers of the exact locked receipt may still wait for its commit; this change
does not promise zero contention or transfer live TCP state between proxies.

Regression coverage includes no private-key reveal, one current pair check,
wrong/boolean incarnation, agent revocation, archived/rebound/replaced
credentials, expiry, an unconfirmed superseding pair, and missing endpoint
identity. Existing real PostgreSQL cases retain final-ACK/revocation exclusion.
