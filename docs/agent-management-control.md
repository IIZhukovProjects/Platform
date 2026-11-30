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
