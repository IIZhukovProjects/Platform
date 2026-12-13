"""Control API and the conditional polling endpoint."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from platform_backend.common.errors import DomainError
from platform_backend.modules.dynamic_config.models import (
    ConfigCredential,
    ConfigDetail,
    ConfigRevision,
    ConfigSnapshot,
    ConfigSummary,
    ConfigTarget,
    IssuedCredential,
)

from .requests import PublishConfig, RegisterConfig, RestoreConfig

RUNTIME_PATH = "/api/v1/runtime/configuration"
bearer = HTTPBearer(auto_error=False, scheme_name="ConfigWorkload")
Revision = Annotated[str, Header(alias="If-Match", pattern=r'^(?:[0-9]{1,19}|"[0-9]{1,19}")$')]


def create_router(service):
    router = APIRouter(prefix="/api/v1/configurations", tags=["dynamic configuration"])

    @router.get("", response_model=list[ConfigSummary])
    def listing(request: Request):
        return service.list(request.state.principal)

    @router.post("", response_model=ConfigTarget)
    def register(body: RegisterConfig, request: Request):
        return service.register(
            request.state.principal,
            body.serviceId,
            body.environmentId,
            body.schema_,
        )

    @router.get("/{id}", response_model=ConfigDetail)
    def detail(id: str, request: Request):
        return service.detail(request.state.principal, id)

    @router.delete("/{id}", status_code=204)
    def delete(id: str, request: Request, revision: Revision):
        service.delete(request.state.principal, id, int(revision.strip('"')))
        return Response(status_code=204)

    @router.get("/{id}/revisions", response_model=list[ConfigRevision])
    def history(id: str, request: Request):
        return service.history(request.state.principal, id)

    @router.post("/{id}/revisions", response_model=ConfigRevision, status_code=201)
    def publish(id: str, body: PublishConfig, request: Request):
        return service.publish(
            request.state.principal, id, body.expectedRevision, values=body.values
        )

    @router.post("/{id}/rollback", response_model=ConfigRevision, status_code=201)
    def rollback(id: str, body: RestoreConfig, request: Request):
        return service.publish(
            request.state.principal, id, body.expectedRevision, restore=body.revision
        )

    @router.get("/{id}/credentials", response_model=list[ConfigCredential])
    def credentials(id: str, request: Request):
        return service.credentials(request.state.principal, id)

    @router.post("/{id}/credentials", response_model=IssuedCredential, status_code=201)
    def issue(id: str, request: Request):
        credential, token = service.issue(request.state.principal, id)
        return IssuedCredential(
            **credential.model_dump(), token=token, path=RUNTIME_PATH
        )

    @router.delete("/{id}/credentials/{credential_id}", status_code=204)
    def revoke(id: str, credential_id: str, request: Request):
        service.revoke(request.state.principal, id, credential_id)
        return Response(status_code=204)

    return router


def create_runtime_router(service):
    router = APIRouter(tags=["configuration runtime"])

    @router.get(
        RUNTIME_PATH,
        response_model=ConfigSnapshot,
        responses={304: {"description": "Unchanged"}},
    )
    def snapshot(
        response: Response,
        authorization: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
        if_none_match: Annotated[str | None, Header()] = None,
    ):
        if authorization is None:
            raise DomainError("unauthenticated", "Configuration credential required")
        ident, revision = service.snapshot(authorization.credentials)
        etag = f'"{ident}-{revision.revision}"'
        headers = {"ETag": etag, "Cache-Control": "no-store"}
        if if_none_match and any(
            tag.strip().removeprefix("W/") in (etag, "*")
            for tag in if_none_match.split(",")
        ):
            return Response(status_code=304, headers=headers)
        response.headers.update(headers)
        return ConfigSnapshot(
            schemaVersion=revision.schemaVersion,
            revision=revision.revision,
            values=revision.values,
        )

    return router
