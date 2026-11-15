"""Current data HTTP API, shared by production and mock."""

from typing import Annotated
from fastapi import APIRouter, Depends, Header, Request, Response, HTTPException, Query
from platform_backend.modules.data.models import (
    Cluster,
    Connection,
    Resource,
    AccessJob,
    DataAudit,
    DataResult,
)
from . import requests as inputs


def revision(value: Annotated[str, Header(alias="If-Match")]):
    try:
        number = int(value.strip('"'))
        if number < 1:
            raise ValueError()
        return number
    except ValueError:
        raise HTTPException(422, "If-Match must contain a positive revision")


Revision = Annotated[int, Depends(revision)]
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]


def create_router(service):
    router = APIRouter(prefix="/api/v1", tags=["data"])

    @router.get("/data-clusters", response_model=list[Cluster])
    def clusters(request: Request):
        return service.listing(request.state.principal, "clusters")

    @router.post("/data-clusters", response_model=Cluster, status_code=201)
    def create_cluster(body: inputs.CreateCluster, request: Request):
        values = body.model_dump(exclude={"bindings"})
        values["bindings"] = body.bindings
        return service.create_cluster(request.state.principal, values)

    @router.get("/data-clusters/{id}", response_model=Cluster)
    def cluster(id: str, request: Request):
        return service.get(request.state.principal, "clusters", id)

    @router.patch("/data-clusters/{id}", response_model=Cluster)
    def edit_cluster(
        id: str, body: inputs.EditCluster, request: Request, revision: Revision
    ):
        return service.update(
            request.state.principal,
            "clusters",
            id,
            revision,
            body.model_dump(exclude_none=True),
        )

    @router.delete("/data-clusters/{id}", status_code=204)
    def archive_cluster(id: str, request: Request, revision: Revision):
        service.archive(request.state.principal, "clusters", id, revision)
        return Response(status_code=204)

    @router.put("/data-clusters/{id}/bindings", response_model=Cluster)
    def cluster_bindings(
        id: str, body: inputs.Bindings, request: Request, revision: Revision
    ):
        return service.update(
            request.state.principal,
            "clusters",
            id,
            revision,
            {"bindings": body.bindings},
        )

    @router.get("/data-connections", response_model=list[Connection])
    def connections(request: Request):
        return service.listing(request.state.principal, "connections")

    @router.post("/data-connections", response_model=Connection, status_code=201)
    def create_connection(body: inputs.CreateConnection, request: Request):
        return service.create_connection(request.state.principal, body.model_dump())

    @router.get("/data-connections/{id}", response_model=Connection)
    def connection(id: str, request: Request):
        return service.get(request.state.principal, "connections", id)

    @router.patch("/data-connections/{id}", response_model=Connection)
    def edit_connection(
        id: str, body: inputs.EditConnection, request: Request, revision: Revision
    ):
        return service.update(
            request.state.principal,
            "connections",
            id,
            revision,
            body.model_dump(exclude_none=True),
        )

    @router.get("/data-resources", response_model=list[Resource])
    def resources(request: Request):
        return service.listing(request.state.principal, "resources")

    @router.get("/data-clusters/{id}/resources", response_model=list[Resource])
    def cluster_resources(id: str, request: Request):
        service.get(request.state.principal, "clusters", id)
        return service.listing(request.state.principal, "resources", id)

    @router.post(
        "/data-clusters/{id}/resources", response_model=Resource, status_code=201
    )
    def create_resource(id: str, body: inputs.CreateResource, request: Request):
        values = body.model_dump(exclude={"bindings"})
        values["bindings"] = body.bindings
        return service.create_resource(request.state.principal, id, values)

    @router.get("/data-resources/{id}", response_model=Resource)
    def resource(id: str, request: Request):
        return service.get(request.state.principal, "resources", id)

    @router.patch("/data-resources/{id}", response_model=Resource)
    def edit_resource(
        id: str, body: inputs.EditResource, request: Request, revision: Revision
    ):
        return service.update(
            request.state.principal,
            "resources",
            id,
            revision,
            body.model_dump(exclude_unset=True),
        )

    @router.put("/data-resources/{id}/bindings", response_model=Resource)
    def resource_bindings(
        id: str, body: inputs.Bindings, request: Request, revision: Revision
    ):
        return service.update(
            request.state.principal,
            "resources",
            id,
            revision,
            {"bindings": body.bindings},
        )

    @router.delete("/data-resources/{id}", status_code=204)
    def archive_resource(id: str, request: Request, revision: Revision):
        service.archive(request.state.principal, "resources", id, revision)
        return Response(status_code=204)

    @router.post(
        "/data-resources/{id}/queries", response_model=AccessJob, status_code=202
    )
    def query(id: str, body: inputs.Query, request: Request, key: Key):
        return service.submit(
            request.state.principal, id, "query", body.model_dump(by_alias=True), key
        )

    @router.post("/data-resources/{id}/rows", response_model=AccessJob, status_code=202)
    def rows(id: str, body: inputs.Rows, request: Request, key: Key):
        return service.submit(
            request.state.principal, id, "rows", body.model_dump(by_alias=True), key
        )

    @router.post(
        "/data-resources/{id}/row-mutations", response_model=AccessJob, status_code=202
    )
    def mutations(id: str, body: inputs.Mutations, request: Request, key: Key):
        return service.submit(
            request.state.principal,
            id,
            "mutations",
            body.model_dump(by_alias=True),
            key,
        )

    @router.post(
        "/data-resources/{id}/introspections", response_model=AccessJob, status_code=202
    )
    def introspect(id: str, request: Request, key: Key, body: inputs.Introspection | None = None):
        payload = body.model_dump(exclude_defaults=True) if body else {}
        return service.submit(request.state.principal, id, "introspect", payload, key)

    @router.get("/data-access-jobs/{id}", response_model=AccessJob)
    def job(id: str, request: Request):
        return service.job(request.state.principal, id)

    @router.get("/data-access-jobs/{id}/result", response_model=DataResult)
    def result(
        id: str,
        request: Request,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    ):
        return service.job(
            request.state.principal, id, result=True, offset=offset, limit=limit
        )

    @router.post("/data-access-jobs/{id}/cancel", response_model=AccessJob)
    def cancel(id: str, request: Request):
        return service.cancel(request.state.principal, id)

    @router.get("/data-audit-events", response_model=list[DataAudit])
    def audit(request: Request):
        return service.audit(request.state.principal)

    @router.get("/data-access-jobs/{id}/download")
    async def download(id: str, request: Request):
        return await request.app.state.data_transfer_proxy.download(request, id)

    @router.put("/data-access-jobs/{id}/upload")
    async def upload(id: str, request: Request):
        return await request.app.state.data_transfer_proxy.upload(request, id)

    return router
