"""Submit only the exact fenced inspection recorded in a live recovery hold."""

import json
from time import monotonic, sleep

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.modules.observability import recovery_staging as staging
from platform_backend.modules.vps.service import authorize_queued_command

POLL_SECONDS = 25


def current_plan(store, job, request):
    with store.engine.connect() as connection:
        hold = staging.current_hold(connection, request["zoneId"])
        if (
            hold is None
            or hold.id != request["holdId"]
            or hold.primaryVpsId != job["host_id"]
            or hold.inspectWitness is None
            or hold.inspectWitness.operationId != job["id"]
        ):
            raise DomainError(
                "conflict", "No active hold authorizes this native inspection"
            )
        scope = frozenset((hold.primaryVpsId, hold.recovery.vpsId))
        if getattr(store.config, "observability_reconcile_vps_ids", None) != scope:
            raise DomainError(
                "conflict", "Native inspection requires the exact two-site worker scope"
            )
        return hold, scope, staging.inspect_plan(connection, request["zoneId"], hold)


def inspect_recovery_fence(store, job):
    request = json.loads(job["input"])
    _, scope, witness = current_plan(store, job, request)
    authorize_queued_command(store, job)
    with staging.witness_connection(store, witness, checkpoint=checkpoint) as native:
        path = "/v1/data/tasks/" + witness.task
        receipt = native("GET", path, allow_missing=True)
        if receipt is None:
            authorize_queued_command(store, job)
            hold, _, plan = current_plan(store, job, request)
            if hold.inspectWitness.lookupOnly:
                raise DomainError(
                    "unavailable", "The previously verified native receipt disappeared"
                )
            staging.require_fresh_inspection(hold)
            if plan != witness:
                raise DomainError(
                    "conflict", "The held inspection changed before submission"
                )
            with store.engine.connect() as connection:
                proof = staging.recovery_witness_plan(
                    connection,
                    request["zoneId"],
                    hold,
                    hold.inspectWitness.request.recoveryHostProofs,
                )
            staging.verify_native_witnesses(store, proof, checkpoint=checkpoint)
            hold, _, plan = current_plan(store, job, request)
            with store.engine.connect() as connection:
                current = staging.recovery_witness_plan(
                    connection,
                    request["zoneId"],
                    hold,
                    hold.inspectWitness.request.recoveryHostProofs,
                )
            if plan != witness or current != proof or hold.inspectWitness.lookupOnly:
                raise DomainError(
                    "conflict", "The held inspection changed before submission"
                )
            staging.require_fresh_inspection(hold)
            authorize_queued_command(store, job)
            # The deterministic ID and exact payload are unchanged across
            # claims. Native deduplication covers a lost submission response.
            receipt = native(
                "POST",
                "/v1/data/tasks",
                payload={
                    "taskId": witness.task,
                    "instanceId": witness.instance,
                    "fence": witness.fence,
                    "action": "inspect",
                    "payload": "{}",
                },
            )
        deadline = monotonic() + POLL_SECONDS
        while (
            isinstance(receipt, dict)
            and receipt.get("taskId") == witness.task
            and receipt.get("status") in ("queued", "running")
            and monotonic() < deadline
        ):
            sleep(min(1, max(0, deadline - monotonic())))
            receipt = native("GET", path)
    if not isinstance(receipt, dict) or receipt.get("taskId") != witness.task:
        raise DomainError(
            "unavailable", "The native inspection returned no matching receipt"
        )
    if receipt.get("status") in ("queued", "running"):
        raise DomainError("unavailable", "The native inspection is still pending")
    if receipt.get("status") != "succeeded" or not staging.inspect_receipt_ready(
        receipt
    ):
        raise DomainError(
            "conflict", "The native inspection did not verify both monitoring services"
        )
    return {
        "nativeTaskId": witness.task,
        "plannedFence": witness.fence,
        "receiptStatus": "succeeded",
        "workerScope": sorted(scope),
    }
