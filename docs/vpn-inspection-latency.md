# Native inspection delivery latency

A live217→2.27 private ICMP tunnel returned2/2 IPv4 and2/2 IPv6 replies with
approximately45ms RTT and no packet loss, while the applied user WG policy had
zero paths. This was not an Internet traffic acceptance result. The legacy
wg-mobile configuration hash was unchanged.

The last ten paired health rounds showed6–20 seconds between native measurement
and Platform ACK, plus unequal queue delays on the two nodes. Completed pairs
had only3–19 seconds of overlapping30-second health validity; several had no
remaining overlap at all. The solution must not renew old measurements or
increase permission/freshness deadlines to conceal these delays.

## Agent0.2.7

Only exact typed internet-transport/internet-relay inspect envelopes receive a
separate two-thread observation executor. All network mutations remain on the
single internet writer. Existing instance file locks, immutable payload hashes,
native action validation, root ownership locks and fences still apply. In
particular an older read cannot overtake the same instance's newer writer and
then bypass its fence. Other data tasks keep their existing executor.

POST /v1/data/tasks accepts optional waitSeconds between0 and5, default0. It
submits/deduplicates the same durable task and waits a bounded time for its
existing receipt. No task is re-executed to produce a newer timestamp. The
capability is data-task-wait-v1. Agents predating this optional query ignore it
and retain asynchronous submission behavior.

Transport and relay inspection dispatch request waitSeconds=5 to avoid a second
management exchange when measurement completes promptly. Configure/withdraw
retain capability and read-before-replay behavior. All current authority checks
before/after network boundaries and final transactional ACK remain unchanged.
HealthTTL30, probe deadline120 and grant/fencing semantics are unchanged.

Targeted tests passed114 with one optional skip. Tests cover observation progress
behind an unrelated blocked mutation, continued serialization of writers,
same-instance stale-fence rejection, bounded wait validation and immutable
receipt replay without timestamp renewal. The broad agent/network/lifecycle suite passed507 tests with19 optional skips.
Live three-node acceptance remains required before claiming that user traffic
works.

## Remaining coordinator contention after native027

Live verification accepted all three027 native agents without changing their
root packages, identities, configuration, containers or legacy217 VPN. The first
completed paired probe had a2.27-second foreign sample-to-ACK delay but only
12.26 seconds of overlapping health: its foreign job waited behind an unrelated
network writer. External WG handshake succeeded; Internet probes still timed out.
Eight PostgreSQL sessions were observed waiting on authority advisory locks.
This remains an open traffic acceptance gate.

The follow-up makes the two controller configuration read transactions and the
application configuration projection explicitly share authority locks. Catalog,
secret metadata and current workload/configuration validation remain in place;
private delivery, audits and mutations retain exclusive transactions. No private
key or positive health proof is cached and no deadline is increased.

The Platform control queue can admit at most two exactly classified immutable
transport/relay inspections while a typed writer for a different network module
is already running on that host. Typed forward writes may overlap either kind of
inspection; transport and relay writes may overlap only the other kind. The
writer must carry its canonical durable delivery/batch reference. Same-module
changes, arbitrary commands and native upgrades still exclude inspections.
All writers remain mutually exclusive and an older waiting writer prevents new
inspections from starving it. The native027 instance/fence/root locks remain the
final ordering boundary. On older native versions the same durable inspections
may simply wait on the old serial executor; they acquire no new authority.


## Diagnostic access versus positive traffic authority

The later diagnostic-reference path separates these two authorizations. Only
exact transport/relay inspect commands may use current caller/controller, stored
job/probe and pinned-target access before each HTTP/SSH boundary. These bounded
native measurements cannot issue or renew a traffic grant. Native metadata
bookkeeping and deny-only recovery are allowed; this is not a claim that the
handler performs zero filesystem writes.

Complete live traffic-pair/secret/latest-plan authority is checked inside the
atomic ACK before a positive readiness result can be committed. A credential
archive/version change/rebinding before or during a diagnostic must leave its
positive ACK empty. Permission/freshness deadlines, immutable measurement times,
configure/withdraw guards and route-admission checks are unchanged. See
`control-inspection-capacity.md` for the effect audit and boundary invariants.
