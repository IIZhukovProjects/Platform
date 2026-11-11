"""Typed native browser operations, sharing the durable access queue."""

from fastapi import APIRouter, Request
from platform_backend.modules.data.models import AccessJob
from .routers import Key
from . import requests as inputs


def create_native_router(service):
    router = APIRouter(prefix="/api/v1/data-resources", tags=["data-browser"])

    @router.post("/{id}/objects/list", response_model=AccessJob, status_code=202)
    def objects(id: str, body: inputs.ObjectList, request: Request, key: Key):
        return service.submit(
            request.state.principal, id, "objects.list", body.model_dump(), key
        )

    @router.post("/{id}/objects/preview", response_model=AccessJob, status_code=202)
    def preview(id: str, body: inputs.ObjectPreview, request: Request, key: Key):
        return service.submit(
            request.state.principal, id, "objects.preview", body.model_dump(), key
        )

    @router.post("/{id}/objects/mutations", response_model=AccessJob, status_code=202)
    def mutate(id: str, body: inputs.ObjectMutation, request: Request, key: Key):
        return service.submit(
            request.state.principal, id, "objects.mutate", body.model_dump(), key
        )

    @router.post("/{id}/objects/transfers", response_model=AccessJob, status_code=202)
    def transfer(id: str, body: inputs.ObjectTransfer, request: Request, key: Key):
        return service.submit(
            request.state.principal, id, "objects.transfer", body.model_dump(), key
        )

    @router.post("/{id}/keys/scan", response_model=AccessJob, status_code=202)
    def scan(id: str, body: inputs.KeyScan, request: Request, key: Key):
        return service.submit(
            request.state.principal, id, "keys.scan", body.model_dump(), key
        )

    @router.post("/{id}/keys/read", response_model=AccessJob, status_code=202)
    def read(id: str, body: inputs.KeyRead, request: Request, key: Key):
        return service.submit(
            request.state.principal, id, "keys.read", body.model_dump(), key
        )

    @router.post("/{id}/keys/mutations", response_model=AccessJob, status_code=202)
    def edit(id: str, body: inputs.KeyMutation, request: Request, key: Key):
        return service.submit(
            request.state.principal, id, "keys.mutate", body.model_dump(), key
        )

    return router
