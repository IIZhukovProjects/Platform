# Control inspection capacity

`PLATFORM_CONTROL_WORKERS` controls the total number of control consumers
(default 4, accepted 1–16). `PLATFORM_CONTROL_INSPECTIONS_PER_HOST` controls
concurrent immutable transport/relay inspections on one host (default 2,
accepted 1–8). These are independent bounds. Increasing consumers alone does
not raise the host bound. Apply identical settings to all control replicas;
PostgreSQL serializes admission, but differing replica settings would enforce
different ceilings.

The host setting does not change probe submission limits per parent, native
executor capacity, permissions, freshness deadlines, or resource fences.
Mutations remain mutually exclusive. Conflicting mutations exclude inspections
in both arrival orders; compatible typed operations retain existing sharing.
Queued conflicting mutations retain priority over later inspections.

Choose capacity from measured complete inspection service times, required
refresh cadence, and resource headroom. Queue age is not receipt age: a receipt
is measured during execution, but insufficient throughput leaves gaps between
fresh proofs. Use bounded runtime trials with rollback; verify actual HTTP and
native health continuously, not only successful queue completions. A higher
bound can worsen database contention and is not by itself a health fix.

A relay inspection can also overlap configuration of a different component on
the same VPS. Admission proves both registered outbox/job relationships, distinct
component IDs, the same controller, generation and revision, and configure-only
operations. Missing or forged references, floor changes, same-component work and
withdrawals retain exclusion. Native owner/instance locks still serialize actual
critical sections; full authorization and receipt checks remain at every I/O.
Only inspection versus configuration overlap changes; two writers never overlap.

Worker payload preparation also distinguishes public exit configuration from
private proxy TLS delivery. A fully authorized exit plan has no TLS credential
and can be projected under shared authority without any secret read or audit
write. Proxy configurations close that public snapshot and revalidate the exact
stored job, controller and plan under exclusive authority before decrypting TLS;
the private-read audit is committed. Never upgrade a held shared lock, trust an
unvalidated role hint, or carry a public preflight result into the private phase.
This changes metadata locking only, not native writer exclusion, permissions,
receipt freshness, revocation, retries or fail-closed routing.

Infrastructure health observation also shares this catalog with VPN authority.
Provisioner context, public administration connection and resource inventory
reads use shared, database-enforced read-only catalog transactions. Context
reads validate the current job owner, fence, status, lease and cancellation.
They close before private credential reads or native health I/O. Subsequent
effects must revalidate their own fenced write transaction; a read snapshot
does not authorize a later effect. Observation publication, job completion and
other mutations keep their existing exclusive catalog barrier.

HTTP ticket signing uses a separate audit-only secret read transaction. It
holds shared catalog authority, validates the protected key before and after
decrypting, and commits the usual reveal audit before crypto validation. Secret
metadata writers still exclude the read. The scope rejects metadata writes,
audit updates/deletes and raw or nested textual/DML statements; it cannot be
used as a general writer. This avoids turning every key read into an exclusive
catalog writer while keeping the key and final route-session transactions
separate. Receipt lifetimes, revocation and route selection are unchanged.


Public secret metadata lookup uses a separate shared catalog read transaction.
Cluster health observation consults that lookup even when its decrypted admin
credential is already cached, so treating it as an exclusive secret mutation
queues unrelated network inspections. The lookup retains its existing permission
projection and metadata-writer barrier, uses PostgreSQL READ ONLY, and rolls back
without a secret audit or private value read. Archive/version/binding mutations
and private audited reads keep their separate transaction contracts; no positive
authorization is cached between calls.


Controller transport/relay/WG inventories are non-authoritative status snapshots.
A long inventory formerly held NET/CAT shared barriers while projecting every
path; a queued legitimate catalog observation then blocked all later readers.
PostgreSQL inventories now authorize the controller under short frozen scopes
before and after a separate REPEATABLE READ, READ ONLY snapshot. Revocation or
controller generation/revision/location changes before the final check deny the
response. SQLite retains the prior transaction path.

