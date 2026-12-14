"""Private, write-only OTLP/HTTP gateway. Also shipped as a standalone agent bundle."""

import gzip
import hashlib
import hmac
import logging
import os
import re
import sqlite3
import time
import zlib
from collections import OrderedDict
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock, Thread
from urllib.parse import parse_qsl, urlencode, urlsplit

if __package__:
    from .otlp_journal import (PERMANENT_FAILURES, REPLAY_LOG, SIGNAL_LIMITS_ENV,
        Journal, PartitionedJournal, ReceiptAdmissionError, open_journal, receipt_id)
else:
    from otlp_journal import (PERMANENT_FAILURES, REPLAY_LOG, SIGNAL_LIMITS_ENV,
        Journal, PartitionedJournal, ReceiptAdmissionError, open_journal, receipt_id)

ROUTES = {
    "/v1/metrics": ("mimir", 9009, "/otlp/v1/metrics"),
    "/v1/logs": ("loki", 3100, "/otlp/v1/logs"),
    "/v1/traces": ("tempo", 4318, "/v1/traces"),
    "/loki/write": ("loki", 3100, "/loki/api/v1/push"),
    "/prometheus/write": ("mimir", 9009, "/api/v1/push"),
}
READ_ROUTES = {backend: tuple(route for route, target in ROUTES.items() if target[0] == backend)
               for backend in ('mimir', 'loki', 'tempo')}
MAX_BODY = 4 * 1024 * 1024
MAX_RESPONSE = 64 * 1024
MAX_QUERY_RESPONSE = 2 * 1024 * 1024
JSON = "application/json"
PROTOBUF = "application/protobuf"
TEXT = "text/plain"
TOKEN = re.compile(r"v1\.([0-9a-f]{40})\.([0-9]{1,12})\.([0-9a-f]{64})")


def tenant_id(project_id):
    return hashlib.sha256(project_id.encode()).hexdigest()[:40]


INFRASTRUCTURE_SCOPE = "platform:infrastructure"
HOST_TOKEN = re.compile(r"h1\.([0-9a-f]{40})\.([0-9a-f]{64})")


def issue_host_token(key, host_id):
    prefix = "h1." + tenant_id(host_id)
    signature = hmac.digest(key, ("host-collection:" + prefix).encode(), "sha256").hex()
    return prefix + "." + signature


def authenticate_host(key, authorization):
    if not authorization.startswith("Bearer "):
        return None
    token = authorization.removeprefix("Bearer ")
    if HOST_TOKEN.fullmatch(token) is None:
        return None
    prefix, signature = token.rsplit(".", 1)
    expected = hmac.digest(key, ("host-collection:" + prefix).encode(), "sha256").hex()
    return (
        tenant_id(INFRASTRUCTURE_SCOPE)
        if hmac.compare_digest(signature, expected)
        else None
    )


COLLECTION_TOKEN = re.compile(r"c1\.([0-9a-f]{40})\.([0-9a-f]{40})\.([0-9a-f]{64})")
COLLECTION_ROUTES = {"/v1/metrics", "/v1/logs", "/loki/write", "/prometheus/write"}
COLLECTION_FANOUT_HEADER = "X-Platform-Collection-Fanout"
COLLECTION_FANOUT_VALUE = "independent-sites-v1"


def issue_collection_token(key, host_id, project_id):
    """Trusted collector capability: one host, one tenant, writes only.

    This is distinct from five-minute application credentials and read tokens.
    It is installed only in root-owned collector configuration.
    """
    prefix = "c1." + tenant_id(host_id) + "." + tenant_id(project_id)
    return prefix + "." + hmac.digest(key, ("collector:" + prefix).encode(), "sha256").hex()


def authenticate_collection(key, authorization, route):
    match = COLLECTION_TOKEN.fullmatch(authorization.removeprefix("Bearer ")) if authorization.startswith("Bearer ") else None
    if match is None or route not in COLLECTION_ROUTES:
        return None
    prefix, signature = authorization[7:].rsplit(".", 1)
    expected = hmac.digest(key, ("collector:" + prefix).encode(), "sha256").hex()
    return match[2] if hmac.compare_digest(signature, expected) else None


MONITORING_READ_ROUTE = "/prometheus/read"
MONITORING_TOKEN = re.compile(r"m1\.([0-9a-f]{40})\.([0-9a-f]{64})")


