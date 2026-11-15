"""Live catalog permissions, shared resources and durable queue behavior."""

from concurrent.futures import ThreadPoolExecutor
import time
import pytest
from sqlalchemy import select, update
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.projects.service import ProjectService
from platform_backend.infrastructure.github import normalize_url
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.data.models import Scope
from platform_backend.modules.data.repository import DataRepository, jobs
from platform_backend.modules.data.service import DataService, AccessWorker
from platform_backend.common.errors import DomainError

ADMIN = Principal("admin", True)


@pytest.fixture
def setup(store):
    projects = ProjectService(
        ProjectRepository(store.engine), {"github": normalize_url}
    )
    a = projects.create_project(ADMIN, "A")
    b = projects.create_project(ADMIN, "B")
    app = projects.add_application(
        ADMIN,
        a.id,
        "API",
        "github",
        "https://github.com/example/api",
        None,
        ["prod", "test"],
    )
    envs = projects.environments(ADMIN, app.id)
    service = DataService(
        DataRepository(store.engine), store.encrypt, store.decrypt, lambda *args: None
    )
    cluster = service.create_cluster(
        ADMIN,
        dict(
            name="PG",
            kind="postgresql",
            engine="postgresql",
            management="external",
            bindings=[Scope(projectId=a.id), Scope(projectId=b.id)],
        ),
    )
    read = service.create_connection(
        ADMIN,
        dict(
            clusterId=cluster.id,
            name="Read",
            purpose="browsing-read",
            host="127.0.0.1",
            port=5432,
            database="demo",
            credentialRef="sec_read",
            tlsMode="disable",
        ),
    )
    write = service.create_connection(
        ADMIN,
        dict(
            clusterId=cluster.id,
            name="Write",
            purpose="browsing-write",
            host="127.0.0.1",
            port=5432,
            database="demo",
            credentialRef="sec_write",
            tlsMode="disable",
        ),
    )
    resource = service.create_resource(
        ADMIN,
        cluster.id,
        dict(
            kind="postgresql-database",
            name="demo",
            readConnectionId=read.id,
            writeConnectionId=write.id,
            bindings=[
                Scope(projectId=a.id, applicationId=app.id, environmentId=envs[0].id)
            ],
        ),
    )
    return service, cluster, resource, a, b, read, write, store


def reader(project):
    return Principal(
        "reader",
        False,
        (
            (
                "project",
                project.id,
                (
                    "data.cluster.read",
                    "data.resource.read",
                    "data.content.read",
                    "data.sql.read",
                ),
            ),
        ),
    )


def query(sql="SELECT 1", write=False):
    return {"sql": sql, "write": write, "params": [], "limit": 200, "timeoutMs": 30000}


def test_shared_cluster_is_not_shared_database_access(setup):
    service, cluster, resource, a, b, *_ = setup
    assert len(service.get(reader(b), "clusters", cluster.id).bindings) == 1
    assert service.listing(reader(b), "resources") == []
    with pytest.raises(DomainError):
        service.get(reader(b), "resources", resource.id)
    with pytest.raises(DomainError):
        service.listing(reader(a), "connections")
    with pytest.raises(DomainError):
        service.submit(
            reader(a), resource.id, "query", query("DELETE FROM items", True), "write"
        )


def test_platform_state_protection_applies_to_new_and_queued_reads(setup):
    service, _, resource, *_ = setup
    guest = Principal("guest", False, (("platform", None, (
        "data.resource.read", "data.content.read", "data.sql.read", "data.resource.manage",
    )),))
    queued = service.submit(guest, resource.id, "query", query(), "before-protection")
    with pytest.raises(DomainError, match="administrator"):
        service.update(guest, "resources", resource.id, 1, {"platformInternal": True})
    service.update(ADMIN, "resources", resource.id, 1, {"platformInternal": True})
    assert service.get(guest, "resources", resource.id).allowedActions == [
        "data.resource.read", "data.resource.manage",
    ]
    with pytest.raises(DomainError, match="restricted"):
        service.submit(guest, resource.id, "query", query(), "protected")
    with pytest.raises(DomainError, match="restricted"):
        service.job(guest, queued.id)
    assert service.submit(ADMIN, resource.id, "query", query(), "allowed").status == "queued"


def test_binding_revision_and_cross_project_validation(setup):
    service, cluster, resource, a, b, *_ = setup
    with pytest.raises(DomainError, match="another project"):
        scope = resource.bindings[0].model_copy(update={"projectId": b.id})
        service.update(ADMIN, "resources", resource.id, 1, {"bindings": [scope]})
    updated = service.update(
        ADMIN, "resources", resource.id, 1, {"bindings": [Scope(projectId=b.id)]}
    )
    assert updated.revision == 2
    assert len(service.listing(reader(b), "resources")) == 1
    with pytest.raises(DomainError, match="reload"):
        service.update(ADMIN, "resources", resource.id, 1, {"bindings": []})


