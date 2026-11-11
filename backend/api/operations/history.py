"""VPS operation output and shared audit reads, without synthetic application IDs."""

from datetime import datetime, timezone
import json
from fastapi import Depends, Query, Request, HTTPException
from pydantic import AwareDatetime
from starlette.concurrency import run_in_threadpool
from platform_backend.modules.system import service as system_service
from platform_backend.modules.observability import service as observability_service
from platform_backend.modules.vps import service as state


def stamp(value):
    return (
        datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
    )


def install_history_routes(app, store, auth, proxy):
    @app.get(
        "/api/v1/operations/{id}/logs",
        dependencies=[Depends(auth)],
        tags=["vps-history"],
    )
    def operation_logs(
        id: str,
        stepId: str | None = None,
        cursor: int = Query(0, ge=0),
        limit: int = Query(65536, ge=1, le=1048576),
    ):
        return system_service.operation_logs(store, id, stepId, cursor, limit)

    @app.get("/api/v1/audit-events", dependencies=[Depends(auth)], tags=["vps-history"])
    async def audit_events(
        request: Request,
        targetType: str | None = None,
        targetId: str | None = None,
        action: str | None = None,
        actorUserId: str | None = None,
        actorKind: str | None = None,
        fromAt: AwareDatetime | None = None,
        toAt: AwareDatetime | None = None,
        limit: int = Query(50, ge=1, le=100),
        cursor: str | None = Query(None, max_length=2048),
    ):
        if targetType != "vps":
            raise HTTPException(422, "Only VPS audit history is implemented")
        rows, page = await run_in_threadpool(
            observability_service.vps_audit_page,
            store,
            targetId,
            action,
            actorKind,
            actorUserId,
            fromAt,
            toAt,
            cursor,
            limit,
        )
        values = {
            row["id"]: {
                "id": row["id"],
                "timestamp": stamp(row["created_at"]),
                "actor": {"kind": row["actor"], "userId": None},
                "action": row["action"],
                "target": {"type": "vps", "id": row["host_id"]},
                "projectId": None,
                "operationId": row["operation_id"],
                "outcome": "recorded",
                "requestId": None,
                "changes": [],
                "reason": None,
                "details": state.sanitize(json.loads(row["details"])),
            }
            for row in rows
        }
        return {
            "data": [{"type": "auditEvent", "id": key} for key in values],
            "entities": {"auditEvents": values},
            "page": page,
            "meta": {"mock": False},
        }
