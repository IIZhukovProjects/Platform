"""Private Mimir gateway for dashboard reads and scoped host metric writers."""

import gzip
import hmac
import json
import os
import re
import time
import zlib
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore, Lock
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

if __package__:
    from . import otlp_gateway as otlp
else:
    import otlp_gateway as otlp


DIRECT_HEADER = "X-Platform-Direct-Host-Metrics"
INCOMPLETE_WARNING = "Recent metrics may still be queued. This result shows samples already stored by the selected replica."
READ_MODE_HEADER = "X-Platform-Metrics-Read-Mode"
INFRASTRUCTURE_TENANT = otlp.tenant_id(otlp.INFRASTRUCTURE_SCOPE)


def metrics_read_key(key):
    return hmac.digest(key, b"observability-available-metrics-v1", "sha256")


def producer_proof(key, host_id):
    if not re.fullmatch(r"vps_[0-9a-f]{32}", host_id):
        raise ValueError("Invalid host collector identity")
    return hmac.digest(key, ("direct-host-metrics-v1:" + host_id).encode(), "sha256").hex()


def annotate_result(body):
    try:
        result = json.loads(body)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(result, dict) or result.get("status") != "success" or not isinstance(result.get("data"), (dict, list)):
        return None
    warnings = result.get("warnings", [])
    if not isinstance(warnings, list) or not all(isinstance(item, str) for item in warnings):
        return None
    result["warnings"] = [*warnings, INCOMPLETE_WARNING]
    return json.dumps(result, separators=(",", ":")).encode()


def bounded_native_query(path):
    uri = urlsplit(path)
    if uri.path.endswith(("/query", "/query_range")):
        params = [(name, value) for name, value in parse_qsl(uri.query) if name != "timeout"]
        params.append(("timeout", "3s"))
        return urlunsplit(uri._replace(query=urlencode(params)))
    return path


def producer(authorization, proof):
    match = (otlp.HOST_TOKEN.fullmatch(authorization.removeprefix("Bearer "))
             if isinstance(authorization, str) and authorization.startswith("Bearer ") else None)
    if not match or not isinstance(proof, str) or not re.fullmatch("[0-9a-f]{64}", proof):
        raise ValueError("Invalid metrics producer capability")
    return authorization, proof, match[1]


def paired_validator():
    # The legacy reader and single writer run on a stdlib-only image. A paired
    # listener must have a working OTLP codec before binding its socket.
    from google.protobuf.message import DecodeError
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

    def labels(attributes, *, resource=False):
        identity = {}
        seen = set()
        for item in attributes:
            normalized = re.sub("[^a-zA-Z0-9]+", "_", item.key).strip("_")
            if not normalized or normalized in seen:
                raise ValueError("Duplicate or empty metric label")
            seen.add(normalized)
            if normalized in ("platform_vps_id", "service_instance_id", "instance"):
                if (not resource or item.key not in ("platform.vps.id", "service.instance.id")
                        or item.value.WhichOneof("value") != "string_value"):
                    raise ValueError("Ambiguous metrics identity")
                identity[item.key] = item.value.string_value
        return identity

    def validate(body, fingerprint):
        try:
            request = ExportMetricsServiceRequest.FromString(body)
            request.DiscardUnknownFields()
            # Merged singular fields and unknown wire fields must not survive
            # a round trip. Field order can vary between OTLP implementations.
            if not request.resource_metrics or request.ByteSize() != len(body):
                raise ValueError("Ambiguous metrics envelope")
            for resource in request.resource_metrics:
                identity = labels(resource.resource.attributes, resource=True)
                host = identity.get("platform.vps.id", "")
                if (not re.fullmatch(r"vps_[0-9a-f]{32}", host)
                        or identity.get("service.instance.id") != host
                        or otlp.tenant_id(host) != fingerprint or not resource.scope_metrics):
                    raise ValueError("Invalid metrics identity")
                for scope in resource.scope_metrics:
                    labels(scope.scope.attributes)
                    if not scope.metrics:
                        raise ValueError("Empty metrics scope")
                    for metric in scope.metrics:
                        labels(metric.metadata)
                        # The hostmetrics receiver sends only numeric gauges and sums.
                        kind = metric.WhichOneof("data")
                        if not metric.name or kind not in ("gauge", "sum") or not getattr(metric, kind).data_points:
                            raise ValueError("Unsupported host metric")
                        for point in getattr(metric, kind).data_points:
                            if point.WhichOneof("value") is None:
                                raise ValueError("Missing host metric value")
                            labels(point.attributes)
                            for exemplar in point.exemplars:
                                labels(exemplar.filtered_attributes)
            return request.SerializeToString()
        except (DecodeError, ValueError, RecursionError):
            return None

    return validate


