"""Stream public objects from explicitly published S3 buckets."""

import re

from botocore.exceptions import BotoCoreError, ClientError
from fastapi.responses import Response, StreamingResponse
from platform_backend.common.errors import DomainError

from .s3 import S3Browser

OBJECT_PATH = re.compile(r"/(?:dconn|dbc)_[a-f0-9]{32}/[^/]+/.+")
RANGE = re.compile(r"bytes=(?:[0-9]{1,19}-[0-9]{0,19}|-[0-9]{1,19})")
INLINE_IMAGES = frozenset(
    ("image/avif", "image/gif", "image/jpeg", "image/png", "image/webp")
)


def public_object_headers(result, *, status, has_range):
    content_type = result.get("ContentType", "").split(";", 1)[0].lower()
    headers = {
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "X-Content-Type-Options": "nosniff",
    }
    if content_type not in INLINE_IMAGES:
        content_type = "application/octet-stream"
        headers["Content-Disposition"] = "attachment"
    elif status == 200 and not has_range and "ContentRange" not in result:
        headers["Cache-Control"] = "private, max-age=300"
    for source, target in (
        ("ContentLength", "Content-Length"),
        ("ContentRange", "Content-Range"),
        ("ETag", "ETag"),
        ("AcceptRanges", "Accept-Ranges"),
    ):
        if source in result:
            headers[target] = str(result[source])
    return content_type, headers


class PublicObjects:
    def __init__(self, repository, resolve_secret, allowed_networks):
        self.repository = repository
        self.resolve_secret = resolve_secret
        self.browser = S3Browser(allowed_networks)

    def read(self, connection_id, bucket, key, method, byte_range):
        if len(key.encode()) > 1024:
            raise DomainError("not_found", "Public object not found")
        connection = self.repository.public_s3_connection(connection_id, bucket)
        if byte_range is not None and not RANGE.fullmatch(byte_range):
            return Response(status_code=416, headers={"Cache-Control": "no-store"})
        client = None
        try:
            client = self.browser.client(
                connection, self.resolve_secret(connection.credentialRef)
            )
            options = {"Bucket": bucket, "Key": key}
            if byte_range:
                options["Range"] = byte_range
            if method == "HEAD":
                result = client.head_object(**options)
            else:
                result = client.get_object(**options)
        except ClientError as exc:
            if client:
                client.close()
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status == 416:
                return Response(status_code=416, headers={"Cache-Control": "no-store"})
            if status in (403, 404):
                raise DomainError("not_found", "Public object not found") from None
            raise DomainError(
                "upstream_unavailable", "Object storage is unavailable"
            ) from None
        except (DomainError, BotoCoreError, OSError, ValueError):
            if client:
                client.close()
            raise DomainError(
                "upstream_unavailable", "Object storage is unavailable"
            ) from None
        status = result.get("ResponseMetadata", {}).get("HTTPStatusCode", 200)
        content_type, headers = public_object_headers(
            result,
            status=status,
            has_range=byte_range is not None,
        )
        if method == "HEAD":
            client.close()
            return Response(
                status_code=status, media_type=content_type, headers=headers
            )

        body = result["Body"]

        def stream():
            try:
                yield from body.iter_chunks(chunk_size=262144)
            finally:
                body.close()
                client.close()

        return StreamingResponse(
            stream(), status_code=status, media_type=content_type, headers=headers
        )
