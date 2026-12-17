"""Opt-in local Docker E2E. Uses isolated IPs/ports, never touches a real VPS.

PLATFORM_TEST_PUBLIC_PROXY_DOCKER=1 pytest .../test_public_proxy_e2e.py
The API, queue worker, agent HTTP tasks and nginx are real. An adapter maps VPS
addresses to isolated containers and Docker Desktop loopback-published ports.
"""

import json
import os
import socket
import ssl
import subprocess
import time
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from ipaddress import ip_network
from uuid import uuid4

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from sqlalchemy import insert

from agent.src.app import create_app as agent_app
from agent.src.modules.public_proxy import CERTBOT_IMAGE, NGINX_IMAGE
from agent.src.settings import Settings as AgentSettings
from platform_backend.app import create_app
from platform_backend.infrastructure.vps.client import agent_connection_scope
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.projects.service import ProjectService
from platform_backend.modules.traffic.repository import TrafficRepository
from platform_backend.modules.vps.repository import hosts
from platform_backend.modules.vps.tests.support import AGENT_TOKEN, TOKEN
from platform_backend.modules.vps.tests.support import store as store
from platform_vps_worker import worker

pytestmark = pytest.mark.skipif(
    os.environ.get("PLATFORM_TEST_PUBLIC_PROXY_DOCKER") != "1",
    reason="Opt-in Docker public proxy E2E",
)


def docker(*args, check=True):
    result = subprocess.run(
        ["docker", *args], capture_output=True, timeout=90, check=False
    )
    if check and result.returncode:
        raise RuntimeError(result.stderr.decode()[-1500:])
    return result.stdout


def tls_request(port, path="/"):
    context = ssl._create_unverified_context()
    with (
        socket.create_connection(("127.0.0.1", port), timeout=5) as stream,
        context.wrap_socket(stream, server_hostname="api.example.test") as secure,
    ):
        secure.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: api.example.test\r\nConnection: close\r\n\r\n"
            ).encode()
        )
        result = b""
        while data := secure.recv(65536):
            result += data
    return result.split(b"\r\n\r\n", 1)[1].decode().strip()


def certificate(hostname="api.example.test"):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=90))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(hostname)]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    return {
        "fullchain": cert.public_bytes(serialization.Encoding.PEM).decode(),
        "privateKey": key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
    }, cert.not_valid_after_utc.timestamp()


