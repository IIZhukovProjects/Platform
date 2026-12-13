import gzip
import json
import time
from threading import Thread
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from platform_backend.modules.observability import metrics_gateway as metrics
from platform_backend.modules.observability import otlp_gateway as otlp
from platform_backend.modules.observability.project_queries import ProjectQueries
from platform_backend.common.errors import DomainError
from platform_backend.settings import Settings


KEY = b"\0" * 32
HOST = "vps_" + "1" * 32
FANOUT = otlp.COLLECTION_FANOUT_VALUE
PROJECT = "metrics-qa"
QUERY = "/read/grafana/prometheus/api/v1/query"


def readable(scope=PROJECT, key=None):
    key = metrics.metrics_read_key(KEY) if key is None else key
    return {"Authorization": "Bearer " + otlp.issue_token(key, scope, int(time.time()) + 60)}


@pytest.fixture
def writer():
    return {
        "Authorization": "Bearer " + otlp.issue_host_token(KEY, HOST),
        metrics.DIRECT_HEADER: metrics.producer_proof(KEY, HOST),
        otlp.COLLECTION_FANOUT_HEADER: FANOUT,
        "Content-Type": "application/x-protobuf",
    }


@pytest.fixture
def client(writer):
    with metrics.MetricsGateway(
        ("127.0.0.1", 0), metrics.metrics_read_key(KEY),
        authorization=writer["Authorization"], proof=writer[metrics.DIRECT_HEADER],
    ) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as http:
                yield http
        finally:
            server.shutdown()
            thread.join()


def test_available_reads_keep_real_mimir_and_report_possible_incompleteness(client, monkeypatch):
    expected = {"status": "success", "data": {"result": []}, "warnings": ["native warning"]}
    calls = []

    def upstream(host, port, path, tenant):
        calls.append((host, port, path, tenant))
        return 200, json.dumps(expected).encode()

    monkeypatch.setattr(otlp, "read_upstream", upstream)
    result = client.get(QUERY, params={"query": "vector(1)"}, headers=readable())
    assert result.status_code == 200
    assert result.json() == {**expected, "warnings": ["native warning", metrics.INCOMPLETE_WARNING]}
    assert calls == [("mimir", 9009, "/prometheus/api/v1/query?query=vector%281%29&timeout=3s", otlp.tenant_id(PROJECT))]
    assert client.get(QUERY, params={"query": "up"}, headers=readable(key=otlp.read_key(KEY))).status_code == 401
    assert client.get("/read/logs", params={"query": "up"}, headers=readable()).status_code == 400
    assert client.get("/read/traces/" + "f" * 32, headers=readable()).status_code == 404
    assert len(calls) == 1


@pytest.mark.parametrize("data", [[], ["job"], {"result":[]}])
def test_prometheus_label_series_and_panel_formats(client, monkeypatch, data):
    monkeypatch.setattr(otlp, "read_upstream", lambda *args: (200, json.dumps({"status":"success","data":data}).encode()))
    result = client.get("/read/grafana/prometheus/api/v1/labels", headers=readable())
    assert result.status_code == 200
    assert result.json()["data"] == data


@pytest.mark.parametrize(("status", "body", "expected"), [
    (503, b"", 503), (200, b"<html>", 502),
    (200, b'{"status":"error","data":{}}', 502),
    (400, b'{"status":"error"}', 400),
])
def test_mimir_failures_never_look_like_empty_success(client, monkeypatch, status, body, expected):
    monkeypatch.setattr(otlp, "read_upstream", lambda *args: (status, body))
    assert client.get(QUERY, params={"query": "up"}, headers=readable()).status_code == expected


@pytest.mark.parametrize(("native_status", "native_payload", "expected"), [
    (200, b"", 200), (200, b"\x0a\x02\x08\x01", 200), (401, b"", 503),
    (408, b"", 503), (429, b"", 429), (500, b"", 503), (400, b"", 400), (504, b"", 504),
])
def test_direct_host_metrics_only_use_native_mimir_ack(client, writer, monkeypatch, native_status, native_payload, expected):
    calls = []

    def post(host, port, path, data, headers, *, response_headers, strict_response_body):
        assert strict_response_body
        calls.append((host, port, path, data, headers))
        response_headers["Content-Type"] = "application/x-protobuf"
        return native_status, native_payload

    monkeypatch.setattr(otlp, "post", post)
    result = client.post("/v1/metrics", headers={**writer, "Content-Encoding":"gzip", "X-Scope-OrgID":"wrong"},
                         content=gzip.compress(b"synthetic-metrics"))
    assert result.status_code == expected
    assert result.content == native_payload
    assert calls == [("mimir", 9009, "/otlp/v1/metrics", b"synthetic-metrics",
                      {"X-Scope-OrgID": metrics.INFRASTRUCTURE_TENANT, "Accept-Encoding": "identity"})]
    assert client.get("/delivery", headers=readable()).status_code == 403
    receipt = client.get("/delivery", headers=readable(otlp.INFRASTRUCTURE_SCOPE)).json()
    assert receipt["accepted"] == (native_status == 200 and not native_payload)
    assert receipt["partial"] == (native_status == 200 and bool(native_payload))


