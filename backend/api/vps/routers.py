"Real VPS management HTTP API; synthetic routes run in the separate mock app."

from __future__ import annotations

import hmac
import ipaddress
import json
import re
from typing import Annotated, Literal
from fastapi import Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from platform_backend.modules.vps.repository import (
    Store,
    identifier,
)
from platform_backend.infrastructure.vps.client import AgentHTTPError
from platform_backend.modules.identity.permissions import Principal
from .requests import (
    AddHost,
    Command,
    NetworkRecord,
    ServiceAction,
    Empty,
    ProjectBindings,
)
from .presenters import VpsPresenter
from platform_backend.common.models import OperationStatus


def validate_project_id(value):
    if not re.fullmatch("[a-z][a-z0-9-]{0,48}", value):
        raise HTTPException(
            422, "Project ID must be a lowercase DNS label, at most 49 characters"
        )
    return value


def install(app, store=None, token=None, auth_dependency=None, host_key_inspector=None):
    """Register real VPS routes on the application supplied by the root factory."""
    database = store or Store()
    control_token = token or database.config.control_token
    if not control_token and auth_dependency is None:
        raise RuntimeError("PLATFORM_CONTROL_TOKEN is required")
    app.state.control = database

    def auth(request: Request, authorization: Annotated[str | None, Header()] = None):
        supplied = (authorization or "").removeprefix("Bearer ")
        if not (authorization or "").startswith("Bearer ") or not hmac.compare_digest(
            supplied, control_token
        ):
            raise HTTPException(401, "Invalid control token")
        request.state.principal = Principal("service:control", True)

    auth = auth_dependency or auth
    deps = [Depends(auth)]

    @app.get("/healthz", tags=["system"])
    def health():
        return {"status": "ok", "mode": "control"}

    @app.get("/readyz", tags=["system"])
    def ready():
        try:
            with database.engine.connect() as connection:
                connection.exec_driver_sql("SELECT 1")
        except Exception:
            raise HTTPException(503, "Platform database unavailable")
        return {"status": "ready", "mode": "control"}

    def host(ident):
        value = database.host(ident)
        if not value:
            raise HTTPException(404, "VPS not found")
        return value

    presenter = VpsPresenter(database)
    operation, vps, envelope = presenter.operation, presenter.vps, presenter.envelope

    def enqueue(ident, kind, payload, key, actor=None):
        from platform_backend.modules.vps.service import request_operation

        job = request_operation(database, ident, kind, payload, key, actor=actor)
        return JSONResponse(
            envelope("operations", [operation(job)], True), status_code=202,
            headers={"X-Platform-Operation-Id": job["id"]}
        )

    @app.get("/api/v1/vps", dependencies=deps, tags=["real-vps"])
    def list_hosts(
        request: Request,
        q: str | None = None,
        maintenance: bool | None = None,
        schedulingEnabled: bool | None = None,
        availability: str | None = None,
        preparationState: Literal["unprepared", "preparing", "ready", "failed"]
        | None = None,
        labels: str | None = None,
        region: str | None = None,
        providerIntegrationId: str | None = None,
        limit: int = Query(100, ge=1, le=100),
        cursor: str | None = None,
        sort: Literal["name"] | None = None,
    ):
        from platform_backend.modules.vps.service import filter_hosts
        from platform_backend.common.cursors import CursorCodec, principal_scope

        filters = {
            "q": q,
            "maintenance": maintenance,
            "schedulingEnabled": schedulingEnabled,
            "availability": availability,
            "preparationState": preparationState,
            "labels": labels,
            "region": region,
            "providerIntegrationId": providerIntegrationId,
        }
        next_cursor = None
        if sort == "name":
            codec = CursorCodec(database.encrypt, database.decrypt)
            scope = [filters, principal_scope(getattr(request.state, "principal", None))]
            boundary = None
            if cursor is not None:
                pos = codec.decode(cursor, "vps.name", scope)
                boundary = (pos["name"], pos["id"])
            def position(row):
                return row["name"].casefold(), row["id"]
            rows = sorted((row for row in filter_hosts(database, filters)
                           if boundary is None or position(row) > boundary), key=position)
        else:
            rows = filter_hosts(database, {**filters, "cursor": cursor})
        from platform_backend.modules.vps.repository import host_projects_map
        project_ids = host_projects_map(database, [r["id"] for r in rows])
        if auth_dependency is not None:
            principal = request.state.principal
            from platform_backend.modules.vps.repository import host_project_ids

            rows = [
                row
                for row in rows
                if principal.allows("vps.read", project_ids.get(row["id"], ()))
            ]
        page = presenter.vps_many(rows[:limit], getattr(request.state, "principal", None), project_ids)
        result = envelope("vps", page)
        if len(rows) > limit:
            next_cursor = page[-1]["id"]
            if sort == "name":
                name, ident = position(rows[limit - 1])
                next_cursor = codec.encode("vps.name", scope, {"name": name, "id": ident})
        result["page"] = {
            "hasMore": len(rows) > limit,
            "nextCursor": next_cursor,
            "total": None,
        }
        return result

    @app.get("/api/v1/vps/{id}/project-bindings", dependencies=deps, tags=["real-vps"])
    def project_bindings(id: str):
        host(id)
        from platform_backend.modules.vps.repository import host_project_ids

        return {"vpsId": id, "projectIds": host_project_ids(database, id)}

    @app.put("/api/v1/vps/{id}/project-bindings", dependencies=deps, tags=["real-vps"])
    def change_project_bindings(id: str, body: ProjectBindings):
        host(id)
        from platform_backend.modules.vps.repository import (
            set_host_projects,
            host_project_ids,
        )

        set_host_projects(database, id, body.projectIds)
        return {"vpsId": id, "projectIds": host_project_ids(database, id)}

    @app.get("/api/v1/vps/{id}", dependencies=deps, tags=["real-vps"])
    def read_host(id: str, request: Request):
        return envelope(
            "vps", [vps(host(id), getattr(request.state, "principal", None))], True
        )

    @app.post("/api/v1/vps", dependencies=deps, tags=["real-vps"], status_code=202)
    def add_host(
        body: AddHost,
        request: Request,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=256)],
    ):
        from platform_backend.modules.vps.service import register_host
        from platform_backend.api.common.security import authenticated

        job = register_host(
            database,
            body.name,
            {
                "ssh_host": body.ssh.host,
                "ssh_port": body.ssh.port,
                "ssh_user": body.ssh.username,
                "password": body.ssh.password.get_secret_value()
                if body.ssh.password
                else None,
                "private_key": body.ssh.privateKey.get_secret_value()
                if body.ssh.privateKey
                else None,
                "expected_fingerprint": body.ssh.expectedFingerprint,
            },
            body.labels,
            body.region.model_dump() if body.region else None,
            idempotency_key,
            **({"enrollment_mode":body.enrollmentMode,"actor":authenticated(request)} if body.enrollmentMode!="automatic" else {}),
        )
        return JSONResponse(
            envelope("operations", [operation(job)], True), status_code=202
        )

    @app.post(
        "/api/v1/vps/{id}/prepare",
        dependencies=deps,
        tags=["real-vps"],
        status_code=202,
    )
    def prepare(
        id: str, body: Empty, idempotency_key: Annotated[str, Header(min_length=1)]
    ):
        return enqueue(id, "vps.onboard", {}, idempotency_key)

    @app.post(
        "/api/v1/vps/{id}/observations",
        dependencies=deps,
        tags=["real-vps"],
        status_code=202,
    )
    def observe(
        id: str, body: Empty, idempotency_key: Annotated[str, Header(min_length=1)]
    ):
        return enqueue(id, "vps.observe", {}, idempotency_key)

    @app.get("/api/v1/vps/{id}/observations", dependencies=deps, tags=["real-vps"])
    def observations(id: str):
        return {"vpsId": id, "observation": json.loads(host(id)["observation"])}

    @app.post(
        "/api/v1/vps/{id}/commands",
        dependencies=deps,
        tags=["real-vps"],
        status_code=202,
    )
    def command(
        id: str, body: Command, request: Request, idempotency_key: Annotated[str, Header(min_length=1)]
    ):
        return enqueue(
            id, "vps.command", body.model_dump(exclude_none=True), idempotency_key, actor=request.state.principal if getattr(request.state, "principal", None) and request.state.principal.session_id else None
        )

    @app.post(
        "/api/v1/vps/{id}/projects/{project_id}/down",
        dependencies=deps,
        tags=["real-vps"],
        status_code=202,
    )
    def down(
        id: str,
        project_id: str,
        body: Empty,
        idempotency_key: Annotated[str, Header(min_length=1)],
    ):
        validate_project_id(project_id)
        return enqueue(
            id, "vps.project-down", {"projectId": project_id}, idempotency_key
        )

    @app.get(
        "/api/v1/vps/{id}/projects/{project_id}", dependencies=deps, tags=["real-vps"]
    )
    def project_status(id: str, project_id: str):
        validate_project_id(project_id)
        return proxy(id, "GET", "/v1/projects/" + project_id)

    @app.get("/api/v1/operations", dependencies=deps, tags=["real-vps"])
    def operations(
        request: Request,
        vpsId: str | None = None,
        kind: str | None = None,
        status: OperationStatus | None = None,
        targetType: str | None = None,
        targetId: str | None = None,
        scope: Literal["all", "vps"] | None = None,
        summary: bool = False,
        limit: int = Query(100, ge=1, le=100),
        cursor: str | None = Query(None, max_length=2048),
    ):
        from platform_backend.modules.vps.repository import operation_page

        rows, page = operation_page(
            database,
            {
                "vpsId": vpsId,
                "kind": kind,
                "status": status,
                "targetType": targetType,
                "targetId": targetId,
                "scope": scope,
            },
            cursor,
            limit,
            summary=summary,
            principal=request.state.principal,
        )
        result = envelope("operations", presenter.operations(rows, summary=summary))
        result["page"] = page
        return result

    @app.get("/api/v1/operations/{id}", dependencies=deps, tags=["real-vps"])
    def get_operation(id: str):
        job = database.get_job(id)
        if not job:
            raise HTTPException(404, "Operation not found")
        return envelope("operations", [operation(job)], True)

    @app.get("/api/v1/network", dependencies=deps, tags=["network"])
    def network():
        config = database.network()
        return {
            "cidr": config.get("mesh_cidr", database.config.mesh_cidr),
            "domain": "platform.internal",
            "hubIp": config.get("mesh_hub_ip"),
            "records": config.get("dns_records", {}),
            "hosts": [
                {
                    "id": h["id"],
                    "ip": h["mesh_ip"],
                    "domain": json.loads(h["public"]).get(
                        "dnsName", h["name"] + ".vps.platform.internal"
                    ),
                    "status": h["status"],
                }
                for h in database.list_hosts()
            ],
        }

    @app.post(
        "/api/v1/network/records", dependencies=deps, tags=["network"], status_code=202
    )
    def add_network_record(
        body: NetworkRecord, idempotency_key: Annotated[str, Header(min_length=1)]
    ):
        try:
            address = str(ipaddress.ip_address(body.ip))
        except ValueError:
            raise HTTPException(422, "Invalid private IP")
        allocated = next(
            (row for row in database.list_hosts() if row["mesh_ip"] == address), None
        )
        if not allocated:
            raise HTTPException(422, "Record IP must belong to an allocated VPS")
        config = database.network()
        hub = config.get("hub_host", {}).get("id")
        if not hub or not config.get("mesh_hub_ip"):
            raise HTTPException(409, "Managed DNS hub is not ready")
        if config.get("dns_record_owners", {}).get(body.name):
            raise HTTPException(409, "DNS record belongs to a managed project")
        return enqueue(
            hub, "network.dns", {"name": body.name, "ip": address}, idempotency_key
        )

    def agent_client(id):
        from platform_backend.infrastructure.vps.client import agent_connection

        row = host(id)
        from platform_backend.modules.vps.service import ensure_agent

        agent_state = ensure_agent(database, id)
        if (
            agent_state["status"] == "revoked"
            or agent_state.get("desired_status") == "revoked"
        ):
            raise HTTPException(409, "Agent access has been revoked")
        url = json.loads(row["public"]).get("agentUrl")
        if not url:
            raise HTTPException(409, "VPS agent is not ready")
        return agent_connection(url, database.decrypt(row["credential"])["agent_token"])

    def command_on_host(id, command_id):
        job = database.get_job(command_id)
        if not job or job["host_id"] != id:
            raise HTTPException(404, "Command not found for this VPS")

    def proxy(id, method, path, data=None):
        client = agent_client(id)
        try:
            return client.request(method, path, data)
        except AgentHTTPError as exc:
            if exc.status_code in (404, 409, 422):
                raise HTTPException(
                    exc.status_code, "Agent rejected this resource state or request"
                ) from None
            raise HTTPException(
                502, "Agent request failed; inspect operation and connectivity"
            ) from None
        except Exception:
            raise HTTPException(
                502, "Agent request failed; inspect operation and connectivity"
            )
        finally:
            client.close()

    @app.get(
        "/api/v1/vps/{id}/commands/{command_id}", dependencies=deps, tags=["real-vps"]
    )
    def command_status(id: str, command_id: str):
        command_on_host(id, command_id)
        return proxy(id, "GET", "/v1/commands/" + command_id)

    @app.get(
        "/api/v1/vps/{id}/commands/{command_id}/logs",
        dependencies=deps,
        tags=["real-vps"],
    )
    def command_logs(id: str, command_id: str, cursor: int = 0, limit: int = 65536):
        if cursor < 0 or not 1 <= limit <= 1048576:
            raise HTTPException(422, "Invalid log pagination")
        command_on_host(id, command_id)
        return proxy(
            id, "GET", f"/v1/commands/{command_id}/logs?cursor={cursor}&limit={limit}"
        )

    @app.post(
        "/api/v1/vps/{id}/commands/{command_id}/cancel",
        dependencies=deps,
        tags=["real-vps"],
    )
    def cancel_command(id: str, command_id: str, body: Empty):
        command_on_host(id, command_id)
        return proxy(id, "POST", "/v1/commands/" + command_id + "/cancel", {})

    @app.post(
        "/api/v1/vps/{id}/services/{name}/actions",
        dependencies=deps,
        tags=["real-vps"],
        status_code=202,
    )
    def service_action(
        id: str,
        name: str,
        body: ServiceAction,
        idempotency_key: Annotated[str, Header(min_length=1)],
    ):
        if not __import__("re").fullmatch("[a-zA-Z0-9_.@-]{1,80}", name):
            raise HTTPException(422, "Invalid service name")
        return enqueue(
            id,
            "vps.service-action",
            {"serviceName": name, **body.model_dump()},
            idempotency_key,
        )

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        codes = {
            401: "UNAUTHENTICATED",
            404: "NOT_FOUND",
            409: "CONFLICT",
            412: "REVISION_MISMATCH",
            422: "VALIDATION_FAILED",
            502: "SOURCE_UNAVAILABLE",
        }
        return JSONResponse(
            {
                "error": {
                    "code": codes.get(exc.status_code, "REQUEST_FAILED"),
                    "message": str(exc.detail),
                    "fieldErrors": [],
                    "retryable": exc.status_code >= 500,
                    "operationId": None,
                },
                "meta": {"requestId": identifier("req")},
            },
            status_code=exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def input_error(request, exc):
        return JSONResponse(
            {
                "error": {
                    "code": "VALIDATION_FAILED",
                    "message": "Invalid request",
                    "fieldErrors": [
                        {
                            "path": ".".join(map(str, e["loc"])),
                            "code": e["type"],
                            "message": e["msg"],
                        }
                        for e in exc.errors()
                    ],
                    "retryable": False,
                    "operationId": None,
                },
                "meta": {"requestId": identifier("req")},
            },
            status_code=422,
        )

    @app.get("/api/v1/vps/{id}/projects", dependencies=deps, tags=["real-vps"])
    def list_host_projects(id: str):
        return proxy(id, "GET", "/v1/projects")

    from platform_backend.api.vps.agents import install_agent_routes

    install_agent_routes(app, database, auth)
    from platform_backend.api.vps.connections import (
        install_connection_routes,
        install_connection_update,
    )

    install_connection_routes(
        app, database, auth, operation, envelope, host_key_inspector=host_key_inspector
    )
    install_connection_update(app, database, auth)
    from platform_backend.api.vps.configuration import install_vps_state_routes

    install_vps_state_routes(app, database, auth, operation, envelope)
    from platform_backend.api.vps.hosts import install_host_routes

    install_host_routes(app, database, auth, vps, operation, envelope)
    from platform_backend.api.vps.terminal import install_terminal_routes

    install_terminal_routes(app, database, auth)
    from platform_backend.api.observability.metrics import install_metrics_routes

    install_metrics_routes(app, database, auth)
    from platform_backend.api.operations.history import install_history_routes

    install_history_routes(app, database, auth, proxy)
    return app
