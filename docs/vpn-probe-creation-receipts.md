# Short probe creation receipts

Transport and relay probe POSTs previously assembled their full health view
inside the exclusive network authority transaction. The VPN controller ignored
that response and read readiness from a later inventory. The optional
`receipt=accepted` query now returns only a durable outbox acknowledgment;
creation authorization, scoped controller identity, native credentials/plan
checks, idempotency, job creation, fences and expiry remain in their original
transaction. Default callers retain the full response.

Endpoints:

- POST /api/v1/network/internet/controller/transports/deliveries/{id}/probes?receipt=accepted
- POST /api/v1/network/internet/controller/relays/deliveries/{id}/probes?receipt=accepted

The query is the literal `full` (default) or `accepted`; other values return422.
The202 response has exactly `protocol=probe-accepted-v1`, `status=accepted`,
`probeId`, `deliveryId`, `issuedAt`, `expiresAt`, and `operations`, a list of
`nodeId`/`operationId` references. It has no confirmed/healthyUntil, grant,
credential, private key or native receipt. It is not evidence that a job ran,
that a route is ready or that admission is authorized. Its original expiry
belongs to the queued inspection, not a new health permission. Repeating the
same scoped idempotency key returns the original record and creates no jobs.
Current controller revocation is still checked before returning it.

The VPN app opts in on probe POSTs and continues reading every native paired
transport/relay/origin proof independently. No deadline, polling interval,
worker count, acknowledgment journal or positive authorization cache changes.
Deploy the compatible backend before the opting-in app to obtain the performance
benefit; an older backend may ignore this query and return the previous view.

Validation:118 relevant local tests passed,19 PostgreSQL opt-in tests skipped.
All6 new tests also passed against a separate PostgreSQL17 with fresh per-test
schemas. Both real HTTP routers, workload-only auth, invalid query rejection,
unchanged default response, durable exact idempotency and revoke were covered.
The isolated PostgreSQL query-count comparison measured transport73→66 and
relay135→73 SQL statements per creation. These are fixture measurements, not
production latency/availability acceptance. Its5 candidate runtime modules were
hash-verified, production DB/services were not used, and the owned QA containers
and network were removed.

The source change is not deployed. The latest live actual AI SDKdev16 test
still failed before origin after3discovery503 responses in8.6s. A subsequent
normal response said `No permitted internet route is available`. AI Gateway was
explicitly rolled back to6e42cec; its source/readiness/public HTTPS were verified.
VPN production remainsb971e0c and CoreAPI3518/VPS-workerde5cb83. No acceptance
criterion is closed by the new source or the query-count benchmark.
