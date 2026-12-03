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

## Negative relay readiness preflight

Route readiness can reject a component before reading its full authority graph
when its latest grant is expired or has no usable configured/health receipt.
`has_health_candidate` is a negative-only hint. It reads probe/job status without
job locks, so it cannot invert the existing scope/host/credential/job lock order.
It returns no deadline, token, permission or reusable positive evidence.

A positive hint still runs the original scope and complete plan checks, followed
by the original locked health read and current clock checks. Expiry, revocation,
TLS retirement and a newly failed probe between the hint and those checks deny
the path. No previous intent or proof is resurrected. An unusable proxy also
skips the exit component which cannot complete that path.

PostgreSQL tests verify these interleavings, absence of job locks in the hint,
and preservation of the final shared status lock. Unconfirmed/configured-only,
expired and failed proofs require no full authority/key lookup to reject them.
Runtime timings must still be measured separately from lock waiting; a faster
negative decision is not evidence that an HTTP route is available.

## Idle catalog queues

Project scheduling and project, data-access, infrastructure and documentation
claims first perform a read-only existence check. A definitely empty queue returns
without requesting the exclusive catalog/secret advisory lock. The existence
connection closes before entering the original writer transaction. Positive
checks still enter that transaction and repeat the original selection, lease,
fencing and resource exclusion logic; a positive precheck never grants a claim.
Work committed just after an empty check is picked up by the next ordinary poll.
An unresolved infrastructure outcome alone is left untouched; when queued work
appears, the original per-cluster unknown-outcome barrier still applies.

Real PostgreSQL tests hold the shared catalog authority lock while all five idle
polls complete. They also verify that actual project claims wait for that lock
and that an unknown infrastructure outcome continues to block later work for
the same cluster without being rewritten or replayed.

## Reusing locked public pair metadata within relay inventory

A PostgreSQL relay inventory may reuse one fully checked public pair context
within its existing pure authority transaction. Its network advisory lock fences
configuration, allocation, credential preparation and new intents. The first
complete check holds both host/agent row locks and the secret advisory lock,
so endpoint identity changes and credential changes cannot cross reuse. The
context contains public peer identity only. Each lookup checks the original
transport expiration against the current clock and returns a deep copy.

The resolver is bound to the exact connection and transaction object and rejects
reuse after either changes. It never caches caller/controller scope, health
receipts, final readiness, failed checks or any result between HTTP requests.
SQLite retains the original path. Write/ACK paths continue their complete checks.
Real PostgreSQL tests verify that agent revocation, secret archiving and a new
transport intent wait for these existing barriers, and that the next read sees
the mutation. Expiry, boolean incarnations, result mutation and transaction
boundaries have separate coverage.

The infrastructure precheck also treats a queued operation as non-actionable
when its cluster already has a running or unresolved operation. Any expired
running lease remains actionable cleanup and enters the original writer path.
The precheck never resolves unknown outcomes, replays a native action or claims
a job; a positive result only enters the original transaction and rechecks.
Actual work and expiry cleanup still retain catalog writer exclusion.

## Infrastructure claim and heartbeat bookkeeping

Infrastructure claim/heartbeat transactions commit only their queue-row updates
while holding shared catalog authority (721411) and an exclusive queue mutex
(721470). Concurrent claims and JSON lease updates therefore remain serialized,
while existing catalog readers can progress. Every existing exclusive catalog
mutation still excludes these operations; other infrastructure operations,
including checkpoints, finish, cluster changes and audit, keep their original
exclusive transaction. SQLite retains BEGIN IMMEDIATE. The read-authority marker
is scoped to the bookkeeping transaction and is restored on completion.

The full claim decision, lease-expiry classification and unknown-outcome barrier
are unchanged. A claim still performs no native work, and heartbeat still checks
owner, fence, running state and unexpired lease. Real PostgreSQL tests cover six
simultaneous claims under a shared catalog reader, one winner, accepted current
heartbeat, rejected stale fence, and exclusion by an exclusive catalog writer.

## Assigned management route discovery reads existing enrollment

AgentControlRoutes reads the existing target/gateway enrollment using SELECT.
It no longer calls ensure_agent, whose FOR UPDATE serialized these metadata
reads against the shared agent-row locks of native authorization. Neither old
nor new discovery retains its enrollment read lock after the lookup returns.
Current request guards, fresh route/credential fingerprints, native identity
verification and record_verified rechecks remain unchanged. Missing enrollment
is rejected instead of being initialized as a side effect of discovery.

A real PostgreSQL regression holds shared locks on both agent rows while route
discovery completes. Additional checks reject initialization/mutation attempts
and verify that the discovery query set contains no row write locks. Existing
withdrawal, credential-rotation and wrong-identity scenarios remain required.

## Assigned management identity proof commits

record_verified changes only one route's verified identity/generation/deadline.
It therefore shares network authority and locks that exact route row before
reading/updating it, using the existing receipt transaction. Configuration/pool
mutations still hold exclusive network authority. Target/gateway host rows and
agent rows are locked FOR SHARE in sorted order before the final checks, so
credential rotation and native-agent revocation cannot cross proof commit.
No private key is revealed/audited inside this scope, and verification expiry
retains its existing bound.

Real PostgreSQL tests cover concurrent authority readers, two independent route
receipts, serialization on one route, pool withdrawal, target/gateway credential
rotation and agent revoke. Old proofs cannot update the deadline after any
relevant mutation. This reduces an unrelated global writer dependency; actual
HTTP/WG traffic still requires separate end-to-end acceptance.

Discovery now checks observed candidate exits and assigned proxy-to-exit paths
before loading native transport and HTTP relay proofs. This is a negative-only
shortcut inside the existing network writer transaction. Workload, catalog,
binding and saved-session ownership checks still run first. A possible observed
path continues through the complete current proof, credential, policy and final
issuance checks; no health deadline or permission is extended. Tests cover missing
exit/family/target/proxy/link, absent session precedence, and observed candidates
with absent native transport or relay proof.

Native probe creation now shares network authority while locking only its parent
transport batch or relay delivery before choosing the next probe sequence and
idempotency result. Controller scope is checked before looking up that parent.
The transaction also holds catalog/secret shared authority and live identity,
host and agent row locks. It appends immutable inspection jobs and pending probe
rows only; it neither reveals keys nor creates positive health or traffic grants.
Configuration, withdrawal and grant issuance keep their exclusive network path.
Real PostgreSQL checks cover independent parents/readers, same-parent concurrent
idempotency and sequence integrity, and blocked-then-effective workload, config,
agent and secret revocation. Probe TTL and measurement age are unchanged.

Privileged maintenance may resume the same immutable transport configure jobs
only with fresh absence evidence from each canonical running-agent journal.
Recovery freezes current network/catalog authority, locks all selected jobs in
sorted order, and revalidates current controller, targets, secrets and intent
lifetime on that same connection. It rejects ambiguous native outcomes, stale
snapshots, changed queue ownership/fences, applied authority and expired intents.
It only returns eligible preflight failures to the ordinary queue, retaining task
IDs and emitting per-operation audit records. It never writes a native ACK or a
new grant, and unrelated infrastructure jobs are outside this recovery path.
