"""Bounded form decoding for OAuth token endpoints."""

from urllib.parse import parse_qsl

from platform_backend.common.errors import DomainError


async def form_data(request):
    if (
        request.headers.get("content-type", "").split(";", 1)[0]
        != "application/x-www-form-urlencoded"
    ):
        raise DomainError("invalid_input", "Expected a form-encoded request")
    body = bytearray()
    async for piece in request.stream():
        body.extend(piece)
        if len(body) > 8192:
            raise DomainError("invalid_input", "Request is too large")
    try:
        return parse_qsl(body.decode(), max_num_fields=20, keep_blank_values=True)
    except (ValueError, UnicodeError) as exc:
        raise DomainError("invalid_input", "Invalid encoded request") from exc
