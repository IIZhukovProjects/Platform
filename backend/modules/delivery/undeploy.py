"""Fenced, resumable removal of an environment's running workload, never its data."""

import time

from platform_backend.common.errors import DomainError
from .contracts import ActiveEnvironment
from .management import fingerprint
from .repository import jobs


def require_admin(actor):
    if not actor.admin:
        raise DomainError("forbidden", "Only a platform administrator may undeploy an application")


def enqueue(service, actor, application, environment, expected_revision, deployment_id, key):
    require_admin(actor)
    app, env = service.environment(actor, application, environment, "application.deploy")
    actor.require("project.update", [app.projectId])
    intent = fingerprint([actor.user_id, app.id, env.id, "undeploy", key])
    with service.repository.transaction(write=True) as records:
        previous = records.by_key(intent)
        if previous:
            if previous["request"].get("deploymentId") != deployment_id:
                raise DomainError("conflict", "Idempotency-Key belongs to another deployment")
            return previous
        state = records.environment(env.id)
        from .suspension import require_running
        require_running(state)
        if state["operationId"] or state["needsAttention"]:
            raise DomainError("conflict", "Finish or resume the current environment operation")
        if state["revision"] != expected_revision:
            raise DomainError("revision_mismatch", "Environment changed; inspect it again")
        active = state.get("active")
        if not active or active["deploymentId"] != deployment_id:
            raise DomainError("revision_mismatch", "Active deployment changed; inspect it again")
        operation = records.queue(app.id, actor.user_id, "undeploy", {
            "deploymentId": deployment_id, "active": active,
        }, intent, env.id)
        state.update(operationId=operation["id"], sequence=state.get("sequence", 0) + 1)
        operation["sequence"] = state["sequence"]
        records.save(jobs, operation["id"], operation)
        records.save_environment(state)
        return operation


def resume(service, actor, application, identity):
    require_admin(actor)
    service.app(actor, application, "application.deploy")
    with service.repository.transaction(write=True) as records:
        operation = records.one(jobs, identity)
        if operation["applicationId"] != application or operation["kind"] != "undeploy":
            raise DomainError("not_found", "Undeployment not found")
        state = records.environment(operation["environmentId"])
        if state["operationId"] != identity or not state["needsAttention"] or operation["status"] != "needs_attention":
            raise DomainError("conflict", "Undeployment does not require resume")
        operation.update(status="queued", error=None, finishedAt=None)
        records.save(jobs, identity, operation, status="queued", lease=None, owner=None)
        state["needsAttention"] = False
        records.save_environment(state)
        return operation


def execute(rollout, actor, context):
    require_admin(actor)
    service = rollout.delivery
    operation = context.operation
    app, env = service.environment(actor, operation["applicationId"], operation["environmentId"], "application.deploy")
    actor.require("project.update", [app.projectId])
    active = ActiveEnvironment.model_validate(operation["request"]["active"])
    with service.repository.transaction() as records:
        state = records.environment(env.id)
        from .suspension import require_running
        require_running(state)
        already_deactivated = state.get("active") is None and any(
            step["name"] == "deactivate-environment" for step in operation["steps"])
        if state["operationId"] != operation["id"] or (not already_deactivated and
                (state.get("active") or {}).get("deploymentId") != active.deploymentId):
            raise DomainError("revision_mismatch", "Undeployment ownership or active version changed")
        original = records.one(jobs, active.deploymentId)
    if already_deactivated:
        operation.pop("attention", None)
        return {"undeployedDeploymentId": active.deploymentId, "dataRetained": True}
    # From the first externally visible change forward, failures require explicit resume.
    context.attention("Undeployment requires resume until all cleanup steps finish")
    if "ingressPoolIds" not in operation["request"]:
        operation["request"]["ingressPoolIds"] = rollout.routes.removal_pools(app, env)
        context.persist()
    with context.step("remove-public-routes"):
        rollout.routes.remove_public(app, env, context.check, pool_ids=operation["request"]["ingressPoolIds"])
    for endpoint in active.instances:
        with context.step("stop/" + endpoint.id):
            rollout.agents.call(operation, endpoint.id, endpoint.vpsId, "stop", {}, context.check, suffix="-undeploy")
    with context.step("remove-private-dns"):
        rollout.routes.dns(operation, env, None, context.check, "-undeploy")
    with context.step("stop-private-gateway"):
        rollout.agents.call(operation, rollout.routes.gateway_id(env), active.gateway.vpsId,
                            "stop", {}, context.check, suffix="-undeploy-gateway")
    with context.step("verify-runtime-removal") as result:
        identities = {}
        for endpoint in active.instances:
            identities.setdefault(endpoint.vpsId, []).append(endpoint.id)
        identities.setdefault(active.gateway.vpsId, []).append(rollout.routes.gateway_id(env))
        for host, ids in identities.items():
            observed = rollout.agents.observe(host, ids)
            if any(row.running or row.containerId is not None for row in observed.values()):
                raise DomainError("unavailable", "A removed application container is still present")
            result[host] = {identity: {"containerAbsent": True} for identity in ids}
    with context.step("revoke-runtime-credentials"):
        service.dependencies.revoke(app.id, original["steps"])
    with context.step("deactivate-environment"):
        with service.repository.transaction(write=True) as records:
            service.repository.check(records, operation["id"], context.owner)
            state = records.environment(env.id)
            from .suspension import require_running
            require_running(state)
            if state["operationId"] != operation["id"]:
                raise DomainError("conflict", "Undeployment lost environment ownership")
            state.update(active=None, revision=state["revision"] + 1, clientsNeedRefresh=False, pendingReservations={})
            records.save_environment(state)
    operation.pop("attention", None)
    return {"undeployedDeploymentId": active.deploymentId, "dataRetained": True, "finishedAt": time.time()}