def issue_monitoring_token(key, host_id):
    """Dedicated infrastructure-only Prometheus reader, never an app credential."""
    prefix = "m1." + tenant_id(host_id)
    return prefix + "." + hmac.digest(key, ("infrastructure-remote-read:" + prefix).encode(), "sha256").hex()


def authenticate_monitoring(key, authorization):
    token = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
    match = MONITORING_TOKEN.fullmatch(token)
    if match is None:
        return None
    prefix, signature = token.rsplit(".", 1)
    expected = hmac.digest(key, ("infrastructure-remote-read:" + prefix).encode(), "sha256").hex()
    return tenant_id(INFRASTRUCTURE_SCOPE) if hmac.compare_digest(signature, expected) else None


def read_key(key):
    return hmac.digest(key, b"observability-read-v1", "sha256")


def query_target(path):
    if len(path) > 8192:
        raise ValueError("Query too long")
    url = urlsplit(path)
    if url.scheme or url.netloc or url.fragment:
        raise ValueError("Invalid query path")
    if url.path.startswith("/read/grafana/"):
        return grafana_query_target(url)
    params = parse_qsl(
        url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=4
    )
    query = dict(params)
    if len(params) != len(query):
        raise ValueError("Duplicate query parameter")
    match = re.fullmatch(r"/read/traces/([0-9a-f]{32})", url.path)
    if match and not query:
        return "tempo", 3200, "/api/traces/" + match[1]
    expression = query.get("query", "")
    if not expression.strip() or len(expression.encode()) > 4096:
        raise ValueError("Invalid query expression")
    if url.path == "/read/metrics" and set(query) == {"query"}:
        return (
            "mimir",
            9009,
            "/prometheus/api/v1/query?"
            + urlencode(
                {
                    "query": expression,
                    "timeout": "5s",
                }
            ),
        )
    if url.path == "/read/metrics/range" and set(query) == {
        "query",
        "start",
        "end",
        "step",
    }:
        if not all(
            re.fullmatch(r"[0-9]{1,12}", query[key]) for key in ("start", "end", "step")
        ):
            raise ValueError("Invalid metric query parameters")
        start, end, step = (int(query[key]) for key in ("start", "end", "step"))
        if (
            not 0 < end - start <= 86400
            or not 1 <= step <= 86400
            or (end - start) // step >= 1000
        ):
            raise ValueError("Invalid metric range or resolution")
        return (
            "mimir",
            9009,
            "/prometheus/api/v1/query_range?"
            + urlencode(
                {
                    **query,
                    "timeout": "5s",
                }
            ),
        )
    if url.path == "/read/logs" and set(query) == {"query", "start", "end", "limit"}:
        if not all(
            re.fullmatch(r"[0-9]{1,19}", query[key])
            for key in ("start", "end", "limit")
        ):
            raise ValueError("Invalid log query parameters")
        start, end, limit = (int(query[key]) for key in ("start", "end", "limit"))
        if not 0 < end - start <= 3600 * 10**9 or not 1 <= limit <= 100:
            raise ValueError("Invalid log range or limit")
        return "loki", 3100, "/loki/api/v1/query_range?" + urlencode(query)
    raise ValueError("Unsupported query")


def query_media_type(path, accept):
    route = urlsplit(path).path
    if route == "/read/grafana/tempo/api/echo":
        return TEXT
    if any(item.strip() == PROTOBUF for item in accept.split(",")) and re.fullmatch(
        r"/read/grafana/tempo/api/(?:v2/)?traces/[a-f0-9]{32}", route
    ):
        return PROTOBUF
    return JSON


def grafana_query_target(url):
    _, _, _, signal, suffix = url.path.split("/", 4)
    params = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=20)
    if signal == "prometheus" and re.fullmatch(
        r"api/v1/(?:query(?:_range)?|series|labels|label/[a-zA-Z_][a-zA-Z0-9_]*/values|status/buildinfo)", suffix
    ):
        return "mimir", 9009, "/prometheus/" + suffix + "?" + urlencode(params)
    if signal == "loki" and re.fullmatch(
        r"loki/api/v1/(?:query(?:_range)?|series|labels|label/[a-zA-Z_][a-zA-Z0-9_]*/values|index/stats)", suffix
    ):
        return "loki", 3100, "/" + suffix + "?" + urlencode(params)
    if signal == "tempo" and suffix in ("api/echo", "api/status/buildinfo") and not params:
        return "tempo", 3200, "/" + suffix
    if signal == "tempo" and re.fullmatch(
        r"api/(?:v2/)?(?:traces/[a-f0-9]{32}|search|search/tags|search/tag/[A-Za-z0-9_.:-]+/values)", suffix
    ):
        return "tempo", 3200, "/" + suffix + "?" + urlencode(params)
    raise ValueError("Unsupported Grafana query")


