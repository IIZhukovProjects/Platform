"""Project catalog HTTP mapping. All ownership checks live in module services."""

from typing import Annotated
from fastapi import APIRouter, Header, Request, Response, HTTPException
from platform_backend.modules.projects.models import (
    Project,
    Application,
    Repository,
    Environment,
    Service,
    ServiceDetail,
    SyncJob,
)
from .requests import (
    CreateProject,
    UpdateProject,
    CreateApplication,
    UpdateApplication,
    UpdateRepository,
    CreateService,
    UpdateService,
    SyncInput,
)


def revision(if_match: Annotated[str, Header(alias="If-Match")]):
    try:
        value = int(if_match.strip('"'))
        if value < 1:
            raise ValueError()
        return value
    except ValueError:
        raise HTTPException(422, "If-Match must contain a positive resource revision")


from fastapi import Depends

Revision = Annotated[int, Depends(revision)]


def create_router(service):
    router = APIRouter(prefix="/api/v1", tags=["projects"])

    @router.get("/projects", response_model=list[Project])
    def projects(request: Request):
        return service.projects(request.state.principal)

    @router.post("/projects", response_model=Project, status_code=201)
    def create_project(body: CreateProject, request: Request):
        return service.create_project(request.state.principal, **body.model_dump())

    @router.get("/projects/{id}", response_model=Project)
    def project(id: str, request: Request):
        return service.project(request.state.principal, id)

    @router.patch("/projects/{id}", response_model=Project)
    def update_project(
        id: str, body: UpdateProject, request: Request, revision: Revision
    ):
        return service.update_project(
            request.state.principal, id, revision, body.model_dump(exclude_none=True)
        )

    @router.delete("/projects/{id}", status_code=204)
    def delete_project(id: str, request: Request, revision: Revision):
        service.delete_project(request.state.principal, id, revision)
        return Response(status_code=204)

    @router.get("/projects/{id}/applications", response_model=list[Application])
    def applications(id: str, request: Request):
        return service.applications(request.state.principal, id)

    @router.post(
        "/projects/{id}/applications", response_model=Application, status_code=201
    )
    def create_application(id: str, body: CreateApplication, request: Request):
        repo = body.repository
        return service.add_application(
            request.state.principal,
            id,
            body.name,
            repo.provider,
            repo.url,
            repo.ref,
            body.environments,
            body.slug,
        )

    @router.get("/projects/{id}/repositories", response_model=list[Repository])
    def repositories(id: str, request: Request):
        return service.repositories(request.state.principal, id)

    @router.get("/projects/{id}/services", response_model=list[Service])
    def project_services(id: str, request: Request):
        return service.project_services(request.state.principal, id)

    @router.get("/projects/{id}/services/{service_id}", response_model=Service)
    def project_service(id: str, service_id: str, request: Request):
        return service.project_service(request.state.principal, id, service_id)

    @router.get("/applications/{id}", response_model=Application)
    def application(id: str, request: Request):
        return service.application(request.state.principal, id)

    @router.patch("/applications/{id}", response_model=Application)
    def update_application(
        id: str, body: UpdateApplication, request: Request, revision: Revision
    ):
        values = body.model_dump(exclude_none=True)
        kinds = values.pop("environments", None)
        return service.update_application(
            request.state.principal, id, revision, values, kinds
        )

    @router.delete("/applications/{id}", status_code=204)
    def delete_application(id: str, request: Request, revision: Revision):
        service.delete_application(request.state.principal, id, revision)
        return Response(status_code=204)

    @router.get("/applications/{id}/environments", response_model=list[Environment])
    def environments(id: str, request: Request):
        return service.environments(request.state.principal, id)

    @router.get("/environments/{id}", response_model=Environment)
    def environment(id: str, request: Request):
        return service.environment(request.state.principal, id)

    @router.get("/environments/{id}/services", response_model=list[Service])
    def environment_services(id: str, request: Request):
        env = service.environment(request.state.principal, id)
        return service.services(request.state.principal, env.applicationId)

    @router.get("/applications/{id}/services", response_model=list[Service])
    def services(id: str, request: Request):
        return service.services(request.state.principal, id)

    @router.post("/applications/{id}/services", response_model=Service, status_code=201)
    def create_service(id: str, body: CreateService, request: Request):
        return service.create_service(request.state.principal, id, body.model_dump())

    @router.get("/services/{id}", response_model=ServiceDetail)
    def service_detail(id: str, request: Request):
        return service.service_detail(request.state.principal, id)

    @router.patch("/services/{id}", response_model=Service)
    def update_service(
        id: str, body: UpdateService, request: Request, revision: Revision
    ):
        values = body.model_dump(exclude_none=True)
        if "sourcePath" in body.model_fields_set:
            values["sourcePath"] = body.sourcePath
        return service.change_service(request.state.principal, id, revision, values)

    @router.delete("/services/{id}", status_code=204)
    def delete_service(id: str, request: Request, revision: Revision):
        service.change_service(request.state.principal, id, revision)
        return Response(status_code=204)

    @router.get("/repositories/{id}", response_model=Repository)
    def repository(id: str, request: Request):
        return service.repository_detail(request.state.principal, id)

    @router.patch("/repositories/{id}", response_model=Repository)
    def update_repository(
        id: str, body: UpdateRepository, request: Request, revision: Revision
    ):
        return service.update_repository(
            request.state.principal, id, revision, body.model_dump(exclude_unset=True)
        )

    @router.post("/repositories/{id}/sync", response_model=SyncJob, status_code=202)
    def sync(id: str, body: SyncInput, request: Request):
        return service.synchronize(request.state.principal, id, body.force)

    @router.get("/repositories/{id}/syncs", response_model=list[SyncJob])
    def syncs(id: str, request: Request):
        return service.sync_jobs(request.state.principal, id)

    @router.get("/repository-syncs/{id}", response_model=SyncJob)
    def sync_detail(id: str, request: Request):
        return service.sync_job(request.state.principal, id)

    return router