Only this private projection scope suppresses shared row/advisory locks. It
clones SQLAlchemy Select trees rather than changing original statements, rejects
writer locks/DML/private secret-version reads/raw advisory SQL, and restores
connection flags/listeners/isolation after rollback. Command issue, native I/O,
ACKs, policy changes, discovery and route signing retain their normal frozen
authority checks. A snapshot can describe an old positive status after a key or
agent change; it cannot grant traffic, and a fresh command authorization must
reject that change immediately. Original probe/origin/grant deadlines are never
extended. Inventory status fields and per-request public metadata reuse remain
compatible with an unchanged world.


HTTP discovery projects readiness only for observed candidate pairs allowed to
the caller. After the private signing-key audit, the final frozen authority
transaction recomputes transport and relay proof only for the selected pair.
This skips unrelated component projections, not any selected-path check: latest
intent/negative floors, both native endpoints, original receipt deadlines,
controller/host/agent/credential validity, full proxy-plan peer context, origin,
negative observations, session ownership and protected signing key still apply.
No proof is carried across transactions and no deadline is extended.


Within a PostgreSQL frozen readiness read, proxy and exit validation reuse one
public pair-context check for each exact link/incarnation. The cache is private
to that connection/root transaction, retains original expiry and existing
network/catalog/host/agent/credential barriers, and is destroyed on return.
Component ownership, controller scope and fresh health/origin receipts are not
cached. The final discovery phase creates a new cache after the key-read gap.
SQLite and writer-authority callers retain uncached validation.


Immutable transport/relay inspections perform their full typed check before
every actual RPC and revalidate it inside the atomic ACK before any positive
receipt is stored. They defer only the redundant typed response hook to that
ACK. Generic/outer access guards and execution-lease checkpoints still run
after each response, including injected/overridden clients and control-route
resolution. Configure/withdraw/private payloads retain the default typed check
before and after I/O. Queued/running replies remain internal; the next poll is
fully checked. Failed/unknown/malformed replies cannot publish positive health.
The phase is passed per check invocation, so I/O initiated by an outer response
guard still runs all pre-request checks. No grants or freshness windows change.

Queue-only infrastructure completion

Infrastructure `checkpoint` and completion that does not change cluster phase
use shared catalog authority plus the existing private queue mutex. Exact-job
reads and writes additionally take a deterministic per-job advisory barrier in
the positive bigint range beginning at 2^62. A metadata lease check freezes its
job through the end of that scope; completion cannot cross it. This is not a
cached lease or permission, and collisions only serialize unrelated jobs.

A failed apply/restore still requires exclusive catalog authority. Its stored
action is checked in the first scope, that scope closes, and the complete
owner/fence/status/deadline check repeats in the exclusive transaction before
changing cluster phase. Claim hints cannot choose the weaker path. No queue
status, unknown job, lease duration, grant TTL or cluster placement is changed
by this source fix. This reduces catalog writer acquisition for queue-only
checkpoint/completion; it does not prove stable production VPN availability.

Inspection preparation and the actual I/O boundary

Transport/relay inspection dispatch projects an internal `InspectionReference`
from the exact stored job, parent, probe ownership, current controller and target.
It contains only the stored JSON grant. Its type explicitly does not mean that
credentials, topology, latest sequence or permission deadlines are current. Its
views are detached from one immutable JSON value; callers cannot mutate the
command through a dictionary alias. Configure/withdraw keep full initial checks.

Every HTTP/SSH boundary checks current diagnostic access: caller/controller,
exact stored job/parent/probe, original probe deadline, confirmed pinned native
target and the immutable command. This guard also applies to connection setup,
polls, fallback and nested I/O. It grants no traffic permission. Complete live
pair/topology/latest-plan/credential checks remain inside the atomic positive ACK;
all ordinary configure/withdraw/private delivery checks remain unchanged. Outer
response access guards and the execution lease remain active.

The native effect audit matched eight modules on all three assigned nodes.
Transport inspection requires its exact installed live grant; it can update
bookkeeping and restore permanent denial if guard coverage is missing, never
start/renew a channel. Relay inspection requires exact installed policy/layout,
process and listener identity; it records only metrics-socket/process bookkeeping.
Neither action opens traffic. An archived/rebound/replaced carrier key may leave
such a diagnostic measurable, but the complete atomic ACK must reject positive
readiness. Revoked caller/controller, changed target pin/identity/version or
expired probe still prevents even the diagnostic RPC.