def issue_token(key, project_id, expires):
    prefix = f"v1.{tenant_id(project_id)}.{expires}"
    return prefix + "." + hmac.digest(key, prefix.encode(), "sha256").hex()


def authenticate(key, authorization, now=None):
    if not authorization.startswith("Bearer "):
        return None
    token = authorization.removeprefix("Bearer ")
    match = TOKEN.fullmatch(token)
    if match is None:
        return None
    tenant, expires, signature = match.groups()
    expected = hmac.digest(key, token.rsplit(".", 1)[0].encode(), "sha256").hex()
    if int(expires) <= (time.time() if now is None else now):
        return None
    return tenant if hmac.compare_digest(signature, expected) else None


class ReadRecoveryGate:
    """Debounce observed local failures; never infer failure from empty data.

    State lives at the gateway, so all API replicas share the same decision.
    It proves successful local reads and bounded local backlog, not complete
    historical catch-up or health across an external network partition.
    """

    def __init__(self, *, hold_seconds=30, clock=None, max_entries=1024, idle_seconds=300):
        self.clock = clock or time.monotonic
        self.hold_seconds = hold_seconds
        self.max_entries = max_entries
        self.idle_seconds = idle_seconds
        self.lock = Lock()
        # A fresh gateway has a startup hold. Its eventual successful read is
        # still required; readiness never follows from the timer alone.
        self.started = self.clock()
        self.unknown_since = {name: self.started for name in ("mimir", "loki", "tempo")}
        self.states = OrderedDict()

    def forget_oldest(self, now):
        (_, backend), (since, _) = self.states.popitem(last=False)
        if since is None or now - since < self.hold_seconds:
            # Bounded eviction must not turn a forgotten recovering tenant
            # immediately healthy. Known healthy tenants remain unaffected.
            self.unknown_since[backend] = now

    def observe(self, tenant, backend, status):
        if status != 200 and status < 500:
            return True  # A client error is neither failure nor recovery proof.
        with self.lock:
            now = self.clock()
            while self.states and next(iter(self.states.values()))[1] < now - self.idle_seconds:
                self.forget_oldest(now)
            key = (tenant, backend)
            # First-ever tenants share the gateway startup hold. A tenant's
            # backlog or quota cannot reset another tenant's healthy state.
            since, _ = self.states.pop(key, (self.unknown_since[backend], now))
            if status >= 500:
                since, ready = None, False
            else:
                since = now if since is None else since
                ready = now - since >= self.hold_seconds
            self.states[key] = (since, now)
            while len(self.states) > self.max_entries:
                self.forget_oldest(now)
            return ready


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, address, key, *, journal=None, peer=None, ingestion_mode="two-receipt"):
        if ingestion_mode not in ("two-receipt", "available-site"):
            raise ValueError("Invalid ingestion durability mode")
        if (peer is not None or ingestion_mode == 'available-site') and journal is None:
            raise ValueError("Replication requires a durable journal")
        self.key = key
        self.journal = journal
        self.peer = peer
        self.ingestion_mode = ingestion_mode
        self.read_recovery = ReadRecoveryGate() if ingestion_mode == "available-site" else None
        self.replication_key = hmac.digest(
            key, b"observability-replication-v1", "sha256"
        )
        split = isinstance(journal, PartitionedJournal)
        # A split gateway has 32 background tasks with a peer. Leave space
        # within the existing 64-PID container budget for listener/requests.
        self.slots = BoundedSemaphore(24 if split else 32)
        # server_close() joins split request handlers before open_journal
        # releases the witness lock that excludes native restore.
        self.daemon_threads = not split
        self.read_slots = BoundedSemaphore(8)
        self.next_journal_warning = 0
        super().__init__(address, GatewayHandler)

    def replicate(self, tenant, route, data):
        return replicate_to(self.peer, self.replication_key, tenant, route, data)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            # OpenTelemetry clients treat connection failures as retryable.
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(10)
        return request, address


class GatewayHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        # Do not put request paths, header values, or payloads into logs.
        pass

    def do_GET(self):
        if self.path == "/healthz":
            # Liveness must not wait for SQLite locks or backend I/O.
            self.reply(204)
            return
        if self.path == '/readyz':
            journal = self.server.journal
            self.reply(204 if journal is not None and journal.ready else 503)
            return
        if not self.path.startswith("/read/"):
            self.reply(404)
            return
        tenant = authenticate(
            read_key(self.server.key), self.headers.get("Authorization", "")
        )
        if not tenant:
            self.reply(401)
            return
        try:
            host, port, path = query_target(self.path)
        except ValueError:
            self.reply(400)
            return
        if not self.server.read_slots.acquire(blocking=False):
            self.reply(503)
            return
        try:
            recovery = getattr(self.server, "read_recovery", None)
            if self.server.journal is not None:
                try:
                    age = self.server.journal.pending_age(tenant, READ_ROUTES[host])
                except sqlite3.Error:
                    if recovery is not None:
                        recovery.observe(tenant, host, 503)
                    self.reply(503)
                    return
                if age > 120:
                    # Positive backend backlog evidence. An empty successful
                    # query alone is never treated as unavailable or merged.
                    if recovery is not None:
                        recovery.observe(tenant, host, 503)
                    self.reply(503)
                    return
            media_type = query_media_type(self.path, self.headers.get("Accept", ""))
            status, payload = read_upstream(host, port, path, tenant, media_type)
            if recovery is not None and not recovery.observe(tenant, host, status):
                self.reply(503)
                return
            self.reply(status, payload, content_type=media_type)
        finally:
            self.server.read_slots.release()

    def do_POST(self):
        trusted_collector = False
        replication = self.path.startswith("/internal/replica")
        route = (
            self.path.removeprefix("/internal/replica") if replication else self.path
        )
        if (route not in ROUTES and route != MONITORING_READ_ROUTE) or (replication and (not self.server.peer or route == MONITORING_READ_ROUTE)):
            self.reply(404)
            return
        if route == MONITORING_READ_ROUTE:
            tenant = authenticate_monitoring(self.server.key, self.headers.get("Authorization", ""))
            if tenant is None:
                self.reply(401)
                return
        elif replication:
            tenant = self.headers.get("X-Receipt-Tenant", "")
            if not re.fullmatch(r"[0-9a-f]{40}", tenant):
                self.reply(401)
                return
        else:
            tenant = authenticate(
                self.server.key, self.headers.get("Authorization", "")
            )
            if tenant is None:
                tenant = authenticate_host(
                    self.server.key, self.headers.get("Authorization", "")
                )
                trusted_collector = tenant is not None
            if tenant is None:
                tenant = authenticate_collection(self.server.key, self.headers.get("Authorization", ""), route)
                trusted_collector = tenant is not None
            if not tenant:
                self.reply(401)
                return
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
            self.reply(411)
            return
        if not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            self.reply(400)
            return
        length = int(lengths[0])
        if length > MAX_BODY:
            self.reply(413)
            return
        encoding = self.headers.get("Content-Encoding", "identity")
        required_type = "application/x-protobuf"
        if (
            self.headers.get_content_type() != required_type
            or encoding
            not in (
                "identity",
                "gzip",
                *(("snappy",) if route in ("/prometheus/write", "/loki/write", MONITORING_READ_ROUTE) else ()),
            )
        ):
            self.reply(415)
            return
        try:
            data = self.rfile.read(length)
        except (TimeoutError, OSError):
            self.reply(408)
            return
        if len(data) != length:
            self.reply(400)
            return
        if route in ("/prometheus/write", MONITORING_READ_ROUTE) and encoding != "snappy":
            self.reply(415)
            return
        if encoding == "gzip":
            try:
                with gzip.GzipFile(fileobj=BytesIO(data)) as stream:
                    data = stream.read(MAX_BODY + 1)
            except (EOFError, OSError, zlib.error):
                self.reply(400)
                return
            if len(data) > MAX_BODY:
                self.reply(413)
                return
        if route == MONITORING_READ_ROUTE:
            if not self.server.read_slots.acquire(blocking=False):
                self.reply(503)
                return
            try:
                response_headers = {}
                status, response = post("mimir", 9009, "/prometheus/api/v1/read", data, {"X-Scope-OrgID": tenant}, response_headers=response_headers)
                self.reply(status, response, content_type=response_headers.get("Content-Type", "application/x-protobuf"),
                           content_encoding=response_headers.get("Content-Encoding"))
            finally:
                self.server.read_slots.release()
            return
        if replication and not self.verify_replication(tenant, route, data):
            self.reply(401)
            return
        if self.server.journal is None:
            self.reply(*forward(route, tenant, data))
            return
        if not replication and self.server.peer is None and self.server.ingestion_mode == "two-receipt":
            # An upstream acknowledgment is sufficient for a single-site zone.
            # Use the durable spool during backend outages, rather than writing
            # a second local copy of every accepted log/span/metric batch.
            # Replicated zones retain their existing two-receipt acknowledgment.

            status, response = forward(route, tenant, data)
            if 200 <= status < 300 or status in PERMANENT_FAILURES:
                self.reply(status, response)
                return
        try:
            # A trusted producer opting into direct fanout owns two independent
            # persistent queues. Avoid re-batching duplicates via peer replay.
            # Workload tokens cannot opt out; strict mode always requires peer.
            producer_fanout = (trusted_collector and self.server.ingestion_mode == "available-site"
                and self.headers.get(COLLECTION_FANOUT_HEADER) == COLLECTION_FANOUT_VALUE)
            peer_required = bool(self.server.peer and not replication and not producer_fanout)
            receipt = self.server.journal.append(tenant, route, data, replicate=peer_required)
        except sqlite3.Error as exc:
            now = time.monotonic()
            if now >= self.server.next_journal_warning:
                self.server.next_journal_warning = now + 30
                reason = str(exc) if isinstance(exc, ReceiptAdmissionError) else getattr(exc, "sqlite_errorname", type(exc).__name__)
                logging.warning("OTLP receipt write failed: %s", reason)
            self.reply(503)
            return
        if replication:
            proof = receipt_confirmation(
                self.server.replication_key, self.headers["X-Receipt-Signature"]
            )
            self.reply(200, proof)
            return
        if peer_required and self.server.ingestion_mode == "two-receipt":
            if not self.replicate(tenant, route, data):
                self.reply(503)
                return
            try:
                self.server.journal.replicated(receipt)
            except sqlite3.Error:
                pass  # Both copies are durable; retaining outbox only retries deduplicated data.
        self.reply(200)

    def verify_replication(self, tenant, route, data):
        stamp = self.headers.get("X-Receipt-Time", "")
        signature = self.headers.get("X-Receipt-Signature", "")
        if (
            not re.fullmatch(r"[0-9]{1,12}", stamp)
            or abs(time.time() - int(stamp)) > 120
        ):
            return False
        expected = receipt_signature(
            self.server.replication_key, stamp, tenant, route, data
        )
        return hmac.compare_digest(signature.encode(), expected.encode())

    def replicate(self, tenant, route, data):
        return self.server.replicate(tenant, route, data)

    def reply(self, status, payload=b"", *, content_type="application/x-protobuf", content_encoding=None):
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Content-Type", content_type)
        if content_encoding:
            self.send_header("Content-Encoding", content_encoding)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if payload:
            self.wfile.write(payload)


