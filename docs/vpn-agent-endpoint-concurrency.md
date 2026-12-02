# Agent endpoint concurrency

## Failure and scope

A single `AgentEndpointResolver` previously held one global RLock across fresh
control-route authorization lookup, SSH connection, and native agent identity
verification. One delayed node therefore blocked unrelated nodes even when the
worker had available consumer threads. Three event-controlled reproductions
failed on the original implementation: blocked credential lookup, SSH connect,
and native identity verification prevented an unrelated endpoint from resolving.

The resolver now retains a short metadata lock and serializes network operations
per `(hostname, port)`. Calls for the same endpoint still serialize tunnel creation,
identity verification and invalidation. Every control resolution still performs
fresh `configured` and `routes` lookups; route fingerprints, credential generation,
identity verification deadlines and execution checkpoints remain unchanged.
There is no new positive authorization cache or health/permission TTL extension.

`close` marks the resolver closed before waiting for endpoint operations. New
resolutions fail immediately; an in-flight connection disposes its unpublished
client/tunnel when it observes shutdown. Endpoint lock objects remain associated
with their keys until the resolver is discarded, avoiding replacement-lock races
with waiting invalidations. Global metadata locks are never held while waiting
for endpoint locks or network operations.

## Evidence and limits

The temporary two-consumer experiment on 2026-12-02 used a separate process,
which also created a second resolver with its own global lock. Complete HTTP path
metadata was ready for at least one proxy in 38/49 samples and both in 37/49,
compared with 19/61 and 10/61 in the preceding four-consumer observation. The
windows differed, and this result cannot isolate the effect of worker count from
resolver isolation. It does not justify permanently setting six workers.
The experiment exited gracefully, its unit stopped and process disappeared;
the primary worker container and configured four consumers were unchanged.

Regression coverage exercises independent endpoint progress during configured,
routes, credential lookup, SSH connection and identity verification; repeated
same-endpoint fresh authorization; invalidation independence; shutdown during
connect; and failed tunnel construction cleanup. Existing management gateway
pinning, native identity, revocation-before-mutation, unknown-outcome no-replay
and same-agent gateway failover tests remain applicable.

This source change has not been deployed. Live HTTP availability, generated SDK
same-exit failover, streaming and cancellation are not accepted by these tests.
Deployment must retain API 4039bd630b0cb5ac41740aa1541d306ef041b465, update only
the VPS worker after a fresh runtime baseline, and preserve native agent 0.2.7,
legacy 217 WireGuard/ICMP and GR1. Repeat comparable live route observation and
actual generated-client tests before accepting the feature.