class MetricsGateway(otlp.GatewayServer):
    daemon_threads = True
    request_queue_size = 24

    def __init__(self, address, read_key, *, authorization=None, proof=None, additional_producer=None):
        if len(read_key) != 32:
            raise ValueError("Invalid metrics read key")
        if (authorization is None) != (proof is None):
            raise ValueError("Incomplete metrics producer capability")
        writers = [producer(authorization, proof)] if authorization is not None else []
        self.validate_metrics = None
        if additional_producer is not None:
            if (not writers or not isinstance(additional_producer, dict)
                    or set(additional_producer) != {"vpsId", "authorization", "producerProof"}):
                raise ValueError("Invalid additional metrics producer")
            host = additional_producer["vpsId"]
            extra = producer(additional_producer["authorization"], additional_producer["producerProof"])
            if (not isinstance(host, str) or not re.fullmatch(r"vps_[0-9a-f]{32}", host)
                    or otlp.tenant_id(host) != extra[2] or extra[2] == writers[0][2]
                    or hmac.compare_digest(extra[1], proof)):
                raise ValueError("Invalid additional metrics producer identity")
            writers.append(extra)
            self.validate_metrics = paired_validator()
        self.key = read_key
        self.writers = tuple(writers)
        self.slots = BoundedSemaphore(16)
        self.read_slots = BoundedSemaphore(3)
        self.write_slots = BoundedSemaphore(2)
        self.stats_lock = Lock()
        self.writes = {"accepted": 0, "partial": 0, "failed": 0, "lastAcceptedAt": None}
        ThreadingHTTPServer.__init__(self, address, MetricsHandler)


