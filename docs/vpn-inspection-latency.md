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
