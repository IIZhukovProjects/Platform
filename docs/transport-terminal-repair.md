# Bounded repair of failed transport batches

Status: source change; not yet deployed.

The scoped controller transport inventory adds the original `issuedAt` to each
batch and `operationStatus` to its existing two `{nodeId, operationId}` references.
Statuses and a boolean failureConfirmed are read in one query from those exact jobs.
The boolean requires the reserved INTERNET_TRANSPORT_NATIVE_FAILED code produced
only after the worker receives the exact immutable native task status failed.
Generic needs_attention, RECEIPT_WAIT_EXPIRED, cancellation and missing evidence
do not establish failure. No arbitrary error text is exported. Missing jobs project null.
No job input, error body, enrollment, credential or new cross-instance visibility
is added. Other-controller batches remain hidden behind the existing CAS floor.
Existing paired ACK, private-key access, authorization and expiry rules remain
unchanged.

The VPN application may issue a new sequence for an unconfirmed configure batch
only after thirty seconds from original issuance and failureConfirmed=true in
that exact assigned pair. Central terminal status alone is insufficient. Ordinary pending/running,
cancel_requested, unknown or missing evidence cannot trigger early replacement.
An explicit withdrawal/deny is never auto-resurrected. Confirmed batches continue
to use the existing renewal/probe path. Fresh controller/inventory, active writer,
current topology/permissions and normal CAS/idempotency remain required.

An ambiguous response keeps the same key, body and CAS. The next inventory must
adopt the committed new sequence rather than create another pair. Root/native
fences still prevent superseded tasks and late ACKs from restoring old state.
Repair neither proves liveness nor extends an old health measurement.

Deployment order: the additive inventory projection is backward compatible with
the deployed VPN application. The new application also skips early repair when
older Platform inventory lacks these fields. Roll back either side independently;
regular expiry renewal remains available. The corresponding VPS worker change is necessary to distinguish explicit native
failure from outcome-unknown. No schema or native capability change is needed. Distribute Platform source only as a private/offline artifact; do not push to
the public Platform remote.


The initial VPN candidate c22c1d8 classified central needs_attention too broadly
and must not be deployed. Its follow-up requires explicit native evidence. The
additive read-only API projection bb2d19d does not itself enable repair and may
remain live. API/worker/app compatibility fails closed when evidence is missing.
