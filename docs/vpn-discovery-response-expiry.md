# Discovery response expiry after final work

## Evidence

Actual AI Gateway26973a7/SDKdev16 R3 was normally deployed. Its generated
ProviderHTTPClient completed an HTTPS GET to api.openai.com/cdn-cgi/trace through
the VPN, returning200 and public IP2.27.192.94. Discovery took4.867s; total5.367s.
A client-owned local TCP fault surfaced EgressRequestError(outcomeUnknown=true).
The following discovery returned200 after6.370s but the SDK rejected it with
EgressUnavailable. Acceptance failed. No paid requests were issued; local gate
closed with zero remaining handlers. Production proxies were not stopped.

The exact rejected200 descriptor was not retained, so its expiry is not proven
as the cause of that R3 failure. A subsequent ordinary scoped discovery returned
a valid descriptor with14.677s left. Another request for the same own QA session,
excluding Core, returned503 after5.394s: Route proof expired during discovery.
These show timing-sensitive discovery but do not establish every rejection cause.
R4's prepared harness records redacted expiry/route metadata for every response
and retains route records even on exceptions; it has only run its local self-test.

AI was explicitly restored to6e42cec/SDKdev12 through normal rollback
rollback_0b96eca545ca44d8b6e5622d39e72c1c. Four actual module hashes, readiness200,
public HTTPS200, original release/config7 and Core placement were verified.
Managed AI and same-exit failover remain unaccepted.

## Reproduced API defect and fix

The API checked the admission deadline inside its final transaction, before the
protected credential read, token signing and transaction exit. Two deterministic
reproductions advance the test clock during signing or after transaction exit;
both returned an expired descriptor on the old code.

The candidate checks the original integer expiry again after signing and
transaction exit, immediately before constructing the response. If it has
expired, return the existing unavailable/503 error without returning a credential.
This changes no deadline, health proof, signing scope, proxy/exit/session policy,
revocation/fence or native agent. Session metadata and audited key reads keep
their existing transaction semantics; they are not erased or replayed on failure.
The SDK's existing bounded retry of explicit503 still happens before an origin
request exists. No malformed/expired positive descriptor is accepted by the SDK.

This guard cannot guarantee delivery before expiry under arbitrary later network
delay. It closes the demonstrated signing/commit hole; actual client failure
still requires an instrumented live retest, not inference from unit tests.

## Validation and release boundary

Two original service reproductions failed before the change. The new HTTP test
uses normal workload authentication and confirms503 without credential.
The complete network/infrastructure/VPS-worker regression set passed603 tests,
with55 optional skips, in16 sequential groups. Each group used an owned temporary
base removed after its process exited. The earlier single run stopped after368
passes/28skips because the Mac disk filled; it is not counted as a passing suite.
The grouped run completed with source hashes unchanged and cleanup confirmed.
Real PostgreSQL opt-in tests were not run in this validation; no SQL or lock-order
change is introduced. Local TLS socket fixtures were allowed.

Source is local Platform only; no public push or production API activation has
been performed. A future guarded rollout must update only Core API, retain live
VPS worker93f6d69/native0.2.7 and the direct DB endpoint, preserve GR1 and old217
WG/ICMP, and use current runtime baselines plus fresh operator-owned maintenance.

Redacted artifacts are retained in the Platform workspace:
`vpn-ai-sdk16-failover-live-r3-20261202.json`,
`vpn-ai-sdk16-discovery-diagnostic-r3-20261202.json`,
`vpn-ai-sdk16-discovery-diagnostic-r3-alternate-20261202.json`,
`vpn-ai-sdk16-explicit-rollback-acceptance-r3-20261202.json`.
Private grouped test result: `.local/vpn-discovery-response-qa-20261202/result.json`.
