"""S3-compatible bounded object browser with explicitly scoped signed transfers."""

import base64
import json
import socket
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.awsrequest import AWSHTTPConnection, AWSHTTPSConnection
from botocore.httpsession import URLLib3Session
from botocore.awsrequest import AWSHTTPConnectionPool, AWSHTTPSConnectionPool
from urllib3.util.connection import create_connection
from platform_backend.common.errors import DomainError
from agent.src.infrastructure.tracing import span
from opentelemetry.trace import Status, StatusCode
from .network import NetworkPolicy


class S3Browser:
    def __init__(self, networks):
        self.policy = NetworkPolicy(networks)

    def client(self, connection, credential):
        credentials = json.loads(credential)
        selected = connection.host
        address = self.policy.address(selected, connection.port)
        if connection.fallbackHosts:
            for candidate in [connection.host, *connection.fallbackHosts]:
                resolved = self.policy.address(candidate, connection.port)
                try:
                    with socket.create_connection(
                        (resolved, connection.port), timeout=1
                    ):
                        pass
                    selected, address = candidate, resolved
                    break
                except OSError:
                    continue
            else:
                raise DomainError("unavailable", "All S3 endpoints are unavailable")

        def new_socket(inner):
            return create_connection(
                (address, inner.port),
                inner.timeout,
                source_address=inner.source_address,
                socket_options=inner.socket_options,
            )

        class HTTP(AWSHTTPConnection):
            _new_conn = new_socket

        class HTTPS(AWSHTTPSConnection):
            _new_conn = new_socket

        class HTTPPool(AWSHTTPConnectionPool):
            ConnectionCls = HTTP

        class HTTPSPool(AWSHTTPSConnectionPool):
            ConnectionCls = HTTPS

        scheme = "http" if connection.tlsMode == "disable" else "https"
        host = "[" + selected + "]" if ":" in selected else selected
        client = boto3.client(
            "s3",
            endpoint_url=f"{scheme}://{host}:{connection.port}",
            region_name=connection.region,
            aws_access_key_id=credentials["accessKeyId"],
            aws_secret_access_key=credentials["secretAccessKey"],
            verify=connection.tlsMode == "verify-full",
            config=Config(
                signature_version="s3v4",
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                proxies={},
                connect_timeout=5,
                read_timeout=15,
                retries={"max_attempts": 0},
                s3={"addressing_style": "path"},
            ),
        )
        class TracedSession(URLLib3Session):
            def send(self, request):
                with span(
                    "S3 " + request.method,
                    attributes={
                        "rpc.system": "aws-api", "rpc.service": "S3",
                        "http.request.method": request.method,
                        "server.address": selected, "server.port": connection.port,
                    },
                ) as current:
                    response = super().send(request)
                    current.set_attribute("http.response.status_code", response.status_code)
                    if response.status_code >= 400:
                        current.set_status(Status(StatusCode.ERROR))
                    return response

        session = TracedSession(
            verify=connection.tlsMode == "verify-full", timeout=(5, 15), proxies={}
        )
        session._manager.pool_classes_by_scheme = {"http": HTTPPool, "https": HTTPSPool}
        client._endpoint.http_session.close()
        client._endpoint.http_session = session
        return client

    def execute(self, connection, resource, credential, action, request, cancelled):
        client = self.client(connection, credential)
        try:
            if cancelled.is_set():
                raise DomainError("conflict", "Operation cancelled")
            bucket = resource.name
            if action == "objects.list":
                kwargs = {
                    "Bucket": bucket,
                    "Prefix": request["prefix"],
                    "Delimiter": "/",
                    "MaxKeys": request["limit"],
                }
                if request.get("cursor"):
                    kwargs["ContinuationToken"] = request["cursor"]
                data = client.list_objects_v2(**kwargs)
                rows = [
                    [
                        r["Key"],
                        str(r["Size"]),
                        r["ETag"],
                        r["LastModified"].isoformat(),
                        "object",
                    ]
                    for r in data.get("Contents", [])
                    if r["Key"] != request["prefix"] or r["Size"] != 0
                ] + [
                    [r["Prefix"], None, None, None, "prefix"]
                    for r in data.get("CommonPrefixes", [])
                ]
                return {
                    "columns": [
                        {"name": n}
                        for n in ("key", "size", "etag", "modifiedAt", "kind")
                    ],
                    "rows": rows,
                    "cursor": data.get("NextContinuationToken"),
                    "truncated": data.get("IsTruncated", False),
                }
            key = request["key"]
            if action == "objects.preview":
                return self._preview(client, bucket, key, request["limitBytes"])
            if action == "objects.transfer":
                if request["method"] == "upload":
                    params = {
                        "Bucket": bucket,
                        "Key": key,
                        "ContentType": request.get(
                            "contentType", "application/octet-stream"
                        ),
                    }
                    headers = {"Content-Type": params["ContentType"]}
                    if request.get("expectedETag"):
                        params["IfMatch"] = request["expectedETag"]
                        headers["If-Match"] = request["expectedETag"]
                    elif not request.get("force"):
                        params["IfNoneMatch"] = "*"
                        headers["If-None-Match"] = "*"
                    return {
                        "url": client.generate_presigned_url(
                            "put_object", Params=params, ExpiresIn=600
                        ),
                        "headers": headers,
                        "expiresIn": 600,
                        "method": "PUT",
                    }
                return {
                    "url": client.generate_presigned_url(
                        "get_object",
                        Params={"Bucket": bucket, "Key": key},
                        ExpiresIn=600,
                    ),
                    "expiresIn": 600,
                    "method": "GET",
                }
            if action != "objects.mutate":
                raise DomainError("invalid_input", "Unsupported S3 operation")
            params = {"Bucket": bucket, "Key": key}
            if request.get("expectedETag"):
                params["IfMatch"] = request["expectedETag"]
            elif not request["force"]:
                raise DomainError(
                    "invalid_input",
                    "Provide expectedETag or explicitly force the mutation",
                )
            if request["operation"] == "delete":
                client.delete_object(**params)
            else:
                try:
                    body = base64.b64decode(request["contentBase64"], validate=True)
                except ValueError:
                    raise DomainError(
                        "invalid_input", "Invalid base64 content"
                    ) from None
                data = client.put_object(
                    **params, Body=body, ContentType=request["contentType"]
                )
                return {"affectedRows": 1, "etag": data.get("ETag")}
            return {"affectedRows": 1}
        finally:
            client.close()

    def _preview(self, client, bucket, key, limit):
        try:
            data = client.get_object(Bucket=bucket, Key=key, Range=f"bytes=0-{limit - 1}")
            with data["Body"] as stream:
                payload = stream.read(limit)
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 416:
                raise
            data = client.head_object(Bucket=bucket, Key=key)
            if data["ContentLength"]:
                raise DomainError("conflict", "Object changed; reload the preview") from None
            payload = b""
        size = int(data["ContentRange"].rsplit("/", 1)[1]) if data.get("ContentRange") else data.get("ContentLength", len(payload))
        return {
            "key": key,
            "contentBase64": base64.b64encode(payload).decode(),
            "contentType": data.get("ContentType", "application/octet-stream"),
            "etag": data.get("ETag"),
            "size": size,
            "truncated": len(payload) < size,
        }
