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
