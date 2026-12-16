import json
from ipaddress import ip_network
from types import SimpleNamespace

import pytest

from agent.src.modules.public_proxy import PublicProxy, render
from agent.src.tasks.proxy.models import Configuration

POOL = "edge_" + "a" * 32


def spec(**overrides):
    return Configuration.model_validate(
        {
            "poolId": POOL,
            "revision": 1,
            "bindAddress": "192.0.2.1",
            "meshAddress": "10.77.0.2",
            "challengeLeader": "10.77.0.2",
            "backends": [
                {
                    "id": "api",
                    "algorithm": "least_conn",
                    "endpoints": [
                        {"ip": "10.77.0.3", "port": 8080, "weight": 1},
                        {"ip": "10.77.0.4", "port": 8080, "weight": 2},
                    ],
                }
            ],
            "routes": [
                {
                    "hostname": "api.example.com",
                    "pathPrefix": "/",
                    "backendPoolId": "api",
                    "tls": "disabled",
                }
            ],
            **overrides,
        }
    )


def test_external_proxy_does_not_use_private_ingress_and_blocks_unready_tls():
    cfg = spec()
    text = render(cfg, "digest")
    assert "server 10.77.0.3:8080 weight=1" in text
    assert "server 10.77.0.4:8080 weight=2" in text
    assert "least_conn;" in text and "X-Forwarded-For $remote_addr" in text
    assert "ingress.sqlite3" not in text and "127.0.0.1:8080" not in text
    cfg.routes[0].tls = "automatic"
    assert "location / { return 503; }" in render(cfg, "digest")
    assert "ssl_reject_handshake on" in render(cfg, "digest")


def test_mesh_restrictions_and_no_backend_are_explicit():
    cfg = spec()
    cfg.backends[0].endpoints[0].ip = "8.8.8.8"
    with pytest.raises(ValueError, match="WireGuard"):
        cfg.validate_network("10.77.0.0/24")
    cfg = spec()
    cfg.bindAddress = "10.77.0.10"
    with pytest.raises(ValueError, match="public interface"):
        cfg.validate_network("10.77.0.0/24")
    cfg = spec()
    cfg.backends[0].endpoints = []
    text = render(cfg, "digest")
    assert "upstream u_api" not in text and "return 503;" in text


def test_failed_validation_preserves_active_configuration(tmp_path):
    calls = []

    class Runtime:
        settings = SimpleNamespace(
            wg_network=ip_network("10.77.0.0/24"), private_ip="10.77.0.2"
        )

        def write(self, p, text):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)

        def run(self, args, **_):
            calls.append(args)
            if "-t" in args:
                raise RuntimeError("Invalid config")

    manager = PublicProxy(Runtime(), tmp_path)
    manager.runtime.write(manager.config / "nginx.conf", "old config")
    manager.runtime.write(manager.marker, json.dumps({"revision": 1, "digest": "old"}))
    with pytest.raises(RuntimeError, match="PUBLIC_PROXY_CONFIG_INVALID"):
        manager.apply(spec(revision=2).model_dump())
    assert (manager.config / "nginx.conf").read_text() == "old config"
    assert manager.current()["revision"] == 1
    assert all("reload" not in call for call in calls)


def test_stale_revision_and_wrong_host_rejected(tmp_path):
    class Runtime:
        settings = SimpleNamespace(
            wg_network=ip_network("10.77.0.0/24"), private_ip="10.77.0.2"
        )

        def write(self, p, text):
            p.write_text(text)

        def run(self, *args, **kw):
            pytest.fail("No commands should run")

    manager = PublicProxy(Runtime(), tmp_path)
    manager.marker.write_text(json.dumps({"revision": 3}))
    with pytest.raises(ValueError, match="Stale"):
        manager.apply(spec().model_dump())
    with pytest.raises(ValueError, match="Wrong agent"):
        manager.apply(spec(meshAddress="10.77.0.3").model_dump())


def test_public_status_requires_platform_auth_and_does_not_create_proxy(tmp_path):
    from fastapi.testclient import TestClient

    from agent.src.app import create_app

    token = "test-public-agent-token-not-production"
    with TestClient(create_app(tmp_path, token), client=("127.0.0.1", 50000)) as client:
        url = "/v1/public-proxy/" + POOL + "/status"
        assert client.get(url).status_code == 401
        response = client.get(url, headers={"Authorization": "Bearer " + token})
        assert response.status_code == 200 and response.json()["state"] == "absent"
        assert not (tmp_path / "data-runtime" / "instances" / ("edge-" + POOL)).exists()


def test_pool_502_page_uses_exact_root_location_and_escapes_text():
    from agent.src.modules.public_proxy import page_filename, unavailable_page

    cfg = spec(
        unavailablePage={"title": "Наш пул", "message": '<script>alert("x")</script>'}
    )
    page = unavailable_page(cfg)
    assert "Наш пул" in page and "&lt;script&gt;" in page
    assert "<script>" not in page
    text = render(cfg, "digest")
    fallback = "/" + page_filename(page)
    assert (
        f"location = / {{\nproxy_intercept_errors on;\nerror_page 502 =502 {fallback};"
        in text
    )
    assert f"location = {fallback} {{\ninternal;" in text
    prefix = text.split("location ^~ / {")[-1]
    assert "error_page" not in prefix
    assert page_filename(page) != page_filename(unavailable_page(spec()))


@pytest.mark.parametrize("action", ["public-proxy", "public-certificate"])
@pytest.mark.parametrize("failed", [False, True])
def test_proxy_tasks_keep_pool_lock_receipt_and_idempotency(
    tmp_path, monkeypatch, action, failed
):
    import fcntl

    from agent.src.modules.public_proxy import PublicProxyError
    from agent.src.settings import Settings
    from agent.src.tasks.runtime import DataRuntime, DataTask

    runtime = DataRuntime(Settings.load(tmp_path, "proxy-test-token-long-enough"))
    calls = []
    pool_root = runtime.root / "instances" / ("edge-" + POOL)

    class Manager:
        def __init__(self, executor, root):
            assert executor is runtime
            assert root == pool_root

        def apply(self, payload):
            return self.execute("public-proxy", payload)

        def certificate(self, payload):
            return self.execute("public-certificate", payload)

        def execute(self, operation, payload):
            with open(pool_root / "public.lock", "a") as lock:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            calls.append((operation, payload))
            if failed:
                raise PublicProxyError("PUBLIC_PROXY_CONFIG_INVALID")
            return {"revision": 2}

    monkeypatch.setattr("agent.src.modules.public_proxy.PublicProxy", Manager)
    payload = {"poolId": POOL, "revision": 2}
    request = DataTask(
        taskId="proxy-task",
        instanceId="proxy-operation",
        fence=1,
        action=action,
        payload=json.dumps(payload),
    )
    try:
        runtime.submit(request)
        result = runtime.wait(request.taskId, 3)
        assert result["status"] == ("failed" if failed else "succeeded")
        if failed:
            assert result["result"]["errorCode"] == "PUBLIC_PROXY_CONFIG_INVALID"
        else:
            assert result["result"] == {"revision": 2}
        assert runtime.submit(request) == result
        assert calls == [(action, payload)]
    finally:
        runtime.close()
