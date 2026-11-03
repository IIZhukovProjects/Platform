"""Resource traversal and ownership checks, independent of HTTP and fixtures."""
from platform_backend.common.errors import ResourceNotFound
from .models import Project, Application, Environment, Service


class ProjectCatalog:
    def __init__(self, projects: list[Project], applications: list[Application],
                 environments: list[Environment], services: list[Service]):
        self.projects = {item.id: item for item in projects}
        self.applications = {item.id: item for item in applications}
        self.environments = {item.id: item for item in environments}
        self.services = {item.id: item for item in services}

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
        return [item for item in self.applications.values() if item.projectId == project_id]

    def project_services(self, project_id: str) -> list[Service]:
        application_ids = {item.id for item in self.project_applications(project_id)}
        return [item for item in self.services.values() if item.applicationId in application_ids]

    def project_service(self, project_id: str, service_id: str) -> Service:
        for item in self.project_services(project_id):
            if item.id == service_id:
                return item
        raise ResourceNotFound(service_id)

    def application_services(self, application_id: str) -> list[Service]:
        self.application(application_id)
        return [item for item in self.services.values() if item.applicationId == application_id]

    def application_environments(self, application_id: str) -> list[Environment]:
        self.application(application_id)
        return [item for item in self.environments.values() if item.applicationId == application_id]
