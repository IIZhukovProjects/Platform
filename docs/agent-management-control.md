# Assigned agent management transport

An explicit ICMP control pool is the management path for that enrolled foreign
agent. The backend resolves an assigned gateway, verifies its SSH pin and probes
the foreign native identity before sending the first request, including a POST.
It does not first attempt a direct WireGuard mutation and wait for its response
to fail. Hosts without a configured control pool retain their existing direct
WireGuard / explicitly enabled SSH fallback behavior.

This selection does not introduce mutation retries. A lost response to a POST
remains ambiguous and must be reconciled by its immutable command/task identity.
Read-only requests retain the existing bounded reconnect behavior. A configured
pool with no currently verified permitted gateway fails closed; revocation during
resolution prevents transmission. No agent bearer is given to the VPN app.

Canary observation, 2026-11-30: the newly enrolled foreign node applied all three
SSH composite stages and confirmed native version 0.2.5 / configuration generation2.
Both control-delivery endpoints acknowledged revision2. A later command through
the default direct path ended with ReadTimeout; reading the foreign command DB
over pinned SSH found no command receipt and no activation log. This observation
does not establish the reason for the direct-path timeout. It motivates using the
explicitly assigned management path before dispatch, rather than replaying a
possibly accepted POST after a timeout.

Tests cover the first mutation using the assigned loopback route even when a
direct listener could accept it; native identity verification preceding payload;
no POST replay on receipt loss; revocation during resolution; unavailable or
withdrawn routes; and unchanged behavior for nodes without a control assignment.
Live verification with the direct management port blocked remains required before
claiming independent ICMP management acceptance.


## Operator configuration snapshots

The operator GET of internet configuration previously acquired the same exclusive
721430 advisory lock as grant mutations. Live observations on the restored994
runtime found an eight-second configuration timeout while private/public ready
checks succeeded. Database samples showed that GETs could queue behind a grant
transaction and other exclusive waiters. This proves an independently failing
readiness condition; the earlier generic rollout log did not identify every
failed gate.

Only this informational operator view now uses a database snapshot. PostgreSQL
uses REPEATABLE READ and READ ONLY; SQLite explicitly starts a deferred read
transaction. Configuration revision and observations are read together. A reader
can return the last committed state while a writer is pending, then return the
new state after commit. This view issues no token, grant, command or secret.
Controller dispatch, revocation, CAS and grant mutation locks remain unchanged.

The real PostgreSQL regression holds the writer lock and an uncommitted update
while the operator GET must finish. It also checks coherent configuration and
observation revisions across a concurrent commit, rejection of writes inside the
snapshot, and that read-only settings do not leak into a later pooled writer.

A separate live probe of the configured control resolver verified the foreign
native identity through the assigned RU gateway with mode=icmp-control, without
attempting direct foreign HTTP or foreign SSH. It used the real gateway pin,
foreign bearer and identity checks. This is management-path evidence; it does
not establish that default agent traffic or a user WG/HTTP route is healthy.