def test_other_writes_never_reach_mimir(client, writer, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected native write")

    monkeypatch.setattr(otlp, "post", unexpected)
    for route in ("/v1/logs", "/v1/traces", "/prometheus/write", "/internal/replica/v1/metrics"):
        assert client.post(route, headers=writer, content=b"data").status_code == 404
    assert client.post("/v1/metrics", headers={**writer, metrics.DIRECT_HEADER:"0"*64}, content=b"data").status_code == 401
    duplicate = [*writer.items(), ("Authorization", writer["Authorization"])]
    assert client.post("/v1/metrics", headers=duplicate, content=b"data").status_code == 401
    assert client.post("/v1/metrics", headers={**writer, "Content-Encoding":"gzip"}, content=b"invalid").status_code == 400


@pytest.mark.parametrize(("wire", "length", "status"), [
    (b"", 4, 503), (b"\x0a\x02", 4, 503), (b"", 0, 200), (b"\x0a\x02\x08\x01", 4, 200),
])
def test_real_mimir_socket_never_acks_a_truncated_response(client, writer, monkeypatch, wire, length, status):
    class NativeHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", str(length))
            self.end_headers()
            self.wfile.write(wire)

    with ThreadingHTTPServer(("127.0.0.1", 0), NativeHandler) as upstream:
        monkeypatch.setitem(otlp.ROUTES, "/v1/metrics", ("127.0.0.1", upstream.server_port, "/otlp/v1/metrics"))
        thread = Thread(target=upstream.serve_forever)
        thread.start()
        try:
            result = client.post("/v1/metrics", headers=writer, content=b"fixture")
            assert result.status_code == status
            counters = client.get("/delivery", headers=readable(otlp.INFRASTRUCTURE_SCOPE)).json()
            assert counters["accepted"] == (status == 200 and not wire)
            assert counters["partial"] == (status == 200 and bool(wire))
        finally:
            upstream.shutdown()
            thread.join()


def project_queries(placements, transport):
    repo = SimpleNamespace(
        deployment_records=lambda zone: [
            {"id": 1, "site": "primary", "mesh_ip": "10.77.0.1", "job_id": "job1"},
            {"id": 2, "site": "recovery", "mesh_ip": "10.77.0.5", "job_id": "job2"},
        ],
        applied_version=lambda row, job: 26,
        signing_key=lambda zone: KEY.hex(),
    )
    zones = SimpleNamespace(repository=repo, job_lookup=lambda job: job)
    return ProjectQueries(zones, lambda **kwargs: httpx.Client(transport=httpx.MockTransport(transport)),
                          metrics_sidecars=frozenset(placements))


def test_available_reads_only_use_explicit_matching_placements_and_strict_stays_strict():
    calls = []

    def serve(request):
        bearer = request.headers["authorization"]
        calls.append(request.url.port)
        if request.url.port == 45002:
            assert otlp.authenticate(metrics.metrics_read_key(KEY), bearer) == otlp.tenant_id(PROJECT)
            return httpx.Response(200, headers={metrics.READ_MODE_HEADER:"available"},
                                  json={"status":"success", "data":[], "warnings":[metrics.INCOMPLETE_WARNING]})
        assert otlp.authenticate(otlp.read_key(KEY), bearer) == otlp.tenant_id(PROJECT)
        return httpx.Response(200, json={"status":"success", "data":{"result":[]}})

    queries = project_queries({("zone",1,"10.77.0.9"), ("zone",2,"10.77.0.5")}, serve)
    assert queries.query_zone("zone", PROJECT, "grafana/prometheus/api/v1/labels", [], available=True)["data"] == []
    assert queries.query_zone("zone", PROJECT, "metrics", {"query":"up"})["data"] == {"result":[]}
    assert calls == [45002, 30001]
    with pytest.raises(DomainError, match="not enabled"):
        queries.query_zone("other-zone", PROJECT, "grafana/prometheus/api/v1/labels", [], available=True)
    assert calls == [45002, 30001]


@pytest.mark.parametrize("warnings", [None, 42, [42], metrics.INCOMPLETE_WARNING, []])
def test_browsing_cannot_treat_unverified_or_malformed_responses_as_available(warnings):
    queries = project_queries({("zone",1,"10.77.0.1")}, lambda request: httpx.Response(
        200, headers={metrics.READ_MODE_HEADER:"available"}, json={"status":"success", "data":[], "warnings":warnings},
    ))
    with pytest.raises(DomainError, match="unavailable"):
        queries.query_zone("zone", PROJECT, "grafana/prometheus/api/v1/labels", [], available=True)


def test_native_policy_file_preserves_explicit_placement_and_scope(tmp_path):
    zone = "obs_" + "1" * 32
    env = {"PLATFORM_STATE_DIR": str(tmp_path), "PLATFORM_PUBLIC_URL": "https://platform.example",
           "PLATFORM_GRAFANA_URL": "https://grafana.example", "PLATFORM_ENCRYPTION_KEY": "test-key"}
    policy = tmp_path / "observability-metrics.json"
    policy.write_text(json.dumps({"sidecars": f"{zone}/1/10.77.0.1", "grafanaScopes": "infrastructure"}))
    policy.chmod(0o644)
    assert not Settings.load(env).observability_metrics_sidecars
    policy.chmod(0o600)
    assert Settings.load(env).observability_metrics_sidecars == frozenset({(zone, 1, "10.77.0.1")})
    assert Settings.load(env).grafana_available_metrics_scopes == frozenset({"infrastructure"})
    assert not Settings.load({**env, "PLATFORM_METRICS_SIDECARS": ""}).observability_metrics_sidecars
    real = tmp_path / "old.json"
    policy.rename(real)
    policy.symlink_to(real)
    assert not Settings.load(env).observability_metrics_sidecars
    policy.unlink()
    policy.write_bytes(b"[" * 5000 + b"]" * 5000)
    policy.chmod(0o600)
    assert not Settings.load(env).observability_metrics_sidecars
