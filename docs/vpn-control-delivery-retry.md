# Bounded recovery of assigned management-channel updates

A failed renewal used to park a management-channel operation in
`needs_attention` after a temporary network failure. The scheduler requires both
receipts before another renewal, so a parked endpoint could lose the channel
when its original permission expired. Expired permission is never revived by
the automatic renewal policy; operator SSH bootstrap remains the recovery path.

Control consumers now prefer queued `agent.control.apply` work over queued data
operations, while retaining the existing exclusion of active host writers.
Renewals cannot interrupt an in-flight mutation or bypass its lease.

Temporary assigned-control unavailability and receipt/HTTP transport failures
requeue the same current control job with bounded backoff. Each attempt passes
the normal live-authority checks. Its native task ID is still derived from the
original operation ID; the request revision, key, incarnation and expiration do
not change. The dispatcher reads the existing receipt before any submission.
An accepted request with a lost reply therefore completes from its receipt,
without a second POST. Only a genuine missing receipt permits submission with
that same immutable ID/hash.

Retries stop before the original expiration. Revoked, superseded or expired
authority, malformed identities and explicit unknown/failed native outcomes do
not receive this retry treatment. Normal application HTTP requests and paid
provider POSTs are outside this policy and are not replayed.

Tests cover current-authority retries after the former attempt limit, original
deadline retention, revoked/expired/malformed authority, lost-post receipt
observation, real queue transitions, management priority and host exclusion.
Controlled endpoint resolver and PostgreSQL queue admission checks remain
separate from live WAN/ICMP reliability and end-to-end VPN acceptance.