def receipt_confirmation(key, signature):
    return hmac.digest(key, b"committed:" + signature.encode(), "sha256")


def receipt_signature(key, stamp, tenant, route, data):
    digest = receipt_id(tenant, route, data)
    return hmac.digest(key, f"{stamp}.{digest}".encode(), "sha256").hex()


def replicate_to(peer, key, tenant, route, data):
    host, port = peer
    stamp = str(int(time.time()))
    signature = receipt_signature(key, stamp, tenant, route, data)
    status, proof = post(host, port, "/internal/replica" + route, data,
        {"X-Receipt-Tenant": tenant, "X-Receipt-Time": stamp, "X-Receipt-Signature": signature})
    return status == 200 and hmac.compare_digest(proof, receipt_confirmation(key, signature))


def post(host, port, path, data, headers, *, response_headers=None, diagnostic=None, strict_response_body=False):
    connection = HTTPConnection(host, port, timeout=8)
    reading_body = False
    try:
        connection.request(
            "POST",
            path,
            data,
            {
                **headers,
                "Content-Type": "application/x-protobuf",
                **({"Content-Encoding": "snappy", "X-Prometheus-Remote-Write-Version": "0.1.0"}
                   if path.endswith(("/api/v1/push", "/prometheus/write")) and not path.endswith("/loki/api/v1/push") else {}),
                **({"Content-Encoding": "snappy", "X-Prometheus-Remote-Read-Version": "0.1.0"} if path == "/prometheus/api/v1/read" else {}),
            },
        )
        response = connection.getresponse()
        status = response.status
        if diagnostic is not None:
            diagnostic.raw_status = status
        limit = MAX_QUERY_RESPONSE if path == "/prometheus/api/v1/read" else MAX_RESPONSE
        declared_length = response.length if strict_response_body else None
        reading_body = True
        payload = response.read(limit + 1)
        reading_body = False
        content_type = response.getheader("Content-Type", "").split(";", 1)[0]
        if response_headers is not None:
            for name in ("Content-Type", "Content-Encoding"):
                value = response.getheader(name)
                if value:
                    response_headers[name] = value
        if len(payload) > limit:
            if diagnostic is not None:
                diagnostic.normalization = "body_limit"
            return 502, b""
        if strict_response_body and declared_length is not None and declared_length != len(payload):
            return 503, b""
        if 300 <= status < 400:
            if diagnostic is not None:
                diagnostic.normalization = "redirect"
            return 502, b""
        if status >= 400 and content_type != "application/x-protobuf":
            payload = b""
        return status, payload
    except (TimeoutError, OSError, HTTPException):
        if diagnostic is not None:
            if reading_body:
                diagnostic.normalization = "body_read_error"
            elif diagnostic.raw_status is None:
                diagnostic.normalization = "transport_error"
            else:
                diagnostic.normalization = "response_error"
        return 503, b""
    finally:
        connection.close()


