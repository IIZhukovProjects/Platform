import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.github_oidc import ISSUER, GitHubActionsIdentity
from platform_backend.modules.documentation.models import SourceInput
from platform_backend.modules.documentation.rendering import DocumentationRenderer
from platform_backend.modules.documentation.repository import builds
from platform_backend.modules.identity.permissions import Principal
from sqlalchemy import update

from mock.app import create_app
from mock.runtime import PASSWORD


@pytest.fixture
def context():
    app = create_app(delay=0)
    runtime = app.state.mock_runtime
    service = app.state.documentation
    source = service.list(Principal("user_admin", True))[0]
    yield app, runtime, service, source
    runtime.close()


def test_rich_markdown_safe_links_and_private_assets(context):
    _, _, _service, source = context
    files = {
        "docs.yaml": b"docs:\n  api:\n    name: API\n    path: api/base.md\n  home:\n    name: Home\n    path: index.md\n",
        "api/base.md": b'# Hello\n\n[Home](../index.md#top)\n\n![Diagram](../img.png)\n\n<script>alert(1)</script><iframe src="https://evil.test"></iframe><a href="javascript:alert(1)" onclick="alert(2)">bad</a>\n\n!!! note "Note"\n    Safe custom block\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n- [x] Done\n\n```python\nprint("hi")\n```\n\n~~removed~~\n',
        "index.md": b"# Home",
        "img.png": b"\x89PNG\r\n\x1a\nimage",
    }
    nav, objects, digest = DocumentationRenderer().compile(source, "build1", files)
    html = objects["page-api"][0].decode()
    assert (
        "<script" not in html
        and "<iframe" not in html
        and "onclick" not in html
        and "javascript:" not in html
    )
    assert "/documentation/" + source.id + "?page=home#top" in html
    assert "/builds/build1/assets/" in html
    assert (
        "<table>" in html
        and "admonition note" in html
        and "highlight" in html
        and "<del>" in html
    )
    assert 'type="checkbox"' in html and "disabled" in html
    assert nav[0].path == "api/base.md" and len(digest) == 64
    files["api/base.md"] += (
        b"\n[no](../../escape.md) ![remote](https://evil.test/x.png)"
    )
    html = (
        DocumentationRenderer()
        .compile(source, "build2", files)[1]["page-api"][0]
        .decode()
    )
    assert 'href="../../' not in html and 'src="https://evil' not in html


@pytest.mark.parametrize(
    "manifest",
    [
        "docs: {a: {name: A, path: ../outside.md}}",
        "docs: {a: {name: A, path: missing.md}}",
        "docs: {a: {name: A, path: a.md}, b: {name: B, path: a.md}}",
        "docs: {a: {name: A, path: a.md, arbitrary: x}}",
        "docs: {a: {name: A}}",
        "docs: {}",
        "docs: &loop {a: *loop}",
        "docs: !!python/object/apply:os.system [echo hello]",
        "docs: {a: {name: A, path: a.md}, a: {name: B, path: a.md}}",
    ],
)
def test_reject_invalid_manifest(context, manifest):
    source = context[-1]
    with pytest.raises(DomainError):
        DocumentationRenderer().compile(
            source, "b", {"docs.yaml": manifest.encode(), "a.md": b"# A"}
        )


@pytest.mark.parametrize(
    "path", ["/docs", "../docs", "docs/../../x", "docs//x", "docs\\x", "docs%2fx"]
)
def test_source_path_validation(path):
    with pytest.raises(ValueError):
        SourceInput(repositoryId="repo", path=path)


