# VPN authority reader contention

Live investigation on 1 December2026 followed successful VPN application5b0e8e5
rollout and migration0005. An external existing QA WireGuard client completed its
public UDP handshake but Internet requests timed out. Route readiness fluctuated.
This is not full VPN traffic acceptance.

A live read-only profile measured68 SQL statements/2.094 seconds for a relay
authorization and26 statements/3.563 seconds for a WG forwarding authorization;
1.893 seconds of the latter was the global authority advisory lock. Assigned
FI agent control, with direct fallback disabled, took4.073 seconds initially and
0.765 seconds on the next capability read. These samples establish contention
and repeated authorization cost, not the sole cause of every delivery failure.

## Change

Transport controller inventory/status, relay inventory/status and WG forwarding
inventory/status/authorization now opt into the existing shared authority read
scope. WG delivery and durable job row locks honor that scope. A transport status
request that creates a probe retains the exclusive scope.

No network-boundary guard, expiry, generation, revocation check or final ACK is
removed. No authorization is cached between requests or transactions. Publishing
policy, issuing/withdrawing permissions, reading audited private keys, creating
probes and acknowledging receipts retain exclusive authority transactions.

## Verification

The complete network suite passed407 tests; three real TLS tests were denied
local socket access by the sandbox and subsequently passed outside it. There
were19 optional skips. The isolated PostgreSQL17 suite passed22 tests, including
all seven changed reader paths: a second reader completes while another shared
reader is open, a writer remains blocked until that reader exits, and a workload
revocation is rejected by the next read. Existing PostgreSQL delivery/ACK and
secret/final-token revocation tests also pass.

Live acceptance must still measure operation latency and stable WG/HTTP traffic
after API/VPS-worker replacement. Local tests and a green build are not evidence
that the external client route is fixed. Keep the prior image, preserve advanced
permission floors and perform the same bounded rollout/watchdog procedure.

## Follow-up: node/session reads and public verification keys

The December 2 follow-up moves immutable node and WG session job authorization,
status, and cached dispatch reads into the same shared authority scope. Submission,
first dispatch persistence, private key delivery, audit writes and final receipt
acknowledgements retain their exclusive transactions.

Controller configuration previously derived public verification keys by revealing
and auditing the same private signing key on every refresh. A bounded process-local
LRU now retains only the public PEM, keyed by secret reference and immutable
version. Concurrent misses derive it once. Each configuration response still
revalidates controller authority, configuration revision, active credential status,
empty user bindings, reserved purpose and current version after key lookup.
Revocation or version changes therefore deny a response even with a warm cache.
Private signing material and positive permissions are never cached by this change.

Additional regression cases cover six node/session readers under concurrent
PostgreSQL authority locks, cached reads after workload revocation, concurrent
public-key derivation, and denial for archived, rebound, superseded or incorrectly
purposed credentials. Live traffic acceptance remains a separate release gate.

## Follow-up: history projection and pure-read completion (December 2)

The live `18e18c1` VPN app / `6f39158` Core still failed the 30-second relay
cadence gate: maximum measurement gaps were 37.312 seconds on Core and 57.285
seconds on217. Splitting producer loops did not fix that result.

A read-only profile of relay inventory took3.676 seconds /364 SQL statements.
The history table contained1194 deliveries for five historical components, with
about12MB of view/plan/context/ACK payload. Inventory previously transferred all
of it just to discover removed component identities. The candidate ranks only
ID/component/generation/sequence, excludes configured components, and joins the
first row per remaining component to fetch node/plan metadata. It preserves the
former oldest-generation/oldest-sequence choice and durable retirement targets.
Current delivery validation, receipt freshness and withdrawal rules are unchanged.

The same investigation found another cost: shared authority reads could retain
their locks while COMMIT waited for WAL durability. In60 short lock snapshots,
43 had waiters;22 shared-holder observations were at COMMIT waiting for WALWrite
or WalSync. The maximum observed transaction age was3.961 seconds. This is a
bounded sample, not a complete attribution of every slow job.

The candidate ends explicitly non-mutating authority transactions with rollback,
after all checks have completed. PostgreSQL FOR SHARE/advisory locks remain held
through the complete check; no check is skipped or reused across transactions.
Writers, probe creation, private delivery/audit and final ACKs keep commit and
exclusive authority as before. Rollback releases transient read locks without
requiring durability for a result that persisted no records. No global PostgreSQL
durability setting, permission TTL, health TTL, fence or task journal is changed.

