"SSH host-key discovery and explicit confirmation without sending credentials."

from platform_backend.modules.vps import service
from platform_backend.modules.vps.models import HostKeyConfirmation, SshConnectionChange
from platform_backend.api.vps.requests import (
    ConnectionInput as Empty,
    ConnectionConfirmation as Confirmation,
    ConnectionUpdate,
)

from typing import Annotated
from fastapi import Depends, Header
from fastapi.responses import JSONResponse


def install_connection_routes(
    app, store, auth, operation, envelope, *, host_key_inspector=None
):
    deps = [Depends(auth)]

    @app.post(
        "/api/v1/vps/{id}/connection-checks",
        dependencies=deps,
        tags=["vps-connections"],
        status_code=202,
    )
    def check(
        id: str, body: Empty, idempotency_key: Annotated[str, Header(min_length=1)]
    ):
        job = service.request_connection_check(store, id, idempotency_key)
        return JSONResponse(
            envelope("operations", [operation(job)], True), status_code=202
        )

    @app.post(
        "/api/v1/vps/{id}/host-key-confirmations",
        dependencies=deps,
        tags=["vps-connections"],
    )
    def confirm(id: str, body: Confirmation):
        return service.confirm_host_key(
            store,
            id,
            HostKeyConfirmation(**body.model_dump(exclude_unset=True)),
            inspector=host_key_inspector,
        )


def install_connection_update(app, store, auth):
    @app.patch(
        "/api/v1/vps/{id}/connection",
        dependencies=[Depends(auth)],
        tags=["vps-connections"],
    )
    def patch_connection(
        id: str, body: ConnectionUpdate, if_match: Annotated[str, Header()]
    ):
        return service.change_connection(
            store, id, SshConnectionChange(**body.model_dump()), if_match
        )