def read_upstream(host, port, path, tenant, media_type=JSON):
    connection = HTTPConnection(host, port, timeout=7)
    try:
        connection.request(
            "GET",
            path,
            headers={
                "X-Scope-OrgID": tenant,
                "Accept": media_type,
            },
        )
        response = connection.getresponse()
        if response.status != 200:
            return (response.status if response.status in (400, 404, 422) else 503), b""
        if (
            response.getheader("Content-Type", "").split(";", 1)[0]
            != media_type
        ):
            return 502, b""
        data = response.read(MAX_QUERY_RESPONSE + 1)
        return (200, data) if len(data) <= MAX_QUERY_RESPONSE else (413, b"")
    except (TimeoutError, OSError, HTTPException):
        return 503, b""
    finally:
        connection.close()


def forward(route, tenant, data, *, diagnostic=None):
    host, port, path = ROUTES[route]
    return post(host, port, path, data, {"X-Scope-OrgID": tenant}, diagnostic=diagnostic)


if __name__ == "__main__":
    logging.basicConfig()
    REPLAY_LOG.setLevel(logging.INFO)
    signing_key = bytes.fromhex(
        Path(os.environ["SIGNING_KEY_FILE"]).read_text().strip()
    )
    if len(signing_key) != 32:
        raise ValueError("Invalid signing key")
    peer_host = os.environ.get("REPLICA_HOST")
    peer = (peer_host, int(os.environ["REPLICA_PORT"])) if peer_host else None
    stop = Event()
    # Pin before schema work, so closing the initializer cannot checkpoint the
    # entire retained WAL before HTTP starts. Index preparation is bounded and
    # deferred until after listener/writer startup; readiness remains closed.
    with open_journal(os.environ['OTLP_JOURNAL_PATH'], os.environ.get(SIGNAL_LIMITS_ENV)) as journal, GatewayServer(
        ("0.0.0.0", 4318), signing_key, journal=journal, peer=peer,
        ingestion_mode=os.environ.get("INGESTION_MODE", "two-receipt")
    ) as server:
        split = isinstance(journal, PartitionedJournal)
        workers = journal.workers if split else ((journal, ROUTES),)
        threads = []

        def start(target, *args, **kwargs):
            thread = Thread(target=target, args=args, kwargs=kwargs, daemon=True)
            thread.start()
            threads.append(thread)

        try:
            for store, routes in workers:
                start(store.run_writer, stop)
                if not store.writer_ready.wait(8):
                    raise RuntimeError("Could not start a receipt writer")
                start(store.checkpoint, stop)
                start(store.maintenance, stop)
                for route in routes:
                    start(store.run, route, forward, stop, diagnostics=True)
                    if peer:
                        start(store.run_replication, server.replicate, stop, route=route)
            server.serve_forever()
        finally:
            stop.set()
            if split:
                for thread in threads:
                    thread.join()
