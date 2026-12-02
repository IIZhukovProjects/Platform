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

Source remains local Platform only; no public push was performed. API-only rollout
4dcefa64971041928e447a2565f2c848 deployed f0c42ba. Actual API22 module hashes,
native0.2.7 archive, worker93f6d69 source and unchanged non-target identities,
direct DB10.77.0.5:28600, production PostgreSQL pool1 reads, a new observation
operation, both public TLS edges and assigned VPN runtime route inventory passed.
Audited commit succeeded; watchdog is inactive; the exact owned maintenance lease
was removed and ordinary controller ownership reacquired. No permission/fence
journal was restored. On217, legacy WG remains active with8peers and unchanged
c32a5b9 configuration hash;3 tunnel pings succeeded with0loss. GR1 was not accessed.

## Instrumented R4 actual client check

AI26973a7/SDKdev16 was normally deployed again as deploy_cde26ad30f9c495689edd540e5c14165.
Five actual module hashes, SDK hash, assigned discovery settings and readiness
were verified. After both existing paths had10s remaining, the generated client
completed HTTPS200 from2.27.192.94 through217. Discovery took3.957s and the
received descriptor had4.952s remaining. Only its client-owned TCP gate was cut;
EgressRequestError(outcomeUnknown=true) was surfaced without replaying an origin
request. The subsequent discovery took5.747s and returned a strictly valid200
for the SAME route session and foreign exit, excluding217 and selecting Core.
It had0.817s remaining at receipt. The following origin operation raised
EgressRequestError; no successful post-switch HTTPS response/public IP was proved.

This establishes route/session/exit preservation at discovery, not completed
traffic failover. Short remaining admission is a candidate explanation, not a
proven cause: R4 did not record the underlying httpx error classification or
CONNECT response. Native relays recheck admission both before and after creating
the upstream connection, so a descriptor valid at receipt alone cannot establish
successful admission. Do not extend health or permission TTLs to mask this.
Prepared R5 harness records transport error classification and numeric CONNECT
status only, without exception text, credentials, headers or request contents.
It has not issued live requests. R4 gate closed with0remaining handlers and0paid
requests. AI was explicitly rolled back through
rollback_c49b5f2042ae44a09fdf52dc3f3bfbae; runtime verification is retained separately.
The full goal, same-exit traffic failover and AI managed integration remain open.

Redacted artifacts are retained in the Platform workspace:
`vpn-ai-sdk16-failover-live-r3-20261202.json`,
`vpn-ai-sdk16-discovery-diagnostic-r3-20261202.json`,
`vpn-ai-sdk16-discovery-diagnostic-r3-alternate-20261202.json`,
`vpn-ai-sdk16-explicit-rollback-acceptance-r3-20261202.json`.
Private grouped test result: `.local/vpn-discovery-response-qa-20261202/result.json`.
