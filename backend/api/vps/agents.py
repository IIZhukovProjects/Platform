"""Real durable agent lifecycle API. Secrets never appear in read representations."""

from __future__ import annotations
from platform_backend.modules.vps import service, repository
from platform_backend.api.vps.requests import AgentAction as Action, AgentUpgrade
from platform_backend.api.common.security import authenticated
import json
from datetime import datetime, timezone
from typing import Annotated
from fastapi import Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from platform_backend.modules.vps import service as state
from platform_backend.modules.vps.models import AgentView
from platform_backend.api.vps.responses import AgentList, ConfigurationHistory


def stamp(value):
    return (
        datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
        if value
        else None
    )


def install_agent_routes(app, store, auth):
    state.initialize(store)
    from .presenters import VpsPresenter

    presenter = VpsPresenter(store)

    def operation_response(job):
        return JSONResponse(
            presenter.envelope("operations", [presenter.operation(job)], True),
            status_code=202,
        )

    deps = [Depends(auth)]

    def lookup(identity):
        return service.find_agent(store, identity)

    def by_host(host_id):
        return service.agent_for_host(store, host_id)

    @app.get(
        "/api/v1/agents", dependencies=deps, tags=["agents"], response_model=AgentList
    )
    def list_agents():
        values = [state.public_agent(row) for row in service.list_agents(store)]
        return {
            "data": [{"type": "agent", "id": v["id"]} for v in values],
            "entities": {"agents": {v["id"]: v for v in values}},
            "meta": {"mock": False},
        }

    @app.get(
        "/api/v1/agents/{id}",
        dependencies=deps,
        tags=["agents"],
        response_model=AgentView,
    )
    def read_agent(id: str):
        return state.public_agent(lookup(id))

    @app.get(
        "/api/v1/vps/{id}/agent",
        dependencies=deps,
        tags=["agents"],
        response_model=AgentView,
    )
    def host_agent(id: str):
        return state.public_agent(by_host(id))

    @app.get(
        "/api/v1/agents/{id}/configuration-versions",
        dependencies=deps,
        tags=["agents"],
        response_model=ConfigurationHistory,
    )
    def config_versions(id: str, limit: int = Query(50, ge=1, le=100)):
        agent = lookup(id)
        rows = repository.configuration_records(store, agent["host_id"], limit)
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

    @app.get("/api/v1/agents/{id}/observations", dependencies=deps, tags=["agents"])
    def observations(id: str, limit: int = Query(50, ge=1, le=100)):
        agent = lookup(id)
        rows = repository.observation_records(store, agent["host_id"], limit)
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

    @app.get("/api/v1/agents/{id}/audit-events", dependencies=deps, tags=["agents"])
    def audits(id: str, limit: int = Query(50, ge=1, le=100)):
        agent = lookup(id)
        rows = repository.audit_records(store, agent["host_id"], limit)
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

    def enqueue(host_id, action, body, revision, key):
        return operation_response(
            service.request_agent_action(
                store, host_id, action, body.version, revision, key
            )
        )

    @app.post(
        "/api/v1/vps/{id}/agent/upgrade",
        dependencies=deps,
        tags=["agents"],
        status_code=202,
    )
    def upgrade(
        id: str,
        body: AgentUpgrade,
        request: Request,
        if_match: Annotated[str, Header()],
        idempotency_key: Annotated[str, Header(min_length=1)],
    ):
        if body.mode == "software-only":
            return operation_response(
                service.request_agent_action(
                    store, id, "upgrade", body.version, if_match, idempotency_key,
                    software_source=body.sourceSha256, actor=authenticated(request),
                )
            )
        return enqueue(id, "upgrade", body, if_match, idempotency_key)

    for action in (
        "check",
        "restart",
        "rotate-credential",
        "revoke",
        "re-enroll",
    ):

        def make(action):
            def route(
                id: str,
                body: Action,
                if_match: Annotated[str, Header()],
                idempotency_key: Annotated[str, Header(min_length=1)],
            ):
                return enqueue(id, action, body, if_match, idempotency_key)

            route.__name__ = "agent_" + action.replace("-", "_")
            return route

        app.add_api_route(
            "/api/v1/vps/{id}/agent/" + action,
            make(action),
            methods=["POST"],
            dependencies=deps,
            tags=["agents"],
            status_code=202,
        )
