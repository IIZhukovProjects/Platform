# Confirmed private gateway DNS

This is a bounded **listener** proof, not recursive resolver, provider reachability
or client Internet health. Those require separate tests/probes. New code is not
production enablement; GR1 and the old Russian VPN remain outside this rollout.

The node emits `gatewayDNS` only after authenticated WG apply started the owned
DNS services and checked root Unix identity, exact private TCP/UDP listeners,
assigned UID/GID, no capabilities, no new privileges and a fresh HMAC challenge.
The check runs under the WG writer lock before positive user firewall rules.
The public projection contains protocol `gateway-dns-listener-v1`, node/interface
component, owner generation, configuration revision, WG sequence, SHA256 of the
exact immutable request, checked/expiry times, listener count and four bounded
counters. It contains no private key, probe HMAC key, query name or request body.
It lasts at most60 seconds and never outlives the WG lease.

`internet-wg-dns-v1` is a code capability, not proof that DNS is currently ready.
The package installer publishes it after importing the installed DNS modules.
Both the Platform worker and agent require it for an ingress with a direct
profile. An old node is refused before task submission/command execution; there
is no ordinary-DNS or direct-Internet fallback. Ordinary WG without a direct
profile keeps working on older nodes. No new null field is added to its HTTP
receipt, preserving old controller receipt validation. A direct policy with no
peers withdraws owned DNS and does not claim listener readiness.

The agent verifies request hash, exact authority, interface, assigned listener
count, TTL and counters. The Platform worker independently verifies those facts
against the frozen dispatch. The durable successful operation stores this public
receipt. The application carries its operation ID with a DNS observation.

Platform accepts a DNS observation only if it exactly matches the **latest**
WG operation for that node, which must have succeeded with trusted controller
provenance, current controller authorization, revision/generation/catalog,
current RU/ingress labels and matching frozen dispatch hash. Pending, failed,
revoked, replaced or expired authority cannot fall back to an older receipt.
The read projection checks again before returning controller/application
configuration. It strips unavailable DNS/device readiness while retaining the
stored evidence for diagnostics; no historical DB record is silently rewritten.

The application collector carries only that confirmed public proof/reference.
Its device validity is bounded by transport, WG and DNS expiries. Profile issuance
for a direct ingress independently requires the current DNS proof for that
node/interface; absent, wrong or expired proof withholds the profile. A reported
DNS listener never grants HTTP origin health, an IP family or WG forwarding.
The controller renews before the bounded DNS proof expires. A successful ACK
received after an outage is retained only as historical evidence; expired proof
is never published. The immutable intent completes and the next fresh controller
view issues a new sequence, rather than polling expired success indefinitely.

## Validation scope

Shared validation is byte-identical in node, application, agent and API packages.
Tests cover unknown/private fields, counters, time windows, wrong node/interface,
sequence or request, absent capability, missing proof/reference, exact durable
operation matching, newer pending operations, current read projection, changed
region, ordinary-WG HTTP compatibility and profile withholding.

The native ICMP/WG scenario additionally uses the actual root listener proof,
real native agent and worker, durable operation and observation API. It rejects a
forged copy of the proof while publishing the exact confirmed metadata; forwarding
still remains unavailable until its separate grants are ready. The existing real
systemd/reboot scenario covers service lifecycle. No claim about capacity or
public recursive DNS can be inferred from either fixture.

Remaining full rollout work includes provider/resolver failure and load tests,
private release/publication decision for Platform, deployment on unprotected
canaries, metrics/admin diagnostics and full migration/backup/rollback acceptance.
