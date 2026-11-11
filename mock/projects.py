"""Synthetic repository snapshots; uses the real scanner, queue and catalog services."""

from platform_backend.modules.projects.models import Project, Service, Snapshot
from platform_backend.modules.projects.repository import ProjectRepository, now
from platform_backend.modules.projects.service import (
    ProjectService,
    ProjectSynchronizer,
)
from platform_backend.modules.identity.service import Principal
from platform_backend.infrastructure.github import normalize_url


class SimulatedRepository:
    def __init__(self):
        self.commit = "a" * 40
        self.files = {
            "services/api/service.yaml": b"service:\n  name: api\n  description: HTTP API\n",
            "services/worker/service.yaml": b"service:\n  name: worker\n  description: Background worker\n",
        }
        self.snapshots = {}
        self.head_reads = 0
        self.snapshot_reads = 0

    def head(self, repository):
        self.head_reads += 1
        snapshot = self.snapshots.get((repository.url, repository.ref))
        return snapshot.commit if snapshot else self.commit

    def snapshot(self, repository, commit, filenames):
        self.snapshot_reads += 1
        snapshot = self.snapshots.get((repository.url, repository.ref))
        return Snapshot(commit=commit, files=dict(snapshot.files if snapshot else self.files))


def install(runtime):
    repository = ProjectRepository(runtime.store.engine)
    service = ProjectService(repository, {"github": normalize_url})
    admin = Principal("mock", True)
    with repository.transaction() as records:
        timestamp = now()
        project = Project(
            id="lectify",
            name="Lectify",
            slug="lectify",
            createdAt=timestamp,
            updatedAt=timestamp,
            revision=1,
        )
        records.save("projects", project, new=True, slug=project.slug)
    application = service.add_application(
        admin,
        "lectify",
        "Lectify",
        "github",
        "https://github.com/example/lectify",
        None,
        ["prod", "test"],
    )
    runtime.project_provider = SimulatedRepository()
    runtime.project_worker = ProjectSynchronizer(
        repository, {"github": runtime.project_provider}
    )
    runtime.project_worker.tick()
    service.create_service(
        admin, application.id, {"key": "manual", "name": "Manual service"}
    )

    # Multiple repositories in one project, a prod-only app, and an error state.
    frontend_url = "https://github.com/example/lectify-web"
    runtime.project_provider.snapshots[(frontend_url, None)] = Snapshot(
        commit="b" * 40,
        files={"service.yaml": b"service: {name: web, description: Frontend SPA}"},
    )
    service.add_application(admin, "lectify", "Frontend", "github", frontend_url, None, ["prod"])
    runtime.project_worker.tick()
    broken_url = "https://github.com/example/broken-manifests"
    runtime.project_provider.snapshots[(broken_url, None)] = Snapshot(
        commit="c" * 40, files={"service.yaml": b"service: [broken"},
    )
    runtime.project_provider.snapshots[(broken_url, "fixed")] = Snapshot(
        commit="d" * 40, files={"service.yaml": b"service: {name: repaired}"},
    )
    service.add_application(admin, "lectify", "Broken manifests", "github", broken_url, None, ["test"])
    runtime.project_worker.tick()
    with repository.transaction() as records:
        timestamp = now()
        empty = Project(id="prj_empty", name="Empty project", slug="empty-project",
            description="Project without repositories", createdAt=timestamp, updatedAt=timestamp, revision=1)
        records.save("projects", empty, new=True, slug=empty.slug)
        missing = Service(id="svc_mock_missing", name="Legacy service", key="legacy",
            applicationId=application.id, source="manifest", discoveryStatus="missing",
            sourcePath="services/legacy", manifestPath="services/legacy/service.yaml",
            createdAt=timestamp, updatedAt=timestamp, revision=1)
        records.save("services", missing, new=True, application_id=application.id, key=missing.key)
