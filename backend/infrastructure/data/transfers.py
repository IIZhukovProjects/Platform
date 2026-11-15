"""Authenticated streaming relay for private S3, using worker-minted narrow URLs."""

import logging
import re
import ssl
from urllib.parse import urlsplit, unquote
import httpcore
import httpx
from platform_backend.infrastructure import traced_http
from fastapi.responses import StreamingResponse, JSONResponse
from starlette.concurrency import run_in_threadpool
from platform_backend.common.errors import DomainError
from .network import NetworkPolicy


class SignedURLFilter(logging.Filter):
    def filter(self, record):
        message = record.getMessage().lower()
        return not any(
            key in message
            for key in ("x-amz-signature=", "awsaccesskeyid=", "signature=")
        )


logging.getLogger("httpx").addFilter(SignedURLFilter())


class TransferProxy:
    def __init__(self, service, networks):
        self.service = service
        self.policy = NetworkPolicy(networks)

    async def prepare(self, request, id, method):
        metadata = await run_in_threadpool(
            self.service.transfer, request.state.principal, id, method
        )
        parsed = urlsplit(metadata["url"])
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise DomainError("unavailable", "Invalid signed transfer endpoint")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        address = await run_in_threadpool(self.policy.address, parsed.hostname, port)

        class Backend(httpcore.AnyIOBackend):
            async def connect_tcp(
                inner, host, port, timeout=None, local_address=None, socket_options=None
            ):
                if host != parsed.hostname or port != (
                    parsed.port or (443 if parsed.scheme == "https" else 80)
                ):
                    raise DomainError("forbidden", "Transfer endpoint changed")
                return await super().connect_tcp(
                    address, port, timeout, local_address, socket_options
                )

        context = ssl.create_default_context()
        if not metadata["verifyTLS"]:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        transport = httpx.AsyncHTTPTransport()
        await transport._pool.aclose()
        transport._pool = httpcore.AsyncConnectionPool(
            ssl_context=context, network_backend=Backend(), retries=0
        )
        client = traced_http.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(connect=5, read=60, write=60, pool=5),
            trust_env=False,
            follow_redirects=False,
        )
        return metadata, parsed, client

    async def download(self, request, id):
        metadata, parsed, client = await self.prepare(request, id, "GET")
        try:
            response = await client.send(
                client.build_request(
                    "GET", metadata["url"], headers=metadata["headers"]
                ),
                stream=True,
            )
            if response.status_code >= 300:
                raise DomainError(
                    "upstream_unavailable",
                    "Storage refused the download; generate a new transfer",
                )
            length = response.headers.get("content-length")
            if length and int(length) > metadata["limit"]:
                raise DomainError(
                    "invalid_input", "Download exceeds the requested size limit"
                )
        except BaseException:
            await client.aclose()
            raise

        async def chunks():
            total = 0
            try:
                async for chunk in response.aiter_bytes(262144):
                    total += len(chunk)
                    if total > metadata["limit"]:
                        raise RuntimeError("Transfer size exceeded")
                    yield chunk
            finally:
                await response.aclose()
                await client.aclose()

        name = (
            re.sub(r"[^a-zA-Z0-9._-]", "_", unquote(parsed.path).rsplit("/", 1)[-1])[
                :128
            ]
            or "download"
        )
        headers = {
            "Content-Disposition": 'attachment; filename="' + name + '"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        }
        if length:
            headers["Content-Length"] = length
        return StreamingResponse(
            chunks(), media_type="application/octet-stream", headers=headers
        )

    async def upload(self, request, id):
        metadata, parsed, client = await self.prepare(request, id, "PUT")
        try:
            try:
                length = int(request.headers["content-length"])
            except (KeyError, ValueError):
                raise DomainError(
                    "invalid_input", "Upload requires a Content-Length header"
                ) from None
            if not 0 <= length <= metadata["limit"]:
                raise DomainError(
                    "invalid_input", "Upload exceeds the requested size limit"
                )

            async def chunks():
                total = 0
                async for data in request.stream():
                    total += len(data)
                    if total > length:
                        raise RuntimeError("Invalid upload length")
                    yield data
                if total != length:
                    raise RuntimeError("Incomplete upload")

            headers = {**metadata["headers"], "Content-Length": str(length)}
            response = await client.put(
                metadata["url"], headers=headers, content=chunks()
            )
            if response.status_code >= 300:
                raise DomainError(
                    "upstream_unavailable",
                    "Storage refused or interrupted the upload; inspect the object before retrying",
                )
            return JSONResponse(
                {"uploaded": True, "etag": response.headers.get("etag")},
                headers={"Cache-Control": "no-store"},
            )
        finally:
            await client.aclose()
