"""Execute the generated GitHub Actions shell against a real local API server."""

import os
import shutil
import socket
import subprocess
import threading
import time

import jwt
import pytest
import uvicorn
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Request
from platform_backend.infrastructure.documentation_workflow import workflow_yaml
from platform_backend.infrastructure.github_oidc import ISSUER, GitHubActionsIdentity
from platform_backend.modules.identity.permissions import Principal

from mock.app import create_app


@pytest.mark.skipif(
    not shutil.which("curl") or not shutil.which("jq"),
    reason="Workflow test needs curl and jq, as provided by GitHub ubuntu-latest",
)
@pytest.mark.parametrize("failed", [False, True])
def test_generated_workflow_executes_ci_publish_and_waits(failed):
    app = create_app(delay=0)
    service = app.state.documentation
    source = service.list(Principal("user_admin", True))[0]
    commit = "e" * 40 if failed else "d" * 40
    if failed:
        service.provider.head = lambda _: commit
        service.provider.directory = (
            lambda *_: {}
        )  # invalid manifest must make the workflow fail
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    public_url = "http://127.0.0.1:" + str(sock.getsockname()[1])
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    public.update(kid="workflow-test", use="sig")
    service.oidc = GitHubActionsIdentity(public_url, lambda: {"keys": [public]})
    token_requests = []

    @app.get("/test-oidc")
    def oidc(request: Request):
        assert request.headers["authorization"] == "bearer test-runner-only"
        assert request.query_params["audience"] == service.oidc.audience
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": service.oidc.audience,
            "sub": "repo:" + source.repositoryName + ":ref:refs/heads/main",
            "iat": now,
            "nbf": now,
            "exp": now + 300,
            "repository": source.repositoryName,
            "repository_id": source.githubRepositoryId,
            "ref": "refs/heads/main",
            "sha": commit,
            "event_name": "push",
            "workflow_ref": source.repositoryName
            + "/.github/workflows/platform-docs.yml@refs/heads/main",
        }
        token_requests.append(now)
        return {
            "value": jwt.encode(
                claims, key, algorithm="RS256", headers={"kid": "workflow-test"}
            )
        }

    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        workflow = yaml.safe_load(workflow_yaml(source, public_url))
        step = workflow["jobs"]["publish"]["steps"][0]
        env = {
            "PATH": os.environ["PATH"],
            **step["env"],
            "ACTIONS_ID_TOKEN_REQUEST_URL": public_url + "/test-oidc?test=1",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "test-runner-only",
        }
        result = subprocess.run(
            ["bash", "-s"],
            input=step["run"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
            timeout=20,
        )
        assert result.returncode == (1 if failed else 0), result.stderr
        assert (
            '"status":"failed"' in result.stdout
            if failed
            else "Documentation unchanged" in result.stdout
        )
        assert len(token_requests) >= 2
        events = app.state.network_access.repository.events(
            user_id="github-actions:" + source.githubRepositoryId
        )
        assert any(e["method"] == "POST" and e["status"] == 202 for e in events)
        assert any(e["method"] == "GET" and e["status"] == 200 for e in events)
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        assert not thread.is_alive()
