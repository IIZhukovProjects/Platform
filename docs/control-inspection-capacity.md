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
