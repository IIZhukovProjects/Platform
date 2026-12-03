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

Regression coverage includes no private-key reveal, one current pair check,
wrong/boolean incarnation, agent revocation, archived/rebound/replaced
credentials, expiry, an unconfirmed superseding pair, and missing endpoint
identity. Existing real PostgreSQL cases retain final-ACK/revocation exclusion.