@pytest.mark.parametrize("with_acme", [False, True])
def test_api_worker_agent_two_public_proxies_balancing_tls_and_removal(
    store, tmp_path, monkeypatch, with_acme
):
    suffix = uuid4().hex[:10]
    network = "platform-edge-e2e-" + suffix
    subnet = "172.30.217.0/24"
    proxies = []
    backends = []
    clients = {}
    stack = ExitStack()
    docker("network", "create", "--subnet", subnet, network)
    try:
        fixture_dir = tmp_path / "pebble"
        fixture_dir.mkdir(mode=0o755)
        ca_path = fixture_dir / "pebble-tls.crt"
        if with_acme:
            ca, _ = certificate("pebble")
            ca_path.write_text(ca["fullchain"])
            (fixture_dir / "pebble-tls.key").write_text(ca["privateKey"])
            (fixture_dir / "pebble-config.json").write_text(
                json.dumps(
                    {
                        "pebble": {
                            "listenAddress": "0.0.0.0:14000",
                            "managementListenAddress": "0.0.0.0:15000",
                            "certificate": "/fixture/pebble-tls.crt",
                            "privateKey": "/fixture/pebble-tls.key",
                            "httpPort": 80,
                            "tlsPort": 443,
                            "externalAccountBindingRequired": False,
                            "retryAfter": {"authz": 1, "order": 1},
                        }
                    }
                )
            )
            docker(
                "run",
                "-d",
                "--name",
                "pebble-" + suffix,
                "--network",
                network,
                "--network-alias",
                "pebble",
                "-e",
                "PEBBLE_VA_NOSLEEP=1",
                "-e",
                "PEBBLE_WFE_NONCEREJECT=0",
                "--mount",
                f"type=bind,src={fixture_dir},dst=/fixture,readonly",
                "ghcr.io/letsencrypt/pebble:latest",
                "-config",
                "/fixture/pebble-config.json",
                "-strict=false",
            )
        for index in (1, 2):
            name = f"platform-edge-backend-{suffix}-{index}"
            config = tmp_path / f"backend{index}.conf"
            config.write_text(
                f'events {{}} http {{ server {{ listen 8080; location / {{ return 200 "backend-{index}"; }} }} }}'
            )
            docker(
                "run",
                "-d",
                "--name",
                name,
                "--network",
                network,
                "--ip",
                f"172.30.217.{10 + index}",
                "--mount",
                f"type=bind,src={config},dst=/etc/nginx/nginx.conf,readonly",
                NGINX_IMAGE,
            )
            backends.append(name)
        for index in (1, 2):
            identity = f"edge_vps_{index}"
            address = f"172.30.217.{20 + index}"
            directory = tmp_path / f"agent{index}"
            settings = replace(
                AgentSettings.load(directory, AGENT_TOKEN),
                private_ip=address,
                host=address,
                wg_network=ip_network(subnet),
                ingress_config=directory / "private-ingress" / "nginx.conf",
            )
            app = agent_app(settings=settings)
            settings.ingress_config.write_text("private ingress sentinel")
            client = stack.enter_context(
                TestClient(
                    app,
                    client=("172.30.217.100", 50000),
                    headers={"Authorization": "Bearer " + AGENT_TOKEN},
                )
            )
            runtime = app.state.data_runtime
            original = runtime.run

            def run(args, *, _original=original, _address=address, _index=index, **kw):
                args = list(args)
                for i, arg in enumerate(args):
                    if arg.startswith("platform-public-edge_"):
                        args[i] = arg + f"-{_index}"
                    elif arg.startswith("name=^platform-public-edge_"):
                        args[i] = arg.replace("$", f"-{_index}$")
                if CERTBOT_IMAGE in args:
                    args[3:3] = [
                        "--network",
                        network,
                        "--env",
                        "REQUESTS_CA_BUNDLE=/fixture-ca.crt",
                        "--mount",
                        f"type=bind,src={ca_path},dst=/fixture-ca.crt,readonly",
                    ]
                    args.extend(["--server", "https://pebble:14000/dir"])
                    result = subprocess.run(
                        args, capture_output=True, timeout=240, check=False
                    )
                    if result.returncode:
                        print(
                            "Local ACME fixture failure:",
                            result.stderr.decode()[-3000:],
                            flush=True,
                        )
                        raise RuntimeError("Local ACME fixture command failed")
                    return result.stdout
                if args[:3] == ["docker", "run", "-d"]:
                    args[3:3] = ["--network", network, "--ip", _address]
                    if _index == 2:
                        args[3:3] = ["--network-alias", "api.example.test"]
                    for i, arg in enumerate(args):
                        if arg == "-p":
                            args[i + 1] = "127.0.0.1:0:" + args[i + 1].rsplit(":", 1)[1]
                return _original(args, **kw)

            monkeypatch.setattr(runtime, "run", run)
            clients["http://" + identity] = client
            with store.engine.begin() as c:
                c.execute(
                    insert(hosts).values(
                        id=identity,
                        name=identity,
                        mesh_ip=address,
                        status="ready",
                        public=json.dumps({"agentUrl": "http://" + identity}),
                        credential=store.encrypt({"agent_token": AGENT_TOKEN}),
                        observation="{}",
                        updated_at=time.time(),
                    )
                )
        for index in (1, 2):
            with store.engine.begin() as c:
                c.execute(
                    insert(hosts).values(
                        id=f"app_vps_{index}",
                        name=f"app_vps_{index}",
                        mesh_ip=f"172.30.217.{10 + index}",
                        status="ready",
                        public="{}",
                        credential=store.encrypt({}),
                        observation="{}",
                        updated_at=time.time(),
                    )
                )

        class Connection:
            def __init__(self, url, token):
                self.client = clients[url]

            def request(self, method, path, data=None):
                response = self.client.request(method, path, json=data)
                response.raise_for_status()
                return response.json()

            def close(self):
                pass

        admin = Principal("service:control", True)
        projects = ProjectService(
            ProjectRepository(store.engine), {"github": lambda u: u}
        )
        project = projects.create_project(admin, "E2E")
        app = projects.add_application(
            admin,
            project.id,
            "API",
            "github",
            "https://github.com/example/app.git",
            None,
            ["prod"],
        )
        service = projects.create_service(admin, app.id, {"key": "api", "name": "API"})
        env = projects.repository.all("environments", application_id=app.id)[0]
        backend = {
            "id": "api",
            "projectId": project.id,
            "applicationId": app.id,
            "environmentId": env.id,
            "serviceId": service.id,
            "replicas": [
                {"id": f"r{i}", "vpsId": f"app_vps_{i}", "port": 8080} for i in (1, 2)
            ],
        }
        only_two = {**backend, "id": "only_two", "replicas": [backend["replicas"][1]]}
        spec = {
            "name": "E2E public",
            "acmeEmail": "admin@example.test",
            "nodes": [
                {"vpsId": f"edge_vps_{i}", "bindAddress": f"192.0.2.{i}"}
                for i in (1, 2)
            ],
            "backends": [backend, only_two],
            "routes": [
                {
                    "id": "api",
                    "hostname": "api.example.test",
                    "pathPrefix": "/",
                    "backendPoolId": "api",
                    "tls": "automatic",
                },
                {
                    "id": "special",
                    "hostname": "api.example.test",
                    "pathPrefix": "/special",
                    "backendPoolId": "only_two",
                    "tls": "automatic",
                },
            ],
        }
        with (
            TestClient(
                create_app(store, TOKEN), headers={"Authorization": "Bearer " + TOKEN}
            ) as api,
            agent_connection_scope(Connection),
        ):
            response = api.post("/api/v1/traffic/pools", json=spec)
            assert response.status_code == 201, response.text
            pool = response.json()
            identity = pool["id"]
            url = "/api/v1/traffic/pools/" + identity
            cert, expiry = certificate()
            if not with_acme:
                TrafficRepository(store).save_certificate(
                    identity, "api.example.test", cert, expiry
                )
            for _ in range(2):
                assert worker.once(store, "edge-e2e", lane="control")
            deployments = api.get(url + "/deployments").json()
            assert all(d["status"] == "succeeded" for d in deployments), deployments
            if with_acme:
                from platform_vps_worker.traffic import schedule_certificates

                schedule_certificates(store)
                assert worker.once(store, "edge-e2e", lane="control")
                operation = TrafficRepository(store).certificate_operation(identity)
                assert operation["status"] == "succeeded", operation["error"]
                for _ in range(2):
                    assert worker.once(store, "edge-e2e", lane="control")
                assert TrafficRepository(store).certificate_records(identity)
            ports = []
            for i in (1, 2):
                name = "platform-public-" + identity
                proxies.append(name)
                # Each agent has the same logical container name; the adapter adds a host suffix below.
                inspected = json.loads(docker("inspect", name + f"-{i}"))[0]
                binding = inspected["NetworkSettings"]["Ports"]
                ports.append(
                    (
                        int(binding["80/tcp"][0]["HostPort"]),
                        int(binding["443/tcp"][0]["HostPort"]),
                    )
                )
            leader_root = (
                tmp_path
                / "agent1"
                / "data-runtime"
                / "instances"
                / ("edge-" + identity)
                / "public-proxy"
                / "acme"
            )
            challenge = leader_root / ".well-known" / "acme-challenge" / "test-token"
            challenge.parent.mkdir(parents=True, exist_ok=True)
            challenge.write_text("proof-from-leader")
            for http_port, https_port in ports:
                with httpx.Client(trust_env=False) as http:
                    assert (
                        http.get(
                            f"http://127.0.0.1:{http_port}/",
                            headers={"Host": "api.example.test"},
                        ).status_code
                        == 308
                    )
                with httpx.Client(trust_env=False) as http:
                    challenge_response = http.get(
                        f"http://127.0.0.1:{http_port}/.well-known/acme-challenge/test-token",
                        headers={"Host": "api.example.test"},
                    )
                    assert challenge_response.status_code == 200, (
                        challenge_response.text
                    )
                    assert challenge_response.text == "proof-from-leader"
                assert {tls_request(https_port) for _ in range(12)} == {
                    "backend-1",
                    "backend-2",
                }
                assert tls_request(https_port, "/special") == "backend-2"
            TrafficRepository(store).schedule_observations()
            for _ in range(2):
                assert worker.once(store, "edge-e2e", lane="control")
            assert all(
                d["runtimeStatus"] == "running"
                for d in api.get(url + "/deployments").json()
            )
            docker("stop", backends[0])
            assert {tls_request(ports[0][1]) for _ in range(4)} == {"backend-2"}
            docker("start", backends[0])
            spec["backends"][0]["replicas"][1]["state"] = "draining"
            response = api.put(url, json={"revision": 1, "spec": spec})
            assert response.status_code == 200, response.text
            for _ in range(2):
                assert worker.once(store, "edge-e2e", lane="control")
            assert {tls_request(ports[1][1]) for _ in range(4)} == {"backend-1"}
            revision = 2
            if with_acme:
                from agent.src.modules.public_proxy import PublicProxy

                original_wait = PublicProxy.wait_version

                def fail_activation(manager, name, digest):
                    if (
                        str(tmp_path / "agent1") in str(manager.root)
                        and digest != manager.current()["digest"]
                    ):
                        raise RuntimeError("Injected activation failure")
                    return original_wait(manager, name, digest)

                spec["backends"][0]["replicas"][0]["state"] = "disabled"
                spec["backends"][0]["replicas"][1]["state"] = "ready"
                with monkeypatch.context() as patch:
                    patch.setattr(PublicProxy, "wait_version", fail_activation)
                    assert (
                        api.put(url, json={"revision": 2, "spec": spec}).status_code
                        == 200
                    )
                    for _ in range(2):
                        assert worker.once(store, "edge-e2e", lane="control")
                states = api.get(url + "/deployments").json()
                failed = next(d for d in states if d["vpsId"] == "edge_vps_1")
                assert (
                    failed["status"] == "needs_attention"
                    and failed["appliedRevision"] == 2
                )
                assert failed["error"] == "PUBLIC_PROXY_APPLY_FAILED"
                deadline = time.monotonic() + 5
                while tls_request(ports[0][1]) != "backend-1":
                    assert time.monotonic() < deadline
                    time.sleep(0.1)
                assert api.post(url + "/reconcile").status_code == 202
                for _ in range(2):
                    assert worker.once(store, "edge-e2e", lane="control")
                assert {tls_request(ports[0][1]) for _ in range(4)} == {"backend-2"}
                revision = 3
            for i in (1, 2):
                assert (
                    tmp_path / f"agent{i}" / "private-ingress" / "nginx.conf"
                ).read_text() == "private ingress sentinel"
            assert (
                api.request("DELETE", url, json={"revision": revision}).status_code
                == 202
            )
            for _ in range(2):
                assert worker.once(store, "edge-e2e", lane="control")
            assert api.get(url).status_code == 404
    finally:
        for index in (1, 2):
            # The logical name is derived from the API; collect only containers carrying this test network.
            names = (
                docker("ps", "-aq", "--filter", "network=" + network).decode().split()
            )
            for name in names:
                docker("rm", "-f", name, check=False)
        stack.close()
        docker("network", "rm", network, check=False)