A separate diagnostic process evaluated the candidate against current data;
the running API was not patched. Component identities/roles/desired flags were
unchanged. Sequential elapsed times were2.893s baseline,4.192s history-only and
2.759s history+read-completion under varying contention. These are not a
controlled throughput benchmark and do not prove the cadence fixed. The local
targeted regression suite passed151 tests, with21 optional PostgreSQL skips.
The separate PostgreSQL17 run passed75 tests, including row/advisory exclusion,
concurrent complete readers and denial after revocation, with the candidate
modules verified by hash. Its owned temporary containers/network were removed;
production databases and existing services were unchanged. A normal audited
runtime rollout and a new cadence/route test remain separate gates. The active
deployment remains Core6f/VPN18e until that rollout.

## Observation writer lock-order inversion

The3518ea2 rollout was committed for API/VPS, with direct DB preserved and its
maintenance lease released. A subsequent302-second complete HTTP path check
still failed: at least one path existed in16/61 samples, both in6/61. Recent
transport pairs included `OperationalError`; the control PostgreSQL log had23
deadlock events in20minutes. Sanitized wait graphs identified a row-lock cycle
between `control_hosts` and `vps_agents`, rather than merely advisory-lock delay.

Full transport/relay authority locks host→agent. `queries.write_snapshot` locked
agent→host when recording routine VPS observations. A reader holding the host
could wait for the agent while that observation writer held the agent and waited
to update the host. This aborts a check or observation and contributes to missing
paired proofs and stale node observations.

The candidate acquires the single target host row before the agent in
`write_snapshot`, matching the existing authority/enrollment order. It retains
all obsolete-generation/revocation checks and the credential/previous-observation
compare-and-swap before writing. It does not broaden a lock to unrelated hosts.

Two real PostgreSQL regressions pause complete transport/relay authority at its
agent lock after it holds the host, start the actual observation writer, confirm
that writer is blocked using `pg_blocking_pids`, and then release the reader.
Both reproduced `psycopg.errors.DeadlockDetected` against3518 before the fix.
The first harness attempt had a fixture API error and is not deadlock evidence;
the corrected baseline reproduced the actual cycle. Each isolated database and
owned container/network was removed after testing. The fixed candidate passed
both previously failing cases and all50 selected real-PostgreSQL authority,
revocation and observation tests;108 local tests also passed (19 optional PG
skips). A normal bounded VPS-worker-only rollout and a new complete-route/deadlock
measurement remain required before claiming a live fix. API code paths do not
call `write_snapshot`; the existing API container need not be restarted.

Before activation, a third PostgreSQL test exposed an additional cycle with a
direct `observe_agent` receipt. That receipt already holds the agent row and its
observation INSERT needs an FK KEY SHARE lock on the host. A snapshot holding
host FOR UPDATE and waiting for that agent would deadlock it. Candidate7bac3f0
was built but never activated. The final candidate uses FOR NO KEY UPDATE for
the snapshot's host lock (`with_for_update(key_share=True)` in SQLAlchemy).
Only observation/updated-at metadata changes; this lock still excludes authority
FOR SHARE, metadata updates and host deletion, while allowing the referential
KEY SHARE needed to finish the existing receipt. The third baseline test
reproduced DeadlockDetected before this refinement. The refined candidate passed
all51 real-PostgreSQL tests together, including all three reproduced concurrency
cases, plus108 local tests (19 optional PG skips). Its owned QA containers/network
were removed. The final image and worker-only rollout still need live validation.
# Repeated transaction-level authority locks

`authority_advisory_lock` remembers successful acquisitions within the exact
SQLAlchemy root transaction. Repeating the same shared lock, or requesting a
shared lock already covered by an exclusive lock, needs no additional database
roundtrip. A shared-to-exclusive upgrade still executes in PostgreSQL. All locks
remain transaction-level; authorization rows and current revocation state are
still read on each guard invocation.

The cache holds only a weak reference to the root transaction and cannot carry
authority across commit, rollback or connection-pool recheckout. Acquisitions
and upgrades inside SQLAlchemy savepoints are not cached, since rolling back a
savepoint can release them while its root remains active. Failed acquisitions
are never recorded. As before, authority operations require transactional
connections, not autocommit or manually managed SQL transaction/savepoint commands.

