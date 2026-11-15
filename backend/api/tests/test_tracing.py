import httpx
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from platform_backend.app import create_app
from platform_backend.infrastructure import traced_http
from platform_backend.modules.vps.tests.support import AGENT_TOKEN, TOKEN, store as store
from platform_vps_worker import worker

from agent.src.app import create_app as create_agent
from agent.src.infrastructure.tracing import Tracing, install_process_runtime


def test_request_trace_reaches_job_agent_and_database(store, monkeypatch, tmp_path):
    exporter = InMemorySpanExporter()

    def runtime(service):
        return Tracing(
            service, lambda: (True,), processor=SimpleSpanProcessor(exporter)
        )

    api_runtime, worker_runtime, agent_runtime = (
        runtime(name)
        for name in ("platform-api", "platform-vps-worker", "platform-agent")
    )
    monkeypatch.setattr("agent.src.app.Tracing", lambda *_: agent_runtime)
    app = create_app(store, TOKEN, tracing=api_runtime)
    agent = create_agent(tmp_path / "agent", AGENT_TOKEN)
    secret = "secret-query-that-must-never-appear"

    try:
        with (
            TestClient(app, client=("127.0.0.1", 50000)) as api,
            TestClient(agent, client=("127.0.0.1", 50000)) as local,
        ):

            def forward(request):
                result = local.request(
                    request.method,
                    request.url.raw_path.decode(),
                    headers=dict(request.headers),
                )
                return httpx.Response(result.status_code, json=result.json())

            class Bridge:
                def __init__(self, url, token):
                    self.client = traced_http.Client(
                        base_url=url,
                        headers={"Authorization": "Bearer " + token},
                        transport=httpx.MockTransport(forward),
                    )

                def close(self):
                    self.client.close()

                def request(self, method, path):
                    return self.client.request(
                        method, path, params={"check": secret}
                    ).json()

            monkeypatch.setattr(worker, "AgentClient", Bridge)
            trace_id = "1234567890abcdef1234567890abcdef"
            response = api.post(
                "/api/v1/vps/vps_one/observations",
                json={},
                headers={
                    "Authorization": "Bearer " + TOKEN,
                    "Idempotency-Key": "trace-test",
                    "traceparent": "00-" + trace_id + "-1234567890abcdef-01",
                },
            )
            assert response.status_code == 202
            assert response.headers["x-trace-id"] == trace_id
            install_process_runtime(worker_runtime)
            assert worker.once(store, "worker", lane="observe")
            spans = exporter.get_finished_spans()
            assert all(f"{s.context.trace_id:032x}" == trace_id for s in spans)
            assert any(s.name == "sqlite SELECT" for s in spans)
            assert any(s.name.startswith("POST /api/v1/vps/") for s in spans)
            assert any(s.name == "vps.observe" for s in spans)
            remote = next(s for s in spans if s.name == "GET /v1/system/observation")
            client = next(s for s in spans if s.name == "GET")
            assert remote.parent.span_id == client.context.span_id
            exported = str([s.to_json() for s in spans])
            for value in (secret, AGENT_TOKEN, TOKEN):
                assert value not in exported
    finally:
        install_process_runtime(None)
        worker_runtime.close()