def test_cache_publication_atomicity_and_content_hash(context):
    _, runtime, service, source = context
    actor = Principal("user_admin", True)
    provider = service.provider
    original = provider.directory
    calls = []

    def directory(*a):
        calls.append(1)
        return original(*a)

    provider.directory = directory
    service.request_build(actor, source.id)
    runtime.documentation_worker.tick()
    assert service.history(actor, source.id)[0].status == "unchanged" and not calls
    provider.head = lambda repo: "e" * 40
    service.request_build(actor, source.id)
    runtime.documentation_worker.tick()
    assert (
        service.history(actor, source.id)[0].status == "unchanged" and len(calls) == 1
    )
    service.request_build(actor, source.id)
    runtime.documentation_worker.tick()
    assert len(calls) == 1  # same new commit is cached even when docs did not change
    provider.head = lambda repo: "f" * 40

    def changed(*a):
        values = original(*a)
        values["index.md"] += b"\nA changed page"
        return values

    provider.directory = changed
    old = service.repository.source(source.id).latestBuildId
    storage_put = service.storage.put
    service.storage.put = lambda *a: (_ for _ in ()).throw(
        OSError("secret backend URL")
    )
    service.request_build(actor, source.id)
    runtime.documentation_worker.tick()
    failed = service.history(actor, source.id)[0]
    assert failed.status == "failed" and "secret" not in failed.error
    assert service.repository.source(source.id).latestBuildId == old
    assert "html" in service.page(actor, source.id, "overview")
    service.storage.put = storage_put
    service.request_build(actor, source.id)
    runtime.documentation_worker.tick()
    latest = service.repository.source(source.id).latestBuildId
    assert (
        latest != old
        and "A changed page" in service.page(actor, source.id, "overview")["html"]
    )
    assert (
        "A changed page" not in service.page(actor, source.id, "overview", old)["html"]
    )


def test_lease_fencing_and_config_supersession(context):
    _, _, service, source = context
    actor = Principal("user_admin", True)
    build = service.request_build(actor, source.id)
    first, fence1 = service.repository.claim("worker1")
    with service.repository.engine.begin() as c:
        c.execute(
            update(builds).where(builds.c.id == build.id).values(lease=time.time() - 1)
        )
    second, fence2 = service.repository.claim("worker2")
    assert fence2 > fence1
    assert not service.repository.finish(
        first.model_copy(update={"status": "published"}), "worker1", fence1
    )
    service.configure(
        actor,
        SourceInput(repositoryId=source.repositoryId, path="new/docs"),
        source.id,
        source.revision,
    )
    assert service.repository.finish(
        second.model_copy(update={"status": "published"}), "worker2", fence2
    )
    assert service.repository.build(build.id).status == "superseded"
    assert service.repository.source(source.id).latestBuildId == source.latestBuildId


def test_project_permissions_and_http_contract(context):
    app, _, service, source = context
    actor = Principal(
        "reader", False, (("project", "lectify", ("documentation.read",)),)
    )
    other = Principal(
        "other",
        False,
        (("project", "another", ("documentation.read", "documentation.manage")),),
    )
    assert len(service.list(actor)) == 1 and not service.list(other)
    assert service.page(actor, source.id, "overview")["html"]
    for principal in (actor, other):
        with pytest.raises(DomainError):
            service.request_build(principal, source.id)
    with pytest.raises(DomainError):
        service.page(other, source.id, "overview")
    with TestClient(app) as api:
        base = "/api/v1/documentation/sources/" + source.id
        assert api.get(base + "/pages/overview").status_code == 401
        result = api.post(
            "/api/v1/auth/login", json={"login": "admin", "password": PASSWORD}
        )
        api.headers["X-CSRF-Token"] = result.json()["session"]["csrfToken"]
        assert api.get(base + "/navigation").status_code == 200
        response = api.get(base + "/pages/overview")
        assert (
            response.status_code == 200
            and response.headers["cache-control"] == "no-store"
        )
        workflow = api.get(base + "/workflow").json()["content"]
        assert (
            'paths: ["docs/**"' in workflow
            and "id-token: write" in workflow
            and "get_token" in workflow
        )
        assert (
            api.post(base + "/ci-builds").status_code == 401
        )  # cookie cannot impersonate CI
        assert (
            api.put(
                base,
                json={"revision": 999, "source": {"repositoryId": source.repositoryId}},
            ).status_code
            == 412
        )
        assert api.post(base + "/builds").status_code == 202
        assert api.get(base + "/builds").json()[0]["status"] == "unchanged"
        assert api.request("DELETE", base, json={"revision": 1}).status_code == 204
        assert api.get(base).status_code == 404