class MetricsHandler(otlp.GatewayHandler):
    def end_headers(self):
        if getattr(self, "available_response", False):
            self.send_header(READ_MODE_HEADER, "available")
        super().end_headers()

    def do_GET(self):
        if self.path == "/healthz":
            self.reply(204)
            return
        tenant = otlp.authenticate(self.server.key, self.headers.get("Authorization", ""))
        if tenant is None:
            self.reply(401)
            return
        if self.path == "/delivery":
            if tenant != INFRASTRUCTURE_TENANT:
                self.reply(403)
                return
            with self.server.stats_lock:
                data = json.dumps(self.server.writes).encode()
            self.reply(200, data, content_type=otlp.JSON)
            return
        try:
            host, port, path = otlp.query_target(self.path)
        except ValueError:
            self.reply(400)
            return
        if host != "mimir":
            self.reply(404)
            return
        if not self.server.read_slots.acquire(blocking=False):
            self.reply(503)
            return
        try:
            status, body = otlp.read_upstream(host, port, bounded_native_query(path), tenant)
            if status == 200 and "/api/v1/status/buildinfo" not in path:
                body = annotate_result(body)
                if body is None:
                    self.reply(502)
                    return
                if len(body) > otlp.MAX_QUERY_RESPONSE:
                    self.reply(413)
                    return
            self.available_response = status == 200
            self.reply(status, body, content_type=otlp.JSON)
        finally:
            self.server.read_slots.release()

    def allowed_producer(self):
        auth = self.headers.get_all("Authorization", [])
        proof = self.headers.get_all(DIRECT_HEADER, [])
        fanout = self.headers.get_all(otlp.COLLECTION_FANOUT_HEADER, [])
        if (len(auth) != 1 or len(proof) != 1 or not auth[0].isascii() or not proof[0].isascii()
                or fanout != [otlp.COLLECTION_FANOUT_VALUE]):
            return None
        identity = None
        for authorization, signature, fingerprint in self.server.writers:
            same_auth = hmac.compare_digest(authorization, auth[0])
            same_proof = hmac.compare_digest(signature, proof[0])
            if same_auth and same_proof:
                identity = fingerprint
        return identity

    def do_POST(self):
        if self.path != "/v1/metrics":
            self.reply(404)
            return
        fingerprint = self.allowed_producer()
        if fingerprint is None:
            self.reply(401)
            return
        if not self.server.write_slots.acquire(blocking=False):
            self.reply(503)
            return
        try:
            status, body = self.read_body()
            if status == 200 and self.server.validate_metrics:
                body = self.server.validate_metrics(body, fingerprint)
                if body is None:
                    self.reply(400)
                    return
            if status == 200:
                host, port, path = otlp.ROUTES["/v1/metrics"]
                headers = {}
                status, body = otlp.post(
                    host, port, path, body,
                    {"X-Scope-OrgID": INFRASTRUCTURE_TENANT, "Accept-Encoding": "identity"},
                    response_headers=headers,
                    strict_response_body=True,
                )
                content_type = headers.get("Content-Type", "").partition(";")[0].strip().lower()
                encoding = headers.get("Content-Encoding", "identity").strip().lower()
                if status != 200 and status not in {429, 502, 503, 504} | otlp.PERMANENT_FAILURES:
                    status, body = 503, b""
                elif body and (content_type not in ("application/x-protobuf", otlp.PROTOBUF) or encoding != "identity"):
                    status, body = 503, b""
                with self.server.stats_lock:
                    if status == 200 and body in (b"", b"\x0a\x00"):
                        self.server.writes["accepted"] += 1
                        self.server.writes["lastAcceptedAt"] = int(time.time())
                    elif status == 200:
                        self.server.writes["partial"] += 1
                    else:
                        self.server.writes["failed"] += 1
            self.reply(status, body)
        finally:
            self.server.write_slots.release()

    def read_body(self):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
            return 411, b""
        if not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            return 400, b""
        length = int(lengths[0])
        # Bound decoded object growth in the pure-Python codec. The host
        # collector caps batches at 128 numeric points.
        limit = min(otlp.MAX_BODY, 256 * 1024) if self.server.validate_metrics else otlp.MAX_BODY
        if length > limit:
            return 413, b""
        encoding = self.headers.get("Content-Encoding", "identity")
        if self.headers.get_content_type() != "application/x-protobuf" or encoding not in ("identity", "gzip"):
            return 415, b""
        try:
            body = self.rfile.read(length)
        except OSError:
            return 503, b""
        if len(body) != length:
            return 503, b""
        if encoding == "gzip":
            try:
                with gzip.GzipFile(fileobj=BytesIO(body)) as stream:
                    body = stream.read(limit + 1)
            except (EOFError, OSError, zlib.error):
                return 400, b""
            if len(body) > limit:
                return 413, b""
        return 200, body


def unique_settings(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate metrics setting")
    return result


def main():
    settings = json.loads(Path(os.environ["METRICS_GATEWAY_CONFIG"]).read_text(), object_pairs_hook=unique_settings)
    if "additionalProducer" in settings and settings["additionalProducer"] is None:
        raise ValueError("Invalid additional metrics producer")
    with MetricsGateway(
        ("0.0.0.0", 4318),
        bytes.fromhex(settings["readKey"]),
        authorization=settings.get("authorization"),
        proof=settings.get("producerProof"),
        additional_producer=settings.get("additionalProducer"),
    ) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
