"""Atomic reconciliation, commit cache, durable leases and scope isolation."""

from concurrent.futures import ThreadPoolExecutor
import time

import pytest
from sqlalchemy import update
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.vps.tests.support import store
from platform_backend.modules.projects.models import Snapshot
from platform_backend.modules.projects.repository import (
    ProjectRepository,
    jobs,
    repositories,
)
from platform_backend.modules.projects.service import (
    ProjectService,
    ProjectSynchronizer,
)
from platform_backend.infrastructure.github import normalize_url

ADMIN = Principal("admin", True)


class Provider:
    def __init__(self):
        self.commit = "a" * 40
        self.files = {"api/service.yaml": b"service: {name: api, description: first}"}
        self.head_reads = self.reads = 0

    def head(self, repository):
        self.head_reads += 1
        return self.commit

    def snapshot(self, repository, commit, filenames):
        self.reads += 1
        assert filenames == {"service.yaml", "app.yaml"}
        return Snapshot(commit, self.files)


@pytest.fixture
def setup(store):
    repository = ProjectRepository(store.engine)
    service = ProjectService(repository, {"github": normalize_url})
    project = service.create_project(ADMIN, "Test")
    app = service.add_application(
        ADMIN,
        project.id,
        "Backend",
        "github",
        "https://github.com/example/test.git",
        None,
        ["prod", "test"],
    )
    provider = Provider()
    worker = ProjectSynchronizer(repository, {"github": provider})
    return repository, service, project, app, provider, worker


def test_cache_and_force_survive_worker_restart(setup):
    repository, service, project, app, provider, worker = setup
    assert worker.tick()
    assert provider.reads == 1
    service.synchronize(ADMIN, app.repositoryId)
    restarted = ProjectSynchronizer(repository, {"github": provider})
    assert restarted.tick()
    assert provider.reads == 1 and provider.head_reads == 2
    assert service.sync_jobs(ADMIN, app.repositoryId)[0].changed is False
    service.synchronize(ADMIN, app.repositoryId, force=True)
    restarted.tick()
    assert provider.reads == 2


def test_failed_yaml_keeps_last_success_and_retries_same_commit(setup):
    repository, service, project, app, provider, worker = setup
    worker.tick()
    before = service.services(ADMIN, app.id)
    provider.commit = "b" * 40
    provider.files["broken/service.yaml"] = b"service: [invalid"
    service.synchronize(ADMIN, app.repositoryId)
    worker.tick()
    repo = service.repository_detail(ADMIN, app.repositoryId)
    assert repo.lastCommit == "a" * 40 and repo.syncStatus == "failed"
    assert service.services(ADMIN, app.id) == before
    del provider.files["broken/service.yaml"]
    service.synchronize(ADMIN, app.repositoryId)
    worker.tick()
    assert service.repository_detail(ADMIN, app.repositoryId).lastCommit == "b" * 40


def test_manual_collision_is_atomic_and_missing_restores_same_id(setup):
    repository, service, project, app, provider, worker = setup
    worker.tick()
    original = service.services(ADMIN, app.id)[0]
    manual = service.create_service(ADMIN, app.id, {"key": "custom", "name": "Custom"})
    provider.commit = "b" * 40
    provider.files = {"custom/service.yaml": b"service: {name: custom}"}
    service.synchronize(ADMIN, app.repositoryId)
    worker.tick()
    assert service.repository_detail(ADMIN, app.repositoryId).syncStatus == "failed"
    assert service.service(ADMIN, original.id).discoveryStatus == "present"
    provider.files = {}
    service.synchronize(ADMIN, app.repositoryId)
    worker.tick()
    assert service.service(ADMIN, original.id).discoveryStatus == "missing"
    assert service.service(ADMIN, manual.id).discoveryStatus == "present"
    provider.commit = "c" * 40
    provider.files = {"moved/service.yaml": b"service: {name: api}"}
    service.synchronize(ADMIN, app.repositoryId)
    worker.tick()
    restored = service.service(ADMIN, original.id)
    assert (
        restored.manifestPath == "moved/service.yaml"
        and restored.discoveryStatus == "present"
    )


def test_expired_lease_cannot_overwrite_new_owner(setup, store):
    repository, service, project, app, provider, worker = setup
    first = repository.claim("one")
    assert repository.claim("two") is None
    with store.engine.begin() as connection:
        connection.execute(update(jobs).values(lease_until=time.time() - 1))
    assert not repository.finish(first, commit="bad", discovered=[])
    second = repository.claim("two")
    assert second["fence"] == first["fence"] + 1
    assert not repository.renew(first)
    assert repository.finish(second, commit="new", discovered=[])
    assert not repository.finish(first, commit="bad", discovered=[])


def test_ref_change_fences_running_result(setup):
    repository, service, project, app, provider, worker = setup
    claim = repository.claim("one")
    service.update_repository(ADMIN, app.repositoryId, 1, {"ref": "develop"})
    assert repository.finish(claim, commit="old", discovered=[])
    assert repository.one("jobs", claim["job"].id).status == "superseded"
    assert service.repository_detail(ADMIN, app.repositoryId).lastCommit is None
    assert (
        len(
            [
                job
                for job in service.sync_jobs(ADMIN, app.repositoryId)
                if job.status == "queued"
            ]
        )
        == 1
    )


def test_concurrent_enqueue_coalesces_and_claims_once(setup):
    repository, service, project, app, provider, worker = setup
    with ThreadPoolExecutor(max_workers=4) as pool:
        values = list(
            pool.map(lambda _: service.synchronize(ADMIN, app.repositoryId), range(8))
        )
    assert len({job.id for job in values}) == 1
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda n: repository.claim(str(n)), range(4)))
    assert sum(claim is not None for claim in claims) == 1


def test_polling_and_project_scope(setup, store):
    repository, service, project, app, provider, worker = setup
    worker.tick()
    viewer = Principal("viewer", False, (("project", project.id, ("project.read",)),))
    assert service.application(viewer, app.id).id == app.id
    with pytest.raises(DomainError, match="Permission denied"):
        service.synchronize(viewer, app.repositoryId)
    assert service.projects(Principal("other", False)) == []
    with store.engine.begin() as connection:
        connection.execute(update(repositories).values(next_sync_at=0))
    worker.tick()
    assert provider.reads == 1 and provider.head_reads == 2
