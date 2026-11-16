from fastapi import APIRouter, Request
from platform_backend.modules.traffic.models import (
    NodeDeployment,
    PoolSpec,
    ProxyHost,
    ProxyPool,
)

from .requests import DeletePool, ImportPool, SplitPool, UpdatePool


def create_router(service):
    router = APIRouter(prefix="/api/v1/traffic", tags=["public proxy"])

    @router.get("/hosts", response_model=list[ProxyHost])
    def available_hosts(request: Request):
        return service.available_hosts(request.state.principal)

    @router.get("/pools", response_model=list[ProxyPool])
    def pools(request: Request):
        return service.list(request.state.principal)

    @router.post("/pools", response_model=ProxyPool, status_code=201)
    def create(body: PoolSpec, request: Request):
        return service.create(request.state.principal, body)

    @router.get("/pools/{identity}", response_model=ProxyPool)
    def get(identity: str, request: Request):
        return service.get(request.state.principal, identity)

    @router.put("/pools/{identity}", response_model=ProxyPool)
    def update(identity: str, body: UpdatePool, request: Request):
        return service.update(
            request.state.principal, identity, body.spec, body.revision
        )

    @router.post(
        "/pools/{identity}/split", response_model=dict[str, ProxyPool], status_code=201
    )
    def split(identity: str, body: SplitPool, request: Request):
        return service.split(
            request.state.principal, identity, body.revision, body.sourceName,
            body.name, body.vpsIds, body.hostnames,
        )

    @router.get("/pools/{identity}/config", response_model=PoolSpec)
    def config(identity: str, request: Request):
        return service.get(request.state.principal, identity).spec

    @router.post("/pools/{identity}/import", response_model=ProxyPool)
    def import_config(identity: str, body: ImportPool, request: Request):
        return service.import_config(
            request.state.principal, identity, body.content, body.revision
        )

    @router.get("/pools/{identity}/deployments", response_model=list[NodeDeployment])
    def deployments(identity: str, request: Request):
        return service.deployments(request.state.principal, identity)

    @router.post(
        "/pools/{identity}/reconcile",
        response_model=list[NodeDeployment],
        status_code=202,
    )
    def reconcile(identity: str, request: Request):
        return service.reconcile(request.state.principal, identity)

    @router.get("/pools/{identity}/certificates")
    def certificates(identity: str, request: Request):
        return service.certificates(request.state.principal, identity)

    @router.post("/pools/{identity}/certificates", status_code=202)
    def issue_certificates(identity: str, request: Request):
        return service.issue_certificates(request.state.principal, identity)

    @router.delete(
        "/pools/{identity}", status_code=202, response_model=list[NodeDeployment]
    )
    def delete(identity: str, body: DeletePool, request: Request):
        return service.delete(request.state.principal, identity, body.revision)

    return router
