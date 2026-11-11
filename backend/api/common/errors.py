from fastapi import HTTPException
from platform_backend.common.errors import ResourceNotFound


def resource_or_404(action, *args):
    try:
        return action(*args)
    except ResourceNotFound as exc:
        raise HTTPException(404, "Resource not found in this context") from exc


def install_domain_errors(app):
    from platform_backend.common.errors import DomainError
    from fastapi import HTTPException

    async def domain_error(request, exc):
        status = {
            "not_found": 404,
            "unauthenticated": 401,
            "forbidden": 403,
            "rate_limited": 429,
            "unavailable": 503,
            "conflict": 409,
            "revision_mismatch": 412,
            "invalid_input": 422,
            "upstream_unavailable": 502,
        }[exc.code]
        exception = HTTPException(status, str(exc))
        return await app.exception_handlers[HTTPException](request, exception)

    app.add_exception_handler(DomainError, domain_error)
