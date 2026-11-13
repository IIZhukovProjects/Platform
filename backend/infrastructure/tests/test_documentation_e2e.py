"""Opt-in real S3 roundtrip through signed CI -> API -> queue -> compiler -> private HTML."""

import base64
import json
import os
import time
from dataclasses import replace
from uuid import uuid4

import boto3
import httpx
import jwt
import pytest
from botocore.config import Config
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from platform_backend.infrastructure.documentation import (
    DocumentationGitHub,
    DocumentationS3,
)
from platform_backend.infrastructure.github_oidc import ISSUER, GitHubActionsIdentity
from platform_backend.modules.identity.permissions import Principal

from mock.app import create_app
from mock.runtime import PASSWORD

pytestmark = pytest.mark.skipif(
    not os.environ.get("PLATFORM_TEST_DOCUMENTATION_S3"),
    reason="Set PLATFORM_TEST_DOCUMENTATION_S3 to a temporary local MinIO endpoint",
)


def test_ci_github_source_to_real_private_s3(tmp_path):
    endpoint = os.environ["PLATFORM_TEST_DOCUMENTATION_S3"]
    bucket = "platform-docs-test-" + uuid4().hex
    credential = {
        "accessKeyId": "platform-docs-test",
        "secretAccessKey": "platform-docs-e2e-only",
    }
    credential_file = tmp_path / "s3.json"
    credential_file.write_text(json.dumps(credential))
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=credential["accessKeyId"],
        aws_secret_access_key=credential["secretAccessKey"],
        region_name="us-east-1",
        config=Config(signature_version="s3v4", proxies={}),
    )
    client.create_bucket(Bucket=bucket)
    app = create_app(delay=0)
    service = app.state.documentation
    source = service.list(Principal("user_admin", True))[0]
    files = {
        "docs/docs.yaml": b"docs:\n  start:\n    name: Start\n    path: start.md\n  next:\n    name: Next\n    path: api/next.md\n",
        "docs/start.md": b"# Real S3 documentation\n\n[Next](api/next.md)\n\n![Image](image.png)\n",
        "docs/api/next.md": b"# Next page\n\n!!! warning\n    A compiled callout\n",
        "docs/image.png": base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aJtQAAAAASUVORK5CYII="
        ),
    }
    commits = ["b" * 40]
    calls = []
    blobs = {str(i): content for i, content in enumerate(files.values())}

    def github(request):
        calls.append(request.url.path)
        if "/commits/main" in request.url.path:
            return httpx.Response(200, json={"sha": commits[0]})
        if "/git/trees/" in request.url.path:
            tree = [
                {
                    "path": path,
                    "type": "blob",
                    "mode": "100644",
                    "sha": str(i),
                    "size": len(content),
                }
                for i, (path, content) in enumerate(files.items())
            ]
            tree.append(
                {
                    "path": "outside/secret.md",
                    "type": "blob",
                    "mode": "100644",
                    "sha": "outside",
                    "size": 5,
                }
            )
            return httpx.Response(200, json={"tree": tree})
        if "/git/blobs/" in request.url.path:
            content = blobs[request.url.path.rsplit("/", 1)[1]]
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(content).decode(),
                },
            )
        return httpx.Response(200, json={"id": 1000001})

    settings = replace(
        app.state.config,
        documentation_s3_endpoint=endpoint,
        documentation_s3_bucket=bucket,
        documentation_s3_credentials_file=str(credential_file),
        documentation_s3_region="us-east-1",
        data_allowed_networks="127.0.0.0/8",
    )
    provider = DocumentationGitHub(settings, transport=httpx.MockTransport(github))
    provider._installation_token = lambda: "synthetic-github-app-token"
    service.provider = provider
    service.storage = DocumentationS3(settings)
    worker = app.state.mock_runtime.documentation_worker
    worker.provider = provider
    worker.storage = service.storage
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    public.update(kid="test", use="sig")
    service.oidc = GitHubActionsIdentity(
        settings.public_url, lambda: {"keys": [public]}
    )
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
        "sha": commits[0],
        "event_name": "push",
        "workflow_ref": source.repositoryName
        + "/.github/workflows/platform-docs.yml@refs/heads/main",
    }
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test"})
    try:
        with TestClient(app) as api:
            base = "/api/v1/documentation/sources/" + source.id
            response = api.post(
                base + "/ci-builds", headers={"Authorization": "Bearer " + token}
            )
            assert response.status_code == 202, response.text
            identity = response.json()["id"]
            status = api.get(
                base + "/ci-builds/" + identity,
                headers={"Authorization": "Bearer " + token},
            )
            assert status.json()["status"] == "published", status.text
            assert api.get(base + "/pages/start").status_code == 401
            login = api.post(
                "/api/v1/auth/login", json={"login": "admin", "password": PASSWORD}
            )
            api.headers["X-CSRF-Token"] = login.json()["session"]["csrfToken"]
            nav = api.get(base + "/navigation").json()
            assert nav["id"] == identity
            page = api.get(base + "/pages/start").json()
            assert (
                "Real S3 documentation" in page["html"] and "?page=next" in page["html"]
            )
            object_key = nav["objects"]["page-start"]
            assert (
                client.get_object(Bucket=bucket, Key=object_key)["Body"].read().decode()
                == page["html"]
            )
            with httpx.Client(trust_env=False) as anonymous:
                direct = anonymous.get(endpoint + "/" + bucket + "/" + object_key)
                assert direct.status_code == 403
            from html.parser import HTMLParser

            class Images(HTMLParser):
                src = None

                def handle_starttag(self, tag, attrs):
                    if tag == "img":
                        self.src = dict(attrs)["src"]

            parser = Images()
            parser.feed(page["html"])
            image = api.get(parser.src)
            assert (
                image.status_code == 200
                and image.headers["content-type"] == "image/png"
            )
            assert image.content == files["docs/image.png"]
            before = len(calls)
            api.post(base + "/builds")
            history = api.get(base + "/builds").json()
            assert history[0]["status"] == "unchanged"
            assert not any("/git/trees/" in p for p in calls[before:])
            api.cookies.clear()
            api.headers.pop("X-CSRF-Token")
            assert api.get(parser.src).status_code == 401
            api.post(
                "/api/v1/auth/login", json={"login": "viewer", "password": PASSWORD}
            )
            assert api.get(base + "/pages/start").status_code == 200
            assert all("outside" not in path for path in calls)
    finally:
        provider.close()
        result = client.list_objects_v2(Bucket=bucket)
        for item in result.get("Contents", []):
            client.delete_object(Bucket=bucket, Key=item["Key"])
        client.delete_bucket(Bucket=bucket)
        client.close()
