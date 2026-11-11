"""Catalog relationships and ownership checks, independent of HTTP and storage."""

from platform_backend.common.errors import ResourceNotFound

from .models import Application, Environment, Project, Repository, Service


def _index(items):
    result = {item.id: item for item in items}
    if len(result) != len(items):
        raise ValueError("Duplicate entity id")
    return result


class ProjectCatalog:
    def __init__(
        self,
        projects: list[Project],
        applications: list[Application],
        environments: list[Environment],
        services: list[Service],
        repositories: list[Repository],
    ):
        self.projects = _index(projects)
        self.applications = _index(applications)
        self.environments = _index(environments)
        self.services = _index(services)
        self.repositories = _index(repositories)
        self._validate_relationships()

    def _validate_relationships(self):
        repository_ids = set()
        for application in self.applications.values():
            if application.projectId not in self.projects:
                raise ValueError("Application references an unknown project")
            if application.repositoryId not in self.repositories:
                raise ValueError("Application references an unknown repository")
            if application.repositoryId in repository_ids:
                raise ValueError("A repository can belong to only one application")
            repository_ids.add(application.repositoryId)
        if repository_ids != self.repositories.keys():
            raise ValueError("Each repository must belong to an application")

        for items, field in (
            (self.environments.values(), "kind"),
            (self.services.values(), "key"),
        ):
            seen = set()
            for item in items:
                if item.applicationId not in self.applications:
                    raise ValueError("Unknown application")
                key = (item.applicationId, getattr(item, field))
                if key in seen:
                    raise ValueError(f"Duplicate {field} within application")
                seen.add(key)

    def project(self, project_id: str) -> Project:
        if project_id not in self.projects:
            raise ResourceNotFound(project_id)
        return self.projects[project_id]

    def application(self, application_id: str) -> Application:
        if application_id not in self.applications:
            raise ResourceNotFound(application_id)
        return self.applications[application_id]

    def project_applications(self, project_id: str) -> list[Application]:
        self.project(project_id)
        return [
            item for item in self.applications.values() if item.projectId == project_id
        ]

    def project_repositories(self, project_id: str) -> list[Repository]:
        return [
            self.repositories[item.repositoryId]
            for item in self.project_applications(project_id)
        ]

    def project_services(self, project_id: str) -> list[Service]:
        application_ids = {item.id for item in self.project_applications(project_id)}
        return [
            item
            for item in self.services.values()
            if item.applicationId in application_ids
        ]

    def project_service(self, project_id: str, service_id: str) -> Service:
        for item in self.project_services(project_id):
            if item.id == service_id:
                return item
        raise ResourceNotFound(service_id)

    def application_services(self, application_id: str) -> list[Service]:
        self.application(application_id)
        return [
            item
            for item in self.services.values()
            if item.applicationId == application_id
        ]

    def application_environments(self, application_id: str) -> list[Environment]:
        self.application(application_id)
        return [
            item
            for item in self.environments.values()
            if item.applicationId == application_id
        ]

    def environment_services(self, environment_id: str) -> list[Service]:
        if environment_id not in self.environments:
            raise ResourceNotFound(environment_id)
        return self.application_services(
            self.environments[environment_id].applicationId
        )


from .management import ProjectService as ProjectService  # public module entry point
from .synchronization import ProjectSynchronizer as ProjectSynchronizer
