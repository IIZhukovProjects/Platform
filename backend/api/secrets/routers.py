"""Secret HTTP operations. Plaintext only leaves the explicit reveal endpoint."""

from typing import Annotated, Literal
from fastapi import APIRouter, Request, Response, Header, Depends, HTTPException, Query
from platform_backend.common.cursors import MAX_CURSOR_LENGTH
from platform_backend.common.models import Model
from platform_backend.modules.secrets.models import (
    ManagedSecret,
    SecretVersion,
    SecretAudit,
)
from .requests import CreateSecret, UpdateSecret, RevealSecret

RUNTIME_SECRET_PATH = "/api/v1/runtime/secrets/{id}"


class SecretPage(Model):
    items: list[ManagedSecret]
    nextCursor: str | None
    hasMore: bool


def create_runtime_router(service):
    router = APIRouter(tags=["runtime secrets"])

    @router.head(RUNTIME_SECRET_PATH, status_code=204)
    @router.get(RUNTIME_SECRET_PATH)
    def reveal(id: str, request: Request, response: Response):
        read_value = request.method == "GET"
        result = service.reveal_workload(
            request.state.principal,
            request.state.observability_workload,
            id,
            read_value=read_value,
        )
        response.headers["Cache-Control"] = "no-store"
        if not read_value:
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        return result

    return router


def revision(if_match: Annotated[str, Header(alias="If-Match")]):
    try:
        number = int(if_match.strip('"'))
        if number < 1:
            raise ValueError()
        return number
    except ValueError:
        raise HTTPException(422, "If-Match must contain a positive revision")


Revision = Annotated[int, Depends(revision)]


def create_router(service):
    router = APIRouter(prefix="/api/v1/secrets", tags=["secrets"])

    @router.get("", response_model=list[ManagedSecret])
    def listing(request: Request):
        return service.list(request.state.principal)

    @router.get('/page', response_model=SecretPage)
    def page(
        request: Request,
        response: Response,
        limit: int = Query(100, ge=1, le=200),
        cursor: str | None = Query(None, min_length=1, max_length=MAX_CURSOR_LENGTH),
        search: str = Query('', max_length=128),
        status: Literal['active', 'archived'] | None = None,
        projectId: str | None = Query(None, min_length=1, max_length=256),
    ):
        response.headers['Cache-Control'] = 'no-store'
        return service.page(
            request.state.principal, limit=limit, cursor=cursor,
            search=search, status=status, project_id=projectId,
        )

    @router.post("", response_model=ManagedSecret, status_code=201)
    def create(body: CreateSecret, request: Request):
        return service.create(
            request.state.principal,
            body.name,
            body.description,
            body.bindings,
            body.value.get_secret_value(),
        )

    @router.get("/{id}", response_model=ManagedSecret)
    def get(id: str, request: Request):
        return service.get(request.state.principal, id)

    @router.patch("/{id}", response_model=ManagedSecret)
    def update(id: str, body: UpdateSecret, request: Request, revision: Revision):
        changes = body.model_dump(exclude_unset=True, exclude={"value", "bindings"})
        if "bindings" in body.model_fields_set:
            changes["bindings"] = body.bindings
        return service.update(
            request.state.principal,
            id,
            revision,
            changes,
            body.value.get_secret_value() if body.value else None,
        )

    @router.delete("/{id}", status_code=204)
    def archive(id: str, request: Request, revision: Revision):
        service.archive(request.state.principal, id, revision)
        return Response(status_code=204)

    @router.post("/{id}/reveal")
    def reveal(id: str, body: RevealSecret, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return service.reveal(request.state.principal, id, body.version)

    @router.get("/{id}/versions", response_model=list[SecretVersion])
    def versions(id: str, request: Request):
        return service.history(request.state.principal, id)

    @router.get("/{id}/audit-events", response_model=list[SecretAudit])
    def audit(id: str, request: Request):
        return service.history(request.state.principal, id, audit=True)

    return router