Real PostgreSQL checks cover repeated acquisition, writer exclusion until
completion, upgrades, savepoint rollback, lock timeout and pool recheckout.

## Idle infrastructure scheduling

Infrastructure worker ticks call `schedule()` before claiming queue work. The
claim/heartbeat optimizations do not cover that call. `schedule_pending()` now
performs a metadata-only negative preflight outside the catalog writer lock. It
recognizes due enabled backup policies and eligible stale cluster observations,
including active/unknown-operation barriers and external connection availability.

A negative hint can defer concurrently appearing work until the next tick. A
positive hint closes its read connection and runs the existing complete
exclusive scheduler transaction unchanged. Backup policy advancement, cluster
generation changes, idempotency and concurrent enqueue serialization remain on
that authoritative path. No execution permission comes from the hint.

PostgreSQL regressions cover idle cases under a shared catalog lock, real work
blocked by that same lock, concurrent scheduling, and cluster/policy changes
between the hint and the locked recheck. They also cover due policies on inactive
clusters, which must still advance their schedule without issuing a backup.

## Inspection worker startup

Transport and relay inspection jobs reference an existing immutable grant and
enrollment. Worker startup skips `ensure_agent` for those probe references;
calling it on an existing agent otherwise requests `FOR UPDATE` before the
typed dispatcher's shared authorization checks. Ordinary jobs and transport/relay
configuration jobs retain their existing preparation path. The global
`ensure_agent`/`get_agent` behavior is unchanged.

The probe marker only selects whether to attempt initialization. It grants no
authority: dispatch still validates the exact stored job, probe, current agent,
scope, credentials, lease and deadline before I/O and before ACK. Real PostgreSQL
tests execute the complete worker/typed dispatcher with a simulated native
endpoint under an existing shared agent-row lock. Revoked or absent agents and
forged probe references send no native request; inspection cannot create a missing
agent record.

## Idle access-result retention

Every data-access worker tick performs result cleanup before claiming work. A
plain metadata query now checks for an expired non-null result before entering
the catalog writer transaction. The read connection closes before that writer
path, whose original expiry predicate is evaluated again under exclusion.

Idle ticks, cleared results and unexpired results no longer acquire an exclusive
catalog lock. Actual erasure retains the same input/result removal and
`resultAvailable` change, without changing job status or retention policy.
PostgreSQL regressions cover the complete idle worker tick, exclusion during
actual cleanup, repeated idle cleanup, and a concurrent extension of expiry
between the preliminary query and the writer recheck.

## Caller failure versus management-route failure

Agent request authority failures are classified by the exact exception raised
inside the current checkpoint/authority callback. Context-local capture is reset
after each request and nested resolution; exception classes and exception objects
are never permanently marked. A transport-shaped exception from an authority
callback must not trigger network retries or alternate management gateways.

A denied caller may retain the same active, previously verified physical SSH
tunnel. This preserves neither permission nor an expired identity proof: the next
caller still resolves current assignments/fingerprints, verifies expired identity
evidence, and runs all existing before-I/O, post-response and ACK guards. New
unverified tunnels are disposed on denial. Changed routes, actual identity or
network failures, and revoked management assignments still invalidate the cache.

Tests distinguish genuine route failures from caller failures even when both use
the same exception class, verify payload suppression, fresh checks by the next
caller, cancellation after identity verification, stale/new tunnel disposal, and
context reset across nested scopes and threads.

## Typed delivery startup through the real operation registry

Transport, relay and WG-forward deliveries require existing enrollment. Neither
worker preparation nor the generic operation registry may bootstrap an agent for
these jobs. The registry retains its detached/revoked-agent preflight, using a
non-mutating existing-row read; the typed handler still checks exact stored job
provenance and current scope under ordered locks at every external boundary and
at final acknowledgement. Configure retains exclusive key delivery/audit locks.
Other operation definitions keep their existing bootstrap behavior.

