import pytest
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from platform_backend.modules.observability import otlp_gateway
from platform_backend.modules.observability.otlp_gateway import (
    INFRASTRUCTURE_SCOPE,
    authenticate,
    authenticate_host,
    issue_host_token,
    issue_token,
    read_key,
    tenant_id,
)


def test_host_credentials_are_bound_to_zone_and_infrastructure_write_scope():
    first, second = bytes(range(32)), b"a" * 32
    credential = "Bearer " + issue_host_token(first, "vps_one")
    assert authenticate_host(first, credential) == tenant_id(INFRASTRUCTURE_SCOPE)
    assert authenticate_host(second, credential) is None
    assert authenticate(first, credential) is None
    assert authenticate(read_key(first), credential) is None
    assert issue_host_token(first, "vps_other") != credential.removeprefix("Bearer ")
    changed_host = credential.replace(tenant_id("vps_one"), tenant_id("vps_other"))
    assert authenticate_host(first, changed_host) is None


@pytest.mark.parametrize("scope", ["lectify", INFRASTRUCTURE_SCOPE])
def test_project_and_read_tokens_do_not_authenticate_as_host(scope):
    key = bytes(range(32))
    for signer in (key, read_key(key)):
        token = "Bearer " + issue_token(signer, scope, 2_000_000_000)
        assert authenticate_host(key, token) is None


@pytest.mark.parametrize("status, queued", [(200, False), (400, False), (503, True)])
def test_host_metrics_fall_back_to_the_journal_when_mimir_is_unavailable(monkeypatch, status, queued):
    key = bytes(range(32))
    payload = b"host-metric"
    appended, replies = [], []
    journal = SimpleNamespace(append=lambda *args, **kwargs: appended.append(args))
    handler = object.__new__(otlp_gateway.GatewayHandler)
    handler.server = SimpleNamespace(key=key, journal=journal, peer=None, ingestion_mode='two-receipt')
    handler.path = "/v1/metrics"
    handler.headers = Message()
    handler.headers["Authorization"] = "Bearer " + issue_host_token(key, "vps_one")
    handler.headers["Content-Length"] = str(len(payload))
    handler.headers["Content-Type"] = "application/x-protobuf"
    handler.rfile = BytesIO(payload)
    handler.reply = lambda code, *args: replies.append(code)

    def ingest(route, tenant, data):
        assert (route, tenant, data) == ("/v1/metrics", tenant_id(INFRASTRUCTURE_SCOPE), payload)
        return status, b""

    monkeypatch.setattr(otlp_gateway, "forward", ingest)
    handler.do_POST()
    assert bool(appended) == queued
    assert replies == [200 if queued else status]


def test_grafana_tempo_reads_preserve_the_negotiated_format_and_tenant(monkeypatch):
    from threading import BoundedSemaphore
    from time import time

    key = bytes(range(32))
    trace_path = "/read/grafana/tempo/api/v2/traces/" + "a" * 32
    reply = []
    handler = object.__new__(otlp_gateway.GatewayHandler)
    handler.server = SimpleNamespace(key=key, read_slots=BoundedSemaphore(1), journal=None)
    handler.path = trace_path
    handler.headers = Message()
    handler.headers["Authorization"] = "Bearer " + issue_token(read_key(key), "platform", int(time()) + 30)
    handler.reply = lambda status, body, *, content_type: reply.append((status, body, content_type))
    payload = b"\x0a\x03\x0a\x01\x00"

    class Tempo:
        def __init__(self, host, port, *, timeout):
            assert (host, port) == ("tempo", 3200)

        def request(self, method, path, *, headers):
            assert method == "GET"
            assert path.rstrip("?") == trace_path.removeprefix("/read/grafana/tempo")
            assert headers == {"X-Scope-OrgID": tenant_id("platform"), "Accept": otlp_gateway.PROTOBUF}

        def getresponse(self):
            return SimpleNamespace(
                status=200,
                getheader=lambda *_: otlp_gateway.PROTOBUF,
                read=lambda limit: payload,
            )

        def close(self):
            pass

    monkeypatch.setattr(otlp_gateway, "HTTPConnection", Tempo)
    handler.headers["Accept"] = otlp_gateway.PROTOBUF
    handler.do_GET()
    assert reply == [(200, payload, otlp_gateway.PROTOBUF)]
