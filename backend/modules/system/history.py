"""Operation output reads; VPS persistence/transport go through its public facades."""
from datetime import datetime, timezone
import json
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps import (
    repository as vps_repository,
    service as vps_service,
)


def stamp(value):
    return (
        datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
    )


def operation_logs(store, id: str, stepId=None, cursor=0, limit=65536):
    job = store.get_job(id)
    if not job:
        raise DomainError("not_found", "Operation not found")
    events = vps_repository.step_records(store, id, limit=1001)
    if stepId:
        selected = next(
            (row for row in events if row["id"] == stepId or row["step_key"] == stepId),
            None,
        )
        if selected is None:
            raise DomainError("not_found", "Operation step not found")
        events = [
            row
            for row in events
            if row["step_key"] == selected["step_key"]
            and row["attempt"] == selected["attempt"]
        ]
    if job["kind"] in (
        "vps.command",
        "vps.deploy",
        "vps.project-down",
        "vps.service-action",
        "vps.project-status",
    ):
        value = vps_service.agent_request(
            store,
            job["host_id"],
            "GET",
            f"/v1/commands/{id}/logs?cursor={cursor}&limit={limit}",
        )
        return {**value, "operationId": id, "source": "agent-command"}
    text = "".join(
        (
            json.dumps(
                {
                    "timestamp": stamp(row["created_at"]),
                    "step": row["step_key"],
                    "status": row["status"],
                    "attempt": row["attempt"],
                    "details": vps_service.sanitize(json.loads(row["details"])),
                },
                separators=(",", ":"),
            )
            + "\n"
            for row in events[:1000]
        )
    ).encode()
    truncated = len(events) > 1000 or len(text) > 1048576
    text = text[:1048576]
    if cursor > len(text):
        raise DomainError("invalid_input", "Cursor beyond available workflow output")
    data = text[cursor : cursor + limit]
    return {
        "operationId": id,
        "source": "workflow",
        "data": data.decode("utf-8", "replace"),
        "cursor": cursor,
        "nextCursor": cursor + len(data),
        "hasMore": cursor + len(data) < len(text),
        "truncated": truncated,
    }
