"Real configuration history, agent observations and route management for VPS UI."

from platform_backend.modules.vps import service, repository
from platform_backend.api.vps.requests import HostSettings

import json
from typing import Annotated
from datetime import datetime, timezone
from fastapi import Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from platform_backend.modules.vps import service as state
from platform_backend.modules.vps.models import HostConfigurationView
from platform_backend.api.vps.responses import ConfigurationHistory


def stamp(value):
    return (
        datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
    )


def install_vps_state_routes(app, store, auth, operation, envelope):
    deps = [Depends(auth)]

    def host(id):
        return service.require_host(store, id)

    def active(id):
        return service.active_host(store, id)

    def proxy(id, path):
        return service.agent_request(store, id, "GET", path)

    @app.get(
        "/api/v1/vps/{id}/configuration",
        dependencies=deps,
        tags=["vps-state"],
        response_model=HostConfigurationView,
    )
    def configuration(id: str):
        host(id)
        agent = state.ensure_agent(store, id)
        latest = repository.latest_config(store, id)
        public = (
            None
            if latest is None
            else {
                "id": latest["id"],
                "generation": latest["generation"],
                "spec": state.configuration_projection(store, latest),
                "createdAt": latest["created_at"],
            }
        )
        return {
            "vpsId": id,
            "revision": agent["revision"],
            "desiredGeneration": agent["desired_generation"],
            "appliedGeneration": agent["applied_generation"],
            "desired": public,
            "agent": state.public_agent(agent),
        }

    @app.get(
        "/api/v1/vps/{id}/configuration-versions",
        dependencies=deps,
        tags=["vps-state"],
        response_model=ConfigurationHistory,
    )
    def history(id: str, limit: int = Query(50, ge=1, le=100)):
        host(id)
        rows = repository.configuration_records(store, id, limit)
        return {
            "items": [
                {
                    "id": r["id"],
                    "generation": r["generation"],
                    "spec": state.configuration_projection(store, r),
                    "createdAt": stamp(r["created_at"]),
                }
                for r in rows
            ]
        }

    @app.put(
        "/api/v1/vps/{id}/configuration",
        dependencies=deps,
        tags=["vps-state"],
        status_code=202,
    )
    def set_configuration(
        id: str,
        body: HostSettings,
        if_match: Annotated[str, Header()],
        idempotency_key: Annotated[str, Header(min_length=1)],
    ):
        job = service.request_configuration(
            store, id, body.model_dump(), if_match, idempotency_key
        )
        return JSONResponse(
            envelope("operations", [operation(job)], True), status_code=202
        )

    @app.get(
        "/api/v1/vps/{id}/observation-history", dependencies=deps, tags=["vps-state"]
    )
    def observations(id: str, limit: int = Query(50, ge=1, le=100)):
        host(id)
        rows = repository.observation_records(store, id, limit)
        return {
            "items": [
                {
                    "id": r["id"],
                    "receivedAt": stamp(r["received_at"]),
                    "observation": json.loads(r["payload"]),
                }
                for r in rows
            ]
        }

    @app.get("/api/v1/vps/{id}/audit-events", dependencies=deps, tags=["vps-state"])
    def audit(id: str, limit: int = Query(50, ge=1, le=100)):
        host(id)
        rows = repository.audit_records(store, id, limit)
        return {
            "items": [
                {
                    "id": r["id"],
                    "action": r["action"],
                    "operationId": r["operation_id"],
                    "createdAt": stamp(r["created_at"]),
                    "details": json.loads(r["details"]),
                }
                for r in rows
            ]
        }

    @app.get("/api/v1/operations/{id}/steps", dependencies=deps, tags=["vps-state"])
    def steps(id: str):
        if not store.get_job(id):
            raise HTTPException(404, "Operation not found")
        rows = repository.step_records(store, id, deterministic=False)
        return {
            "items": [
                {
                    "id": r["id"],
                    "key": r["step_key"],
                    "status": r["status"],
                    "attempt": r["attempt"],
                    "createdAt": stamp(r["created_at"]),
                    "details": json.loads(r["details"]),
                }
                for r in rows
            ]
        }

    @app.get("/api/v1/vps/{id}/routes", dependencies=deps, tags=["ingress"])
    def routes(id: str):
        return proxy(id, "/v1/ingress/routes")

    @app.get(
        "/api/v1/vps/{id}/configuration/status", dependencies=deps, tags=["vps-state"]
    )
    def configuration_status(id: str):
        return proxy(id, "/v1/configuration")
