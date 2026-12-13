"""Catalog use cases and project-scoped authorization."""

import re

from platform_backend.common.errors import DomainError
from .models import Project, Application, Repository, Environment, Service, ServiceDetail
from .repository import identifier, now


def slugify(name):
    return (
        re.sub(r"[^\w-]+", "-", name.lower(), flags=re.UNICODE).strip("-")[:80]
        or "project"
    )


def check_revision(entity, revision):
    if entity.revision != revision:
        raise DomainError(
            "revision_mismatch", "Resource changed; reload before editing"
        )


class ProjectService:
    def __init__(self, repository, normalizers, interval=600):
        self.repository = repository
        self.normalizers = normalizers
        self.interval = interval

    def _project(self, records, principal, project_id, action="project.read"):
        principal.require(action, [project_id])
        return records.one("projects", project_id)

    def _application(self, records, principal, application_id, action="project.read"):
        application = records.one("applications", application_id)
        self._project(records, principal, application.projectId, action)
        return application

    def _repository(self, records, principal, repository_id, action="project.read"):
        application = next(
            iter(records.all("applications", repository_id=repository_id)), None
        )
        if application is None:
            raise DomainError("not_found", "Repository not found")
        self._project(records, principal, application.projectId, action)
        return records.one("repositories", repository_id)

    def projects(self, principal):
        return [
            item
            for item in self.repository.all("projects")
            if principal.allows("project.read", [item.id])
        ]

    def project(self, principal, ident):
        return self._project(self.repository, principal, ident)

    def create_project(self, principal, name, slug=None, description="", labels=None):
        principal.require("project.create")
        with self.repository.transaction() as records:
            timestamp = now()
            project = Project(
                id=identifier("prj"),
                name=name,
                slug=slug or slugify(name),
                description=description,
                labels=labels or {},
                createdAt=timestamp,
                updatedAt=timestamp,
                revision=1,
            )
            return records.save("projects", project, new=True, slug=project.slug)

    def update_project(self, principal, ident, revision, changes):
        with self.repository.transaction() as records:
            project = self._project(records, principal, ident, "project.update")
            check_revision(project, revision)
            project = Project.model_validate(
                {
                    **project.model_dump(),
                    **changes,
                    "revision": project.revision + 1,
                    "updatedAt": now(),
                }
            )
            return records.save("projects", project, slug=project.slug)

    def delete_project(self, principal, ident, revision):
        with self.repository.transaction() as records:
            project = self._project(records, principal, ident, "project.delete")
            check_revision(project, revision)
            if records.all("applications", project_id=ident):
                raise DomainError(
                    "conflict", "Remove applications before deleting the project"
                )
            records.remove("projects", ident)

    def applications(self, principal, project_id):
        self.project(principal, project_id)
        return self.repository.all("applications", project_id=project_id)

    def application(self, principal, ident):
        return self._application(self.repository, principal, ident)

    def add_application(
        self, principal, project_id, name, provider, url, ref, kinds, slug=None
    ):
        if provider not in self.normalizers:
            raise DomainError("invalid_input", "Unsupported repository provider")
        url = self.normalizers[provider](url)
        with self.repository.transaction() as records:
            self._project(records, principal, project_id, "project.update")
            for existing in records.all("applications", project_id=project_id):
                repo = records.one("repositories", existing.repositoryId)
                if repo.provider == provider and repo.url.casefold() == url.casefold():
                    raise DomainError(
                        "conflict", "Repository is already attached to this project"
                    )
            repository = Repository(
                id=identifier("repo"), provider=provider, url=url, ref=ref
            )
            records.save("repositories", repository, new=True, next_sync_at=0)
            timestamp = now()
            application = Application(
                id=identifier("app"),
                name=name,
                slug=slug or slugify(name),
                projectId=project_id,
                repositoryId=repository.id,
                createdAt=timestamp,
                updatedAt=timestamp,
                revision=1,
            )
            records.save(
                "applications",
                application,
                new=True,
                project_id=project_id,
                repository_id=repository.id,
                slug=application.slug,
            )
            self._set_environments(records, application.id, kinds)
            records.enqueue(repository.id, interval=self.interval)
            return application

    def _set_environments(self, records, application_id, kinds):
        if not kinds or len(set(kinds)) != len(kinds) or set(kinds) - {"prod", "test"}:
            raise DomainError(
                "invalid_input", "Choose prod and/or test without duplicates"
            )
        existing = {
            item.kind: item
            for item in records.all("environments", application_id=application_id)
        }
        for kind in kinds:
            if kind not in existing:
                timestamp = now()
                environment = Environment(
                    id=identifier("env"),
                    name="Production" if kind == "prod" else "Test",
                    applicationId=application_id,
                    kind=kind,
                    createdAt=timestamp,
                    updatedAt=timestamp,
                    revision=1,
                )
                records.save(
                    "environments",
                    environment,
                    new=True,
                    application_id=application_id,
                    kind=kind,
                )
        for kind, environment in existing.items():
            if kind not in kinds:
                records.remove("environments", environment.id)

    def update_application(
        self, principal, ident, revision, changes, environments=None
    ):
        with self.repository.transaction(check_delivery=environments is not None) as records:
            application = self._application(records, principal, ident, "project.update")
            check_revision(application, revision)
            if environments is not None:
                self._set_environments(records, ident, environments)
            application = Application.model_validate(
                {
                    **application.model_dump(),
                    **changes,
                    "revision": application.revision + 1,
                    "updatedAt": now(),
                }
            )
            return records.save("applications", application, slug=application.slug)

    def delete_application(self, principal, ident, revision):
        with self.repository.transaction(check_delivery=True) as records:
            application = self._application(records, principal, ident, "project.update")
            check_revision(application, revision)
            for kind, filters in (
                ("services", {"application_id": ident}),
                ("environments", {"application_id": ident}),
                ("jobs", {"repository_id": application.repositoryId}),
            ):
                for item in records.all(kind, **filters):
                    records.remove(kind, item.id)
            records.remove("applications", ident)
            records.remove("repositories", application.repositoryId)

    def repository_detail(self, principal, ident):
        return self._repository(self.repository, principal, ident)

    def repositories(self, principal, project_id):
        self.project(principal, project_id)
        return self.repository.repositories_for_project(project_id)

    def update_repository(self, principal, ident, revision, changes):
        with self.repository.transaction() as records:
            repository = self._repository(records, principal, ident, "project.update")
            check_revision(repository, revision)
            repository = Repository.model_validate(
                {**repository.model_dump(), **changes, "revision": revision + 1}
            )
            records.save("repositories", repository)
            records.enqueue(ident, force=True, interval=self.interval)
            return records.one("repositories", ident)

    def synchronize(self, principal, ident, force=False):
        with self.repository.transaction() as records:
            self._repository(records, principal, ident, "project.sync")
            return records.enqueue(ident, force=force, interval=self.interval)

    def sync_jobs(self, principal, ident):
        self.repository_detail(principal, ident)
        return sorted(
            self.repository.all("jobs", repository_id=ident),
            key=lambda x: x.requestedAt,
            reverse=True,
        )[:50]

    def sync_job(self, principal, ident):
        job = self.repository.one("jobs", ident)
        self.repository_detail(principal, job.repositoryId)
        return job

    def environments(self, principal, application_id):
        self.application(principal, application_id)
        return self.repository.all("environments", application_id=application_id)

    def environment(self, principal, ident):
        environment = self.repository.one("environments", ident)
        self.application(principal, environment.applicationId)
        return environment

    def services(self, principal, application_id):
        self.application(principal, application_id)
        return self.repository.all("services", application_id=application_id)

    def project_services(self, principal, project_id):
        return [
            service
            for app in self.applications(principal, project_id)
            for service in self.services(principal, app.id)
        ]

    def service(self, principal, ident):
        service = self.repository.one("services", ident)
        self.application(principal, service.applicationId)
        return service

    def service_detail(self, principal, ident):
        with self.repository.read_transaction() as records:
            service = records.one("services", ident)
            application = self._application(records, principal, service.applicationId)
            can_delete = service.source == "manifest" and service.discoveryStatus == "missing" and principal.allows(
                "project.update", [application.projectId]
            )
            if can_delete:
                try:
                    records.require_removable("services", ident)
                except DomainError as exc:
                    if exc.code != "conflict":
                        raise
                    can_delete = False
            return ServiceDetail(**service.model_dump(), canDelete=can_delete)

    def project_service(self, principal, project_id, ident):
        self.project(principal, project_id)
        service = self.service(principal, ident)
        if self.application(principal, service.applicationId).projectId != project_id:
            raise DomainError("not_found", "Service does not belong to this project")
        return service

    def create_service(self, principal, application_id, values):
        with self.repository.transaction() as records:
            self._application(records, principal, application_id, "project.update")
            timestamp = now()
            service = Service(
                id=identifier("svc"),
                applicationId=application_id,
                source="manual",
                createdAt=timestamp,
                updatedAt=timestamp,
                revision=1,
                **values,
            )
            return records.save(
                "services",
                service,
                new=True,
                application_id=application_id,
                key=service.key,
            )

    def change_service(self, principal, ident, revision, changes=None):
        with self.repository.transaction(check_delivery=changes is None) as records:
            service = records.one("services", ident)
            self._application(
                records, principal, service.applicationId, "project.update"
            )
            check_revision(service, revision)
            if service.source != "manual" and (changes is not None or service.discoveryStatus != "missing"):
                raise DomainError(
                    "conflict", "Manifest services must be changed in the repository"
                )
            if changes is None:
                records.remove("services", ident)
                return None
            service = Service.model_validate(
                {
                    **service.model_dump(),
                    **changes,
                    "revision": revision + 1,
                    "updatedAt": now(),
                }
            )
            return records.save("services", service, key=service.key)