def signer(source, audience):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    public.update(kid="key1", use="sig")
    verifier = GitHubActionsIdentity(
        audience.removesuffix("/api/v1/documentation"), lambda: {"keys": [public]}
    )
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": audience,
        "sub": "repo:" + source.repositoryName + ":ref:refs/heads/main",
        "iat": now,
        "nbf": now,
        "exp": now + 300,
        "repository": source.repositoryName,
        "repository_id": source.githubRepositoryId,
        "ref": "refs/heads/main",
        "sha": "d" * 40,
        "event_name": "push",
        "workflow_ref": source.repositoryName
        + "/.github/workflows/platform-docs.yml@refs/heads/main",
    }
    return key, verifier, claims


def test_github_oidc_and_ci_build_roundtrip(context):
    app, _, service, source = context
    key, verifier, claims = signer(source, "http://localhost:8080/api/v1/documentation")
    service.oidc = verifier
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "key1"})
    with TestClient(app) as api:
        headers = {"Authorization": "Bearer " + token}
        base = "/api/v1/documentation/sources/" + source.id + "/ci-builds"
        response = api.post(base, headers=headers)
        assert response.status_code == 202, response.text
        identity = response.json()["id"]
        status = api.get(base + "/" + identity, headers=headers)
        assert status.status_code == 200 and status.json()["status"] == "unchanged"
        events = app.state.network_access.repository.events(
            user_id="github-actions:" + source.githubRepositoryId
        )
        assert any(
            e["route"].endswith("/ci-builds")
            and e["method"] == "POST"
            and e["status"] == 202
            for e in events
        )
        assert (
            api.get(
                "/api/v1/documentation/sources/" + source.id + "/navigation",
                headers=headers,
            ).status_code
            == 401
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "wrong"},
        {"sub": "repo:attacker/other:ref:refs/heads/main"},
        {"repository": "attacker/repo"},
        {"repository_id": "999"},
        {"ref": "refs/pull/1/merge"},
        {"event_name": "pull_request"},
        {"workflow_ref": "example/lectify/.github/workflows/other.yml@refs/heads/main"},
        {"exp": 1},
        {"sha": "invalid"},
        {"iat": 1},
    ],
)
def test_oidc_rejects_wrong_identity(context, overrides):
    source = context[-1]
    key, verifier, claims = signer(source, "http://localhost:8080/api/v1/documentation")
    claims.update(overrides)
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "key1"})
    with pytest.raises(DomainError):
        verifier.verify("Bearer " + token, source)


def test_old_push_cannot_overwrite_main(context):
    _, runtime, service, source = context
    old = service.repository.enqueue(
        source.id, "github-actions:" + source.githubRepositoryId, "a" * 40
    )
    runtime.documentation_worker.tick()
    assert service.repository.build(old.id).status == "superseded"
    assert service.repository.source(source.id).latestBuildId == source.latestBuildId


def test_wrong_push_does_not_replace_newer_queued_build(context):
    _, _, service, source = context
    queued = service.repository.enqueue(
        source.id, "github-actions:" + source.githubRepositoryId, "d" * 40
    )
    with pytest.raises(DomainError):
        service.request_ci_build(
            source.id, {"repository_id": source.githubRepositoryId, "sha": "a" * 40}
        )
    assert service.repository.source(source.id).requestedBuildId == queued.id


def test_render_strips_platform_classes_and_rejects_disguised_svg(context):
    source = context[-1]
    renderer = DocumentationRenderer()
    files = {
        "docs.yaml": b"docs: {a: {name: A, path: a.md}}",
        "a.md": b'<div class="sidebar auth-page modal">Phishing UI</div><input type="password">',
    }
    html = renderer.compile(source, "b", files)[1]["page-a"][0].decode()
    assert (
        "sidebar" not in html
        and "auth-page" not in html
        and 'type="password"' not in html
    )
    files["image.png"] = b'<svg onload="alert(1)"></svg>'
    with pytest.raises(DomainError):
        renderer.compile(source, "b", files)
