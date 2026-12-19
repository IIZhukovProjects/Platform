"""Bounded public failure reasons; never expose raw exception/HTTP payloads."""

import re

FALLBACK = "Operation did not complete successfully; inspect agent receipt"
MESSAGES = {
    "DATABASE_TRANSIENT_RETRY": "A temporary database failure occurred; the same operation is scheduled for retry.",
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
    from sqlalchemy.exc import DBAPIError

    if isinstance(error, DBAPIError):
        kind = type(error).__name__
        detail = {"exceptionType": kind if kind in DATABASE_ERROR_TYPES else "DBAPIError"}
        original = error.orig
        code = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
        if isinstance(code, str) and re.fullmatch(r"[0-9A-Z]{5}", code):
            detail["sqlState"] = code
        return {"operationError": detail}
    if isinstance(error, DomainError) and str(error) in DOMAIN_MESSAGES:
        return {"operationError": {"message": str(error)}}
    return {}


def failure_message(code, result=None):
    database = failure_details(result)
    if database:
        return DATABASE_MESSAGES.get(database.get("sqlState"), DATABASE_FALLBACK)
    if code in DATABASE_ERROR_TYPES:
        return DATABASE_FALLBACK
    detail = result.get("operationError") if isinstance(result, dict) else None
    if isinstance(detail, dict) and isinstance(detail.get("message"), str) and detail["message"] in DOMAIN_MESSAGES:
        return detail["message"]
    return MESSAGES.get(code, FALLBACK)


DATABASE_ERROR_TYPES = frozenset({
    "DBAPIError", "DatabaseError", "OperationalError", "InterfaceError",
    "IntegrityError", "InternalError", "ProgrammingError", "DataError",
    "NotSupportedError",
})
DATABASE_MESSAGES = {
    "40P01": "PostgreSQL detected a deadlock and rolled back the transaction.",
    "40001": "PostgreSQL could not serialize the transaction.",
    "55P03": "A required PostgreSQL lock could not be acquired.",
    "57014": "The database statement was canceled (timeout or cancellation).",
    "53300": "PostgreSQL has reached its connection limit.",
    "57P01": "PostgreSQL terminated the connection during administrative shutdown.",
    "08001": "A connection to PostgreSQL could not be established.",
    "08003": "The PostgreSQL connection is no longer available.",
    "08006": "The PostgreSQL connection failed.",
}
DATABASE_FALLBACK = "The database operation failed; inspect the worker log using this operation ID."


def failure_details(result):
    """Only typed metadata is public; ignore stored SQL, parameters and text."""
    detail = result.get("operationError") if isinstance(result, dict) else None
    if not isinstance(detail, dict):
        return {}
    kind = detail.get("exceptionType")
    if not isinstance(kind, str) or kind not in DATABASE_ERROR_TYPES:
        return {}
    value = {"exceptionType": kind}
    code = detail.get("sqlState")
    if isinstance(code, str) and re.fullmatch(r"[0-9A-Z]{5}", code):
        value["sqlState"] = code
    return value
