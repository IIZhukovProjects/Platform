"""GitHub protocol, installation credentials and snapshot bounds without external IO."""

import base64
from dataclasses import replace
from datetime import datetime, timezone, timedelta
import json

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa, padding
from platform_backend.settings import Settings
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.github import GitHubProvider
from platform_backend.modules.projects.models import Repository


def test_installation_auth_snapshot_and_token_cache(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "private.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    settings = replace(
        Settings.load({}),
        github_app_id="123",
        github_installation_id="456",
        github_private_key_file=str(path),
    )
    requests = []
    content = b"service: {name: api}"

    def handle(request):
        requests.append(request)
        path = request.url.path
        if path == "/app/installations/456/access_tokens":
            jwt = request.headers["authorization"].removeprefix("Bearer ")
            header, payload, signature = jwt.split(".")
            key.public_key().verify(
                base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)),
                (header + "." + payload).encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            assert (
                json.loads(
                    base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
                )["iss"]
                == "123"
            )
            assert json.loads(request.content)["permissions"]["contents"] == "read"
            return httpx.Response(
                201,
                json={
                    "token": "test-installation-token",
                    "expires_at": (
                        datetime.now(timezone.utc) + timedelta(hours=1)
                    ).isoformat(),
                },
            )
        assert request.headers["authorization"] == "Bearer test-installation-token"
        if path == "/repos/example/repo":
            return httpx.Response(200, json={"default_branch": "main"})
        if "/commits/" in path:
            return httpx.Response(200, json={"sha": "a" * 40})
        if "/git/trees/" in path:
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {
                            "path": "api/service.yaml",
                            "type": "blob",
                            "mode": "100644",
                            "size": len(content),
                            "sha": "b" * 40,
                        },
                        {
                            "path": "deploy.yaml",
                            "type": "blob",
                            "mode": "100644",
                            "sha": "c" * 40,
                        },
                    ],
                },
            )
        if "/git/blobs/" in path:
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(content).decode(),
                },
            )
        raise AssertionError(path)

    provider = GitHubProvider(settings, transport=httpx.MockTransport(handle))
    repository = Repository(
        id="repo", provider="github", url="https://github.com/example/repo.git"
    )
    try:
        commit = provider.head(repository)
        snapshot = provider.snapshot(repository, commit, {"service.yaml"})
        assert snapshot.files == {"api/service.yaml": content}
        assert provider.head(repository) == commit
        assert sum(r.url.path.startswith("/app/") for r in requests) == 1
        provider.expires = 0
        provider.head(repository)
        assert sum(r.url.path.startswith("/app/") for r in requests) == 2
    finally:
        provider.close()


@pytest.mark.parametrize(
    "tree",
    [
        {"truncated": True, "tree": []},
        {
            "truncated": False,
            "tree": [
                {
                    "path": "service.yaml",
                    "type": "blob",
                    "mode": "120000",
                    "sha": "a" * 40,
                }
            ],
        },
        {
            "truncated": False,
            "tree": [
                {
                    "path": "service.yaml",
                    "type": "blob",
                    "mode": "100644",
                    "size": 65537,
                    "sha": "a" * 40,
                }
            ],
        },
    ],
)
def test_incomplete_or_unsafe_tree_fails(tree):
    provider = GitHubProvider(
        Settings.load({}),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=tree)),
    )
    provider.token = "test"
    provider.expires = 10**12
    try:
        with pytest.raises(DomainError):
            provider.snapshot(
                Repository(id="r", provider="github", url="https://github.com/a/b"),
                "a" * 40,
                {"service.yaml"},
            )
    finally:
        provider.close()


def test_upstream_error_does_not_leak_body_or_token():
    provider = GitHubProvider(
        Settings.load({}),
        transport=httpx.MockTransport(
            lambda _: httpx.Response(403, text="SECRET UPSTREAM BODY")
        ),
    )
    provider.token = "SECRET TOKEN"
    provider.expires = 10**12
    try:
        with pytest.raises(DomainError) as error:
            provider.head(
                Repository(id="r", provider="github", url="https://github.com/a/b")
            )
        assert "SECRET" not in str(error.value)
    finally:
        provider.close()