The original inspection startup regression replaced `worker.run_job` and therefore
missed the second `ensure_agent` in `JobDispatcher.execute`. It now executes the
real registry, substituting only native transport in the typed handler. Before the
fix all eight inspection cases failed: six waited behind an agent shared reader,
and two recreated a deleted enrollment. All eight pass after the change. Additional
full-registry configure cases cover all three delivery families, valid delivery,
missing/revoked enrollment, and forged input. No missing enrollment is recreated.

## Negative measurement-age preflight

Transport inventory previously revalidated controller, endpoint identities and
all credentials before rejecting an already expired native measurement. A shared
catalog writer could therefore delay a known-negative health read. The new
preflight rejects expired or malformed measurement ages before credential checks.
It only returns no health; a fresh-looking age still requires the full original
current authority and exact receipt validation. Expiry is checked again after
those checks, and neither the measurement TTL nor in-flight-probe policy changes.

PostgreSQL regressions hold the catalog writer while reading expired/malformed
measurements, and verify that fresh measurements still wait for that writer and
observe credential revocation. A fresh forged receipt cannot become healthy, and
expiry during the full check still invalidates health.

## WG inventory pair reuse

WG forwarding inventory now uses the same transaction-bound public pair context
as relay inventory. A selected ingress/exit pair shared by multiple WG deliveries
is validated once per inventory read while its existing network, credential and
endpoint mutation barriers remain held. A new read validates it again. The cache
retains the original transport deadline and never contains keys or health proof.

Configure, dispatch, fresh per-I/O checks and final ACKs keep uncached validation.
PostgreSQL regressions verify one check for the shared pair, fresh checks on the
next inventory and on each job authorization, plus serialized agent revocation,
credential archival and replacement intent with visibility in the next request.

## Idle management-channel renewal

The management-channel maintenance tick now first reads due metadata without the
network writer lock. An empty tick, disabled automatic renewal or a list containing
only expired leases returns its negative result without taking that writer lock.
The read connection closes before the original exclusive renewal path is entered.

A possible live candidate is listed again under exclusion and still needs current
route/agent/key authority and exact paired native receipts. Expired permission is
never revived. PostgreSQL cases cover concurrent readers during idle/expired ticks,
real renewal exclusion, revocation or expiry between hint and writer, two replicas
creating only one renewal, and a one-connection pool.

## Atomic private signing-key reads

Discovery reads the proxy signing credential and records the private read in
one exclusive secret-catalog transaction. Both purpose/version checks and the
existing reveal audit share the same explicit connection. This avoids separate
writer-lock reacquisitions and a nested pool checkout. It does not cache private
material or turn a private read into shared authority.

Crypto validation runs after this transaction commits, so a successfully
decrypted but invalid key still has a durable read audit. Discovery retains its
separate final checks of workload, catalog, session, revision, current path,
credential and expiry before returning a signed admission. Concurrent changes
can run after the atomic key read; they must still prevent admission when the
final guard observes a revoked or expired permission.

## Infrastructure worker permission preflight

The cluster lookup and `DataService._require` in the infrastructure worker use
a dedicated shared catalog transaction. PostgreSQL marks this transaction read
only; it contains no job updates, secret reveals or native I/O. Concurrent
catalog mutations still require exclusive authority and wait for this read.

Job claims, checkpoints, mutations, observation updates, completion and their
existing fences retain their original transaction paths. This change only
removes an unnecessary exclusive waiter from the preliminary permission check.

## Per-node WireGuard outbox appends

Creating a WG forwarding intent appends immutable outbox, queue and audit rows;
it does not change the checked network or secret catalog. It now freezes those
catalogs with shared authority and allocates the next intent sequence under an
exclusive lock for that node. Different nodes can progress together. Validation
holds the corresponding shared node lock before checking the latest intent, so
a newer intent for the same node cannot appear during a completed validation.

Lock order is network, catalog, then node. Node keys use a distinct bigint
namespace below route-session keys. The explicit append transaction commits its
rows; the ordinary pure authority reader intentionally rolls back and must not
be used for these writes. Policy changes, withdrawals and configuration mutations
retain their exclusive network barriers. All account, controller, link, secret,
freshness and native receipt checks remain in place.

Deploy updated validators in the control worker before enabling shared appends
in the API. Confirm the worker deployment before updating the API, preventing a
worker rollback timer from restoring an older validator under the new writer.
Rollback in reverse order: API writer first, then worker validators. Fresh
installations use one source revision across both roles.
