"""Repository-path isolation and configurable manifests through the GitHub HTTP adapter."""

import base64
from types import SimpleNamespace

import httpx
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.documentation import DocumentationGitHub
from platform_backend.modules.documentation.models import Source
from platform_backend.modules.documentation.rendering import DocumentationRenderer
from platform_backend.settings import Settings


@pytest.mark.parametrize("symlink", [False, True])
def test_nested_documentation_root_and_manifest(symlink):
    content = {
        "tree": {
            "tree": [
                {
                    "path": "backend/docs/structure.yml",
                    "sha": "manifest",
                    "type": "blob",
                    "mode": "100644",
                },
                {
                    "path": "backend/docs/api/base.md",
                    "sha": "page",
                    "type": "blob",
                    "mode": "120000" if symlink else "100644",
                },
                {
                    "path": "docs/secret.md",
                    "sha": "outside",
                    "type": "blob",
                    "mode": "100644",
                },
                {
                    "path": "backend/docs-other/secret.md",
                    "sha": "outside",
                    "type": "blob",
                    "mode": "100644",
                },
            ]
        },
        "manifest": b"docs: {api: {name: API, path: api/base.md}}",
        "page": b"# Nested documentation",
    }
    calls = []

    def respond(request):
        assert request.headers["authorization"] == "Bearer test-read-only-token"
        identity = request.url.path.rsplit("/", 1)[1]
        calls.append(identity)
        if "/git/trees/" in request.url.path:
            return httpx.Response(200, json=content["tree"])
        assert identity != "outside"
        return httpx.Response(
            200,
            json={
                "encoding": "base64",
                "content": base64.b64encode(content[identity]).decode(),
            },
        )

    settings = Settings(
        github_app_id="1",
        github_installation_id="1",
        github_private_key_file="/unused-for-mock",
    )
    provider = DocumentationGitHub(settings, transport=httpx.MockTransport(respond))
    provider._installation_token = lambda: "test-read-only-token"
    try:
        repository = SimpleNamespace(url="https://github.com/example/repo", ref="main")
        if symlink:
            with pytest.raises(DomainError):
                provider.directory(repository, "a" * 40, "backend/docs")
            assert calls == ["a" * 40]
        else:
            files = provider.directory(repository, "a" * 40, "backend/docs")
            assert set(files) == {"structure.yml", "api/base.md"}
            source = Source(
                id="docs_test",
                repositoryId="repo",
                projectId="project",
                applicationId="app",
                repositoryName="example/repo",
                githubRepositoryId="1",
                revision=1,
                path="backend/docs",
                manifest="structure.yml",
            )
            nav, objects, _ = DocumentationRenderer().compile(source, "build", files)
            assert (
                nav[0].path == "api/base.md"
                and b"Nested documentation" in objects["page-api"][0]
            )
            assert "outside" not in calls
    finally:
        provider.close()
