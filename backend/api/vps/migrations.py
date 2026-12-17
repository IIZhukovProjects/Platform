"""Administrator-only migration pipelines, independent of host detachment."""

from typing import Annotated, Literal
from fastapi import Depends, Header, Request
from pydantic import Field

from platform_backend.common.models import Model
from platform_backend.modules.vps.migrations import public_plan


class PlanRequest(Model):
    targetVpsId: str = Field(min_length=1, max_length=128)
    pipeline: Literal["workloads", "infrastructure"]


class Confirmation(Model):
    planId: str = Field(min_length=1, max_length=128)


def install(app, service, auth):
    deps = [Depends(auth)]
    key_type = Annotated[
        str, Header(alias="Idempotency-Key", min_length=1, max_length=128)
    ]

    @app.post(
        "/api/v1/vps/{source}/migration-plans", dependencies=deps, status_code=201
    )
    def plan(source: str, body: PlanRequest, request: Request):
        return public_plan(
            service.prepare(
                request.state.principal, source, body.targetVpsId, body.pipeline
            )
        )

    @app.get("/api/v1/vps/{source}/migration-plans/{identity}", dependencies=deps)
    def detail(source: str, identity: str, request: Request):
        return service.plan(request.state.principal, source, identity)

    @app.post("/api/v1/vps/{source}/migrations", dependencies=deps, status_code=202)
    def start(
        source: str, body: Confirmation, request: Request, idempotency_key: key_type
    ):
        return service.start(
            request.state.principal, source, body.planId, idempotency_key
        )

    @app.get("/api/v1/vps/{source}/migrations", dependencies=deps)
    def history(source: str, request: Request):
        return service.history(request.state.principal, source)

    @app.get("/api/v1/vps/{source}/migrations/{identity}", dependencies=deps)
    def operation(source: str, identity: str, request: Request):
        return service.get(request.state.principal, source, identity)

    @app.post(
        "/api/v1/vps/{source}/migrations/{identity}/retry",
        dependencies=deps,
        status_code=202,
    )
    def retry(source: str, identity: str, request: Request):
        return service.retry(request.state.principal, source, identity)
