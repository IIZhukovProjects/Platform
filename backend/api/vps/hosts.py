"Real host metadata, detach plans and cancellation, separate from synthetic domains."

from platform_backend.modules.vps import service
from platform_backend.modules.vps.models import HostChange, DetachCommand
from platform_backend.api.vps.requests import (
    HostPatch,
    HostEmpty as Empty,
    HostCancel as Cancel,
    HostDetach as Detach,
)

from typing import Annotated
from fastapi import Depends, Header, Request
from fastapi.responses import JSONResponse


def install_host_routes(app, store, auth, render_vps, render_operation, envelope):
    deps = [Depends(auth)]

    @app.patch("/api/v1/vps/{id}", dependencies=deps, tags=["real-vps"])
    def patch_host(
        id: str, body: HostPatch, request: Request, if_match: Annotated[str, Header()]
    ):
        row = service.change_host(
            store, id, HostChange(**body.model_dump(exclude_unset=True)), if_match
        )
        return envelope(
            "vps", [render_vps(row, getattr(request.state, "principal", None))], True
        )

    @app.post("/api/v1/vps/{id}/detach-plans", dependencies=deps, tags=["real-vps"])
    def detach_plan(id: str, body: Empty):
        return service.create_detach_plan(store, id)

    @app.post(
        "/api/v1/vps/{id}/detach", dependencies=deps, tags=["real-vps"], status_code=202
    )
    def detach(
        id: str, body: Detach, idempotency_key: Annotated[str, Header(min_length=1)]
    ):
        job = service.request_detach(
            store, id, DetachCommand(**body.model_dump()), idempotency_key
        )
        return JSONResponse(
            envelope("operations", [render_operation(job)], True), status_code=202
        )

    @app.post("/api/v1/operations/{id}/cancel", dependencies=deps, tags=["real-vps"])
    def cancel(id: str, body: Cancel):
        job, receipt = service.cancel_operation(store, id)
        result = envelope("operations", [render_operation(job)], True)
        if receipt is not None:
            result["meta"].update(
                cancellationRequested=True, agentStatus=receipt["status"]
            )
        return result