A controlled immediate inspection now performs one complete traffic-authority
check in ACK, plus current diagnostic-access checks at each actual boundary.
The preceding implementation performed complete checks both before RPC and in
ACK (and again for each poll). No positive authority is cached, original health
measurement/deadline extended, or missing health reconstructed. Production
acceptance still requires the unchanged fixed real HTTP windows, streaming,
same-exit failover and the remaining end-to-end gates.

## Verify the chosen discovery candidate before loading other paths

Discovery first ranks current reported candidates with the unchanged route
policy. These hints grant no access. `verified_route` returns a choice only after
complete transport/relay/current-authority and deadline validation succeeds for
that pair. A failed edge is removed only from this request's candidate set and
the same selector is called again. Sticky foreign exit, drain, explicit rotation,
request-local failed-proxy hints and the existing sole-path recovery rule remain
unchanged. No pool or source ACL is expanded, and no direct fallback is added.

The initial authority scope no longer loads every healthy alternative when the
preferred path is valid. The separate private signing-key audit and complete
final selected-path revalidation remain unchanged. An expired or revoked route
cannot become ready merely from its reported state.

A controlled strict PostgreSQL fixture uses real stored configuration, PKI,
transport/relay outboxes and exact native receipt doubles (not real Internet
traffic). For two ready paths it measured 328 SQL calls before and 236 after;
with an explicitly simulated 5ms delay per query, elapsed time fell from 2.72s to
1.98s. A single ready path remains 236 queries. These are cost-model results, not
production latency or stable traffic acceptance. Failed candidates may require
additional checks; the optimization is not a promise of constant work for an
entirely unhealthy pool.

The optional `test_discovery_query_cost.py` writes bounded counts when both the
existing dedicated PostgreSQL test URL and `PLATFORM_DISCOVERY_PROFILE_OUT` are
provided. It never records credentials or SQL parameters. Separate regression
tests compare lazy and exhaustive selection across 1536 edge/session/policy
combinations, exercise a withdrawn preferred proxy with the same foreign exit,
and ensure an unrelated healthy authority graph is not loaded. Production HTTP,
streaming, failover and the remaining acceptance gates are still required.


## Single admission transaction

Managed HTTP discovery audits the predicted proxy signing key before entering
the session authority transaction. The prediction is metadata only. The final
transaction locks the workload and logical affinity, verifies the complete
current transport and relay path, checks the current protected signing reference,
saves the session and signs the ticket without releasing its authority guards.
A different verified proxy or key version closes that transaction, performs a
separately committed audited read, and starts verification again (bounded to
four attempts). Private material is request-local; no positive health or grants
are cached. The independent audit survives later discovery failure.

The strict PostgreSQL receipt fixture issues 136 SQL statements for one or two
healthy candidate paths, compared with 236 previously. With an explicit 5 ms
per-query delay the measured model is approximately 1.03 seconds rather than
1.99 seconds. This is a controlled query-cost model, not a production latency
claim. Revocation, original proof deadlines, sticky-exit and sole-path policies
remain mandatory, including after every signing-key read.

VPN discovery now reuses opted-in metadata reads within the same guarded root
transaction (or a read-only repeatable-read inspection snapshot). Configuration,
allocations, host/catalog/workload and secret metadata are copied on return.
Nothing survives the transaction. DML, raw SQL, a savepoint or a different root
transaction prevent stale reuse; signing keys, observations, health, deliveries,
sessions and access decisions are not cached. The network/catalog barriers must
already be held before guarded reuse is enabled.

The local PostgreSQL14 roundtrip model measures 107 statements per resolution
for one or two ready paths (previous single-admission implementation: 136;
earlier production implementation: 236/328). With 5ms simulated query delay,
the measured two-path execution is 0.91s. This is a local model, not a production
latency guarantee. Transaction invalidation and existing authority/revocation
checks are tested separately.
