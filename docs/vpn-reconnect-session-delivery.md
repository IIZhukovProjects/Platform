# Typed WireGuard reconnect event delivery

Source candidate only; not deployed. The independent VPN root package implements
inference, private persistence and a bounded reader. Platform adds an assigned
controller-only path through its existing jobs/native-agent lane. No endpoint,
key material, HTTP body or arbitrary command is part of this event protocol.

## REST and queue contract

`POST /api/v1/network/internet/wg-session-operations` requires the existing
instance-bound controller workload identity and an Idempotency-Key. The strict
body has nodeId, configuration revision/generation, monotonically increasing
sequence, deviceRevision/devicePolicyHash, resumeEpoch (nullable), afterCursor
(default 0) and limit (1..32, default 32). A null epoch requires cursor zero.
No catalog, peer keys, selections, controllerView, paths or argv are accepted.
The server derives and freezes the current controller view itself.

`GET /api/v1/network/internet/wg-session-operations/{identity}` returns a typed
operation/result with no-store. Current controller instance, catalog resource
grant, exact configuration and active assigned ingress scope are rechecked.
Configuration/assignment replacement makes prior requests unusable; consumers
must discard them rather than use old events as current authority.

Jobs use `internet.wg-sessions.read`. Actor provenance, node target, current
workload, scope and configuration are checked again before each native request
and transport redirect. The first dispatch freezes its entire root envelope in
the existing dispatch journal. Retry keeps its task ID, payload, fence and
original expiry. A receipt observation timeout is not permission to issue another
POST/task. Expired original authority cannot start a new task. Historical terminal
receipts retain their original expiry and are not connectivity/health evidence.

## Native and root boundary

Native agent 0.2.6 adds action `internet-wg-sessions` and advertises
`internet-wg-sessions-v1` only when the installed, enrolled root package declares
it. Worker checks this capability before posting, without a per-action shell or data-path fallback. The existing native management
resolver retains its own scoped transport policy. A distinct hashed node/generation instance and packed
(generation, revision, sequence) fence keep reader sequences separate from WG
apply. Sequence must remain monotonic across configuration revisions within the
same owner generation.

The native handler runs only installed Python with
`-I -m vpn_node.session_control --request <private-temporary-file>`. It independently
validates the bounded receipt, scope and cursor, and removes the file. The root
reader validates its enrollment and original fresh controller view, then checks
the exact already-applied catalog/policy/floor and owned interface through the
root journal. An initial old-format applied receipt is insufficient; first apply
the new root package's WG policy so its local public snapshot is present.

The result includes exact node/config/catalog/sequence proof, original validUntil,
reset/samplingPaused and a <=32-event page below 16 KiB. Public events contain
only deviceId/cursor/reason/time. Reset is a baseline without events. Ordinary
samples and replay never extend the original grant. Queue backpressure reports
samplingPaused and preserves the historical sample timestamp. Malformed/private
native result fields are rejected with generic errors, without validation-input
contents in operation errors.

## Verification and rollout boundary

Tests use actual Platform storage, workload auth, HTTP middleware, audit, queue
and worker with controlled native receipts; they cover scope, idempotency,
revocation, expiry, capability refusal, unknown POST outcomes and private-field
redaction. Native task tests exercise its real journal/fence/instance handling
with a controlled child result. Cross-checkout tests feed actual frozen Platform
views to the independent root request/authority parser and all receipt validators.
Separate isolated root Linux tests invoke the actual reader/CLI and kernel WG
collector. None of these substitutes for a live managed multi-node rollout.

Rollout needs a matching API/worker candidate, reviewed native 0.2.6 canary and
root package, a successful WG apply, and a read-only event smoke test before the
application consumer is enabled. No node has been updated by this source change.
GR1 remains excluded, and the old RU WG/ICMP profiles remain protected.

Remaining required integration: shared application cursor/outbox migration,
atomic page consumption and a single different-exit decision on recognized
reconnect within the allowed pool; writer takeover, rekey/roaming and live
external-IP acceptance. This endpoint itself does not rotate exits or replay
HTTP requests. Public Platform push remains prohibited; keep this candidate local.

## Completed POST recovery

An idempotent retry may arrive after the original job has already succeeded but
its first HTTP response was lost. Both session-read and peer-apply submit paths
now return that job's original validated receipt with `status=succeeded`; a
success-with-null-result response would strand an outbox that never learned the
operation ID. No new job, native task or authority expiry is issued. Tests cover
both actual storage submit paths. A paired controller/API/queue/worker test loses
both first POST responses, recovers them through the same keys, consumes one
inferred same-endpoint reconnect and confirms only one compiled exit change.
Native observations/execution in that paired test remain controlled, not physical.
