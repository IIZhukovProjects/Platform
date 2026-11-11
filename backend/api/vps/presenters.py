"""HTTP representations for VPS resources and operations; no route registration."""

import ipaddress
import json
import time
from datetime import datetime, timezone
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.repository import identifier


def stamp(value):
    return (
        datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
    )


class VpsPresenter:
    def __init__(self, database):
        self.database = database

    def operation(self, job):
        value = {}
        active = job["status"] == "running"
        terminal = job["status"] not in ("queued", "running")
        value.update(
            id=job["id"],
            kind=job["kind"],
            target={"type": "vps", "id": job["host_id"]},
            projectId=None,
            applicationId=None,
            environmentId=None,
            requestedByUserId=job.get("actor_user_id"),
            status=job["status"],
            queuedAt=stamp(job["created_at"]),
            startedAt=stamp(job["created_at"]) if job["fence"] else None,
            finishedAt=stamp(job["updated_at"]) if terminal else None,
            durationMs=int((job["updated_at"] - job["created_at"]) * 1000)
            if terminal
            else None,
            progress={
                "completedSteps": int(terminal),
                "totalSteps": 1,
                "currentStepId": job["id"] if active else None,
            },
            steps=[],
            attempt=job["fence"],
            maxAttempts=3,
            nextAttemptAt=None,
            parentOperationId=None,
            retryOfOperationId=None,
            cancellation={"requestedAt": None, "safePointAvailable": False},
            result=json.loads(job["result"]),
            revision=job["fence"] + 1,
            allowedActions=["operation.read"],
            error=None
            if not job["error"]
            else {
                "code": job["error"],
                "message": "Operation did not complete successfully; inspect agent receipt",
                "retryable": job["status"] == "needs_attention",
                "details": {},
            },
        )
        from platform_backend.modules.vps.service import operation_steps

        value["steps"] = operation_steps(self.database, job["id"])
        if terminal:
            for step in value["steps"]:
                if step["status"] == "running":
                    step.update(
                        status="needs_attention",
                        finishedAt=stamp(job["updated_at"]),
                        error={
                            "code": "WORKFLOW_INTERRUPTED",
                            "message": "Step did not report completion before workflow ended",
                            "retryable": False,
                            "details": {},
                        },
                    )
        if value["steps"]:
            current = [v for v in value["steps"] if v["status"] == "running"]
            value["progress"] = {
                "completedSteps": sum(
                    (v["status"] not in ("queued", "running") for v in value["steps"])
                ),
                "totalSteps": len(value["steps"]),
                "currentStepId": current[-1]["id"] if active and current else None,
            }
        if job["status"] == "queued" and job["lease_until"] > time.time():
            value["nextAttemptAt"] = stamp(job["lease_until"])
        if value["error"]:
            value["error"]["retryable"] = job["status"] == "queued"
        cancellable = active and job["kind"] in (
            "vps.command",
            "vps.project-down",
            "vps.service-action",
        )
        value["cancellation"]["safePointAvailable"] = cancellable
        if job["status"] == "queued" or cancellable:
            value["allowedActions"].append("operation.cancel")
        return value

    def vps(self, row, principal=None):
        public = json.loads(row["public"])
        obs = json.loads(row["observation"])
        observed = obs.get("observedAt")
        fresh = bool(observed and time.time() - observed < 60)
        value = {"ssh": {}}
        value.update(
            id=row["id"],
            name=row["name"],
            availability="reachable" if fresh else "unknown",
            preparationState={
                "ready": "ready",
                "failed": "failed",
                "detached": "unprepared",
            }.get(row["status"], "preparing"),
            region=public.get("region"),
            usage=None,
            capacity=None,
            os=None,
            runtime=None,
            uptimeSeconds=None,
            runningInstanceCount=obs.get("docker", {}).get("runningCount"),
            providerIntegrationId=None,
            providerName="Imported",
            providerServerId=None,
            lastSeenAt=stamp(observed) if observed else None,
            createdAt=public.get("createdAt", stamp(row["updated_at"])),
            updatedAt=stamp(row["updated_at"]),
            labels=public.get("labels", {}),
            maintenance=public.get("maintenance", False),
            schedulingEnabled=public.get("schedulingEnabled", row["status"] == "ready")
            and row["status"] == "ready",
            lastOperationId=None,
            revision=public.get("revision", 1),
            allowedActions=["vps.read"],
        )
        from platform_backend.modules.vps.service import ensure_agent

        agent_record = ensure_agent(self.database, row["id"])
        active_credential = (
            agent_record["status"] != "revoked"
            and agent_record["desired_status"] != "revoked"
        )
        if row["status"] != "detached":
            value["allowedActions"].append("vps.update")
            if active_credential and row["status"] in ("ready", "failed"):
                value["allowedActions"].append("vps.prepare")
            if (
                active_credential
                and row["status"] == "ready"
                and public.get("agentUrl")
            ):
                value["allowedActions"].append("vps.command")
                from platform_backend.modules.vps.repository import latest_config

                configured = latest_config(self.database, row["id"])
                terminal_enabled = configured is None or self.database.decrypt(
                    configured["encrypted_spec"]
                ).get("agent", {}).get("terminalEnabled", False)
                if terminal_enabled:
                    value["allowedActions"].append("terminal.create")

        try:
            ip = ipaddress.ip_address(public["sshHost"])
        except ValueError:
            ip = None
        value["addresses"] = {
            "publicIpv4": str(ip) if ip and ip.version == 4 else None,
            "publicIpv6": str(ip) if ip and ip.version == 6 else None,
            "privateIpv4": row["mesh_ip"],
        }
        value["ssh"].update(
            host=public["sshHost"],
            port=public["sshPort"],
            username=public["sshUser"],
            credentialRef=None,
            hostKeyFingerprint=public.get("hostKeyFingerprint"),
            hostKeyState="verified" if public.get("hostKeyFingerprint") else "unknown",
        )
        value["observation"] = {
            "observedAt": stamp(observed) if observed else None,
            "freshness": "fresh" if fresh else "stale" if observed else "unknown",
            "staleAfterSeconds": 60,
            "source": "agent",
        }
        if obs:
            distribution = obs.get("distribution") or {}
            value["os"] = {
                "name": distribution.get("name") or obs.get("os", "unknown"),
                "version": distribution.get("versionId")
                or obs.get("osVersion", "unknown"),
                "architecture": obs.get("architecture", "unknown"),
            }
            if obs.get("runtime"):
                value["runtime"] = {
                    key: obs["runtime"].get(key)
                    for key in ("dockerVersion", "composeVersion")
                }
            cpu, mem, disk = (
                obs.get("cpu", {}),
                obs.get("memory", {}),
                obs.get("disk", {}),
            )
            if all(
                (
                    cpu.get("cores") is not None,
                    mem.get("totalBytes") is not None,
                    disk.get("totalBytes") is not None,
                )
            ):
                value["capacity"] = {
                    "cpuCores": cpu["cores"],
                    "memoryBytes": mem["totalBytes"],
                    "diskBytes": disk["totalBytes"],
                }
            if observed and all(
                (
                    cpu.get("usageRatio") is not None,
                    mem.get("usedBytes") is not None,
                    disk.get("usedBytes") is not None,
                )
            ):
                value["usage"] = {
                    "cpuRatio": cpu["usageRatio"],
                    "memoryUsedBytes": mem["usedBytes"],
                    "diskUsedBytes": disk["usedBytes"],
                    "observedAt": stamp(observed),
                }
            if obs.get("bootedAt") and observed:
                value["uptimeSeconds"] = max(0, int(observed - obs["bootedAt"]))
        value["lastOperationId"] = repository.last_control_operation_id(
            self.database, row["id"]
        )
        if principal is not None:
            projects = repository.host_project_ids(self.database, row["id"])
            value["allowedActions"] = [
                action
                for action in value["allowedActions"]
                if principal.allows(action, projects)
            ]
        return value

    def envelope(self, kind, values, single=False):
        refs = [
            {"type": "vps" if kind == "vps" else "operation", "id": v["id"]}
            for v in values
        ]
        return {
            "data": refs[0] if single else refs,
            "entities": {kind: {v["id"]: v for v in values}},
            "meta": {
                "mock": False,
                "requestId": identifier("req"),
                "generatedAt": stamp(time.time()),
            },
        }
