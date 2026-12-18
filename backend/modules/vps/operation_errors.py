"""Bounded public failure reasons; never expose raw exception/HTTP payloads."""

FALLBACK = "Operation did not complete successfully; inspect agent receipt"
MESSAGES = {
    "AgentControlUnavailable": "The assigned agent management channel is unavailable or could not be verified.",
    "RECEIPT_WAIT_EXPIRED": "No final agent receipt was confirmed before the deadline. The task may still be running; inspect it before retrying.",
    "ConnectTimeout": "Connection to the agent timed out.",
    "ConnectError": "A connection to the agent could not be established.",
    "ReadTimeout": "The agent did not respond before the request deadline.",
    "AuthenticationException": "SSH authentication for the agent management channel failed.",
    "INTERNET_TRANSPORT_NATIVE_FAILED": "The native transport task returned a confirmed failure.",
}
# Explicit application-owned literals only. Never copy arbitrary DomainError,
# HTTP, SSH or native receipt text: it can contain credentials and request data.
DOMAIN_MESSAGES = frozenset({
    "WG forward dispatch view expired; issue a fresh sequence",
    "Native WG forwarding task identity mismatch",
    "Native WG forwarding action did not confirm",
    "WG forward receipt differs from immutable permission",
    "Stale WG forwarding configuration",
    "WG forward delivery is expired or superseded",
    "WG forward delivery has a newer sequence",
    "Exact latest controller WG policy required",
    "Data transport requires a confirmed current native agent",
    "Data transport requires independently confirmed host identities",
    "Data transport delivery is expired or superseded",
    "Data transport allocation was withdrawn or superseded",
    "Native transport task identity mismatch",
    "Native transport action did not confirm",
    "Checked internet-transport-v1 capability is required",
})


def failure_result(error):
    """Store a public reason alongside the existing stable job error code."""
    from platform_backend.common.errors import DomainError

    if isinstance(error, DomainError) and str(error) in DOMAIN_MESSAGES:
        return {"operationError": {"message": str(error)}}
    return {}


def failure_message(code, result=None):
    detail = result.get("operationError") if isinstance(result, dict) else None
    if isinstance(detail, dict) and isinstance(detail.get("message"), str) and detail["message"] in DOMAIN_MESSAGES:
        return detail["message"]
    return MESSAGES.get(code, FALLBACK)