def test_idempotency_encryption_and_single_claim(setup):
    service, _, resource, a, _, _, _, store = setup
    payload = query("SELECT 'private-value'")
    job = service.submit(reader(a), resource.id, "query", payload, "unique")
    assert (
        service.submit(reader(a), resource.id, "query", payload, "unique").id == job.id
    )
    with pytest.raises(DomainError, match="Idempotency"):
        service.submit(reader(a), resource.id, "query", query("SELECT 2"), "unique")
    with store.engine.connect() as connection:
        raw = connection.execute(select(jobs)).mappings().one()
        assert "private-value" not in str(raw)
    with ThreadPoolExecutor(max_workers=3) as pool:
        claims = list(pool.map(service.repository.claim, ["one", "two", "three"]))
    assert sum(c is not None for c in claims) == 1


def test_worker_publishes_encrypted_result_and_rechecks_owner(setup):
    service, _, resource, a, _, _, _, store = setup
    actor = reader(a)
    job = service.submit(actor, resource.id, "query", query(), "read")

    class Browser:
        def execute(self, *args):
            return {"rows": [["secret-result"]], "columns": ["value"]}

    worker = AccessWorker(
        service, lambda id: actor, lambda id: "credentials", Browser()
    )
    assert worker.tick()
    assert service.job(actor, job.id).status == "succeeded"
    assert service.job(actor, job.id, result=True)["rows"] == [["secret-result"]]
    with store.engine.connect() as connection:
        assert "secret-result" not in str(
            connection.execute(select(jobs)).mappings().all()
        )
    outsider = Principal("other", True)
    assert service.job(outsider, job.id).id == job.id
    with pytest.raises(DomainError):
        service.job(Principal("other", False, actor.grants), job.id)


def test_revocation_and_stale_write_are_not_executed(setup):
    service, _, resource, a, *_ = setup
    actor = reader(a)
    job = service.submit(actor, resource.id, "query", query(), "revoked")

    class Browser:
        def execute(self, *args):
            pytest.fail("Revoked user reached database")

    worker = AccessWorker(
        service, lambda id: Principal(id, False), lambda id: "credentials", Browser()
    )
    worker.tick()
    assert service.job(ADMIN, job.id).status == "failed"
    write = service.submit(
        ADMIN, resource.id, "query", query("DELETE FROM items", True), "write"
    )
    claim = service.repository.claim("old")
    with service.repository.engine.begin() as connection:
        connection.execute(
            update(jobs).where(jobs.c.id == write.id).values(lease=time.time() - 1)
        )
    assert service.repository.claim("replacement") is None
    assert service.job(ADMIN, write.id).status == "outcome-unknown"
    assert service.repository.finish(claim, "succeeded") is False


def test_cancel_and_expiration(setup):
    service, _, resource, a, *_ = setup
    job = service.submit(reader(a), resource.id, "query", query(), "cancel")
    assert service.cancel(reader(a), job.id).status == "cancelled"
    assert service.repository.claim("worker") is None
    job = service.submit(ADMIN, resource.id, "query", query(), "expire")
    claim = service.repository.claim("worker")
    service.repository.finish(
        claim, "succeeded", result=service.encrypt({"jobId": job.id, "rows": [[1]]})
    )
    with service.repository.engine.begin() as connection:
        connection.execute(
            update(jobs).where(jobs.c.id == job.id).values(expires=time.time() - 1)
        )
    service.repository.cleanup()
    assert not service.job(ADMIN, job.id).resultAvailable
    with pytest.raises(DomainError):
        service.job(ADMIN, job.id, result=True)


def test_wrong_connection_and_archive_dependencies(setup):
    service, cluster, resource, a, b, read, write, _ = setup
    with pytest.raises(DomainError, match="purpose"):
        service.update(
            ADMIN, "resources", resource.id, 1, {"writeConnectionId": read.id}
        )
    with pytest.raises(DomainError, match="dependent"):
        service.archive(ADMIN, "clusters", cluster.id, 1)
    service.archive(ADMIN, "resources", resource.id, 1)
    service.archive(ADMIN, "clusters", cluster.id, 1)
    assert service.get(ADMIN, "clusters", cluster.id).phase == "archived"


def test_archive_clears_scope_and_write_concurrency_is_bounded(setup):
    service, cluster, resource, a, b, read, write, store = setup
    first = service.submit(
        ADMIN,
        resource.id,
        "query",
        query("UPDATE items SET name='a'", True),
        "first-write",
    )
    second = service.submit(
        ADMIN,
        resource.id,
        "query",
        query("UPDATE items SET name='b'", True),
        "second-write",
    )
    claim = service.repository.claim("one")
    assert claim["id"] == first.id
    assert service.repository.claim("two") is None
    service.repository.finish(
        claim, "succeeded", result=service.encrypt({"jobId": first.id})
    )
    assert service.repository.claim("two")["id"] == second.id
    service.archive(ADMIN, "resources", resource.id, 1)
    assert service.get(ADMIN, "resources", resource.id).bindings == []
