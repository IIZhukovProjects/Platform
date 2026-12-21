"""Resumable application pause with immutable runtime and verified data backups."""

import json
import time
from copy import deepcopy

from sqlalchemy import Column, String, select

from platform_backend.common.errors import DomainError

from .contracts import ActiveEnvironment, Manifest, TargetSettings
from .management import fingerprint
from .repository import identifier, jobs, releases, table
from .undeploy import require_admin

suspension_plans = table(
    "suspension_plans", Column("application", String, nullable=False, index=True)
)


def require_running(state):
    if state.get("suspended"):
        raise DomainError(
            "conflict", "Resume the suspended environment before changing delivery"
        )


def authorize(service, actor, application, environment):
    require_admin(actor)
    app, env = service.environment(
        actor, application, environment, "application.deploy"
    )
    actor.require("project.update", [app.projectId])
    return app, env


def baseline(state):
    return fingerprint(
        [
            state["revision"],
            state["configurationRevision"],
            state["configuration"],
            state["active"],
        ]
    )


def inspect_bindings(service, actor, app, env, state, active, release):
    manifest = Manifest.model_validate(release["manifest"])
    services = {row.component: row.serviceId for row in active.instances}
    config = TargetSettings.model_validate(
        {
            **state["configuration"],
            "placementMode": "manual",
            "hosts": sorted({row.vpsId for row in active.instances}),
        }
    )
    declared = manifest.environments[env.kind]
    capacity, versions = service.dependencies.inspect(
        actor, app, env, manifest, declared, config, services, existing_only=True
    )
    return manifest, declared, config, services, capacity, versions


def plan(service, actor, application, environment, expected_revision):
    app, env = authorize(service, actor, application, environment)
    with service.repository.transaction() as records:
        state = records.environment(env.id)
        require_running(state)
        if state["revision"] != expected_revision:
            raise DomainError(
                "revision_mismatch", "Environment changed; inspect it again"
            )
        if state["operationId"] or state["needsAttention"] or not state["active"]:
            raise DomainError("conflict", "An idle active environment is required")
        state = deepcopy(state)
        active = ActiveEnvironment.model_validate(state["active"])
        release = records.one(releases, active.releaseId)
        original = records.one(jobs, active.deploymentId)
        active_revision = active.configurationRevision
        if active_revision is None:
            original_plan_id = original.get("request", {}).get("planId")
            if not original_plan_id:
                raise DomainError(
                    "conflict", "Active configuration proof is unavailable"
                )
            from .repository import plans

            original_plan = records.one(plans, original_plan_id)
            if (original_plan["applicationId"], original_plan["environmentId"]) != (
                app.id,
                env.id,
            ):
                raise DomainError("conflict", "Active deployment plan scope differs")
            active_revision = original_plan["configurationRevision"]
            if original_plan.get("kind") == "relocate" and (
                original_plan.get("targetHosts") != original_plan.get("originalHosts")
                or original_plan.get("originalPlacementMode", "manual") != "manual"
            ):
                active_revision += 1
        if active_revision != state["configurationRevision"]:
            raise DomainError(
                "conflict", "Deploy configuration changes before suspending"
            )
        service.dependencies.relocation_guard(
            app, env, sorted({p.vpsId for p in active.instances}), records.connection
        )
    manifest, _, config, _, _, versions = inspect_bindings(
        service, actor, app, env, state, active, release
    )
    resolved_resources = sorted(
        {
            value[0]
            for key, value in versions.items()
            if key.startswith("existing-data:")
        }
    )
    recorded_resources = original.get("dependencies", {}).get("resources", [])
    if recorded_resources and set(recorded_resources) != set(resolved_resources):
        raise DomainError(
            "conflict", "Current resources differ from the active deployment receipt"
        )
    data = service.dependencies.suspension.inspect(
        actor,
        app,
        env,
        manifest,
        config,
        resource_ids=resolved_resources,
    )
    data["resourceIds"] = resolved_resources
    value = dict(
        id=identifier("suspension_plan"),
        applicationId=app.id,
        environmentId=env.id,
        requestedBy=actor.user_id,
        baseRevision=state["revision"],
        baseline=baseline(state),
        configuration=state["configuration"],
        configurationRevision=state["configurationRevision"],
        active=active.model_dump(),
        releaseId=active.releaseId,
        commitSha=release["commitSha"],
        versions=versions,
        data=data,
        clusters=data["clusters"],
        warnings=[
            "Local volumes and stopped containers remain on their VPS; disk is not reclaimed",
            "Shared data services remain running",
        ],
        expiresAt=time.time() + 600,
    )
    with service.repository.transaction(write=True) as records:
        current = records.environment(env.id)
        if (
            baseline(current) != value["baseline"]
            or current["operationId"]
            or current.get("suspended")
        ):
            raise DomainError(
                "revision_mismatch", "Environment changed during planning"
            )
        records.add(suspension_plans, value["id"], value, application=app.id)
    return value


def suspend(service, actor, application, environment, plan_id, key):
    app, env = authorize(service, actor, application, environment)
    idem = fingerprint([actor.user_id, app.id, env.id, "suspend", key])
    with service.repository.transaction(write=True) as records:
        existing = records.by_key(idem)
        if existing:
            if existing["request"]["planId"] != plan_id:
                raise DomainError(
                    "conflict", "Idempotency-Key belongs to another suspension plan"
                )
            return existing
        return queue_suspension(records, actor, app, env, plan_id, idem)


def queue_suspension(records, actor, app, env, plan_id, idem):
    candidate = records.one(suspension_plans, plan_id)
    if (candidate["applicationId"], candidate["environmentId"]) != (app.id, env.id):
        raise DomainError("not_found", "Suspension plan not found in environment")
    if candidate["requestedBy"] != actor.user_id:
        raise DomainError("forbidden", "Suspension plan belongs to another actor")
    state = records.environment(env.id)
    require_running(state)
    if (
        state["operationId"]
        or state["needsAttention"]
        or baseline(state) != candidate["baseline"]
        or candidate["expiresAt"] < time.time()
    ):
        raise DomainError("revision_mismatch", "Suspension plan is stale")
    operation = records.queue(
        app.id, actor.user_id, "suspend", {"planId": plan_id}, idem, env.id
    )
    snapshot = deepcopy(candidate)
    snapshot.update(id=operation["id"], createdAt=time.time(), phase="suspending")
    snapshot["data"]["suspensionId"] = operation["id"]
    state.update(
        suspended=snapshot,
        operationId=operation["id"],
        sequence=state.get("sequence", 0) + 1,
    )
    operation["sequence"] = state["sequence"]
    records.save(jobs, operation["id"], operation)
    records.save_environment(state)
    return operation


def resume(
    service, actor, application, environment, expected_revision, suspension_id, key
):
    app, env = authorize(service, actor, application, environment)
    idem = fingerprint([actor.user_id, app.id, env.id, "resume", key])
    with service.repository.transaction(write=True) as records:
        existing = records.by_key(idem)
        if existing:
            if existing["request"]["suspensionId"] != suspension_id:
                raise DomainError(
                    "conflict", "Idempotency-Key belongs to another suspension"
                )
            return existing
        return queue_resumption(
            records, actor, app, env, expected_revision, suspension_id, idem
        )


def queue_resumption(records, actor, app, env, expected_revision, suspension_id, idem):
    state = records.environment(env.id)
    snapshot = state.get("suspended")
    if state["revision"] != expected_revision:
        raise DomainError("revision_mismatch", "Environment changed; inspect it again")
    if (
        not snapshot
        or snapshot["id"] != suspension_id
        or snapshot["phase"] != "suspended"
        or state["active"]
        or state["operationId"]
        or state["needsAttention"]
    ):
        raise DomainError("conflict", "A fully suspended idle environment is required")
    operation = records.queue(
        app.id,
        actor.user_id,
        "resume",
        {"suspensionId": suspension_id},
        idem,
        env.id,
    )
    snapshot["phase"] = "resuming"
    state.update(operationId=operation["id"], sequence=state.get("sequence", 0) + 1)
    operation["sequence"] = state["sequence"]
    records.save(jobs, operation["id"], operation)
    records.save_environment(state)
    return operation


def retry(service, actor, application, identity):
    require_admin(actor)
    service.app(actor, application, "application.deploy")
    with service.repository.transaction(write=True) as records:
        operation = records.one(jobs, identity)
        if operation["applicationId"] != application or operation["kind"] not in {
            "suspend",
            "resume",
        }:
            raise DomainError("not_found", "Suspension operation not found")
        state = records.environment(operation["environmentId"])
        if (
            state["operationId"] != identity
            or not state["needsAttention"]
            or operation["status"] != "needs_attention"
        ):
            raise DomainError("conflict", "Operation does not require retry")
        operation.update(status="queued", error=None, finishedAt=None)
        records.save(jobs, identity, operation, status="queued", lease=None, owner=None)
        state["needsAttention"] = False
        records.save_environment(state)
        return operation


def update_snapshot(context, **changes):
    with context.service.repository.transaction(write=True) as records:
        context.service.repository.check(
            records, context.operation["id"], context.owner
        )
        state = records.environment(context.operation["environmentId"])
        if state["operationId"] != context.operation["id"] or not state.get(
            "suspended"
        ):
            raise DomainError("conflict", "Suspension ownership changed")
        state["suspended"].update(changes)
        records.save_environment(state)
        return deepcopy(state["suspended"])


def agent_call(rollout, context, identity, host, action, payload, suffix):
    from platform_backend.infrastructure.data.agent import TerminalAgentTaskFailed

    attempts = context.operation["request"].setdefault("agentAttempts", {})
    slot = action + "/" + identity + suffix
    attempt = attempts.get(slot, 0)
    try:
        return rollout.agents.call(
            context.operation,
            identity,
            host,
            action,
            payload,
            context.check,
            suffix=suffix + "-attempt-" + str(attempt),
        )
    except TerminalAgentTaskFailed:
        attempts[slot] = attempt + 1
        context.persist()
        raise


def route_action(context, key, callback):
    from platform_backend.infrastructure.data.agent import TerminalAgentTaskFailed

    attempts = context.operation["request"].setdefault("routeAttempts", {})
    attempt = attempts.get(key, 0)
    try:
        return callback("-" + key + "-attempt-" + str(attempt))
    except TerminalAgentTaskFailed:
        attempts[key] = attempt + 1
        context.persist()
        raise


def execute(rollout, actor, context):
    service, operation = rollout.delivery, context.operation
    app, env = authorize(
        service, actor, operation["applicationId"], operation["environmentId"]
    )
    with service.repository.transaction() as records:
        state = records.environment(env.id)
        completed = state.get("lifecycleCompletion") or {}
        if completed.get("operationId") == operation["id"]:
            operation.pop("attention", None)
            return completed["result"]
        snapshot = deepcopy(state.get("suspended"))
        if state["operationId"] != operation["id"] or not snapshot:
            raise DomainError("conflict", "Suspension ownership changed")
        release = records.one(releases, snapshot["releaseId"])
        if (
            state["configurationRevision"] != snapshot["configurationRevision"]
            or state["configuration"] != snapshot["configuration"]
        ):
            raise DomainError(
                "revision_mismatch", "Saved delivery configuration changed"
            )
    active = ActiveEnvironment.model_validate(snapshot["active"])
    data = service.dependencies.suspension
    final_result = dict(
        releaseId=active.releaseId,
        suspensionId=snapshot["id"],
        dataRetained=True,
        imagesRetained=True,
    )
    if operation["kind"] == "suspend":
        # Revalidate ownership and backup destinations before the first external effect.
        manifest = Manifest.model_validate(release["manifest"])
        if "proofs" not in snapshot:
            current_data = data.inspect(
                actor,
                app,
                env,
                manifest,
                TargetSettings.model_validate(snapshot["configuration"]),
                resource_ids=snapshot["data"].get("resourceIds", ()),
            )
            expected = {
                c["id"]: (
                    c["stop"],
                    c["ownership"],
                    c["backupTargetIds"] if c["stop"] else [],
                )
                for c in snapshot["data"]["clusters"]
            }
            current = {
                c["id"]: (
                    c["stop"],
                    c["ownership"],
                    c["backupTargetIds"] if c["stop"] else [],
                )
                for c in current_data["clusters"]
            }
            if expected != current:
                raise DomainError(
                    "revision_mismatch",
                    "Data ownership or S3 destination changed; create a new suspension plan",
                )
        if "proofs" not in snapshot:
            with context.step("verify-retained-images"):
                observed = rollout.agents.relocation_proofs(active.instances)
                proofs = {}
                for endpoint in active.instances:
                    row = observed[endpoint.id]
                    if (
                        not row.running
                        or not row.containerId
                        or not row.relocation
                        or not row.relocation.safe
                        or row.relocation.imageReference != endpoint.image.reference
                    ):
                        raise DomainError(
                            "conflict",
                            "Runtime differs from the saved immutable deployment",
                        )
                    proofs[endpoint.id] = dict(
                        expectedContainerId=row.containerId,
                        expectedImageId=row.relocation.imageId,
                    )
                snapshot = update_snapshot(context, proofs=proofs)
        context.attention("Suspension requires retry until all steps finish")
        with context.step("pause-public-ingress"):
            pools = rollout.routes.removal_pools(app, env)
            if "ingressPools" not in snapshot:
                snapshot = update_snapshot(context, ingressPools=pools)
            rollout.routes.remove_public(
                app, env, context.check, pool_ids=snapshot["ingressPools"]
            )
        for endpoint in reversed(active.instances):
            with context.step("pause/" + endpoint.id):
                agent_call(
                    rollout,
                    context,
                    endpoint.id,
                    endpoint.vpsId,
                    "stop",
                    {"retain": True, **snapshot["proofs"][endpoint.id]},
                    "-suspend",
                )
        with context.step("verify-paused-workloads"):
            for host in sorted({p.vpsId for p in active.instances}):
                rows = rollout.agents.observe(
                    host, [p.id for p in active.instances if p.vpsId == host]
                )
                if any(
                    row.running
                    or row.containerId
                    != snapshot["proofs"][identity]["expectedContainerId"]
                    for identity, row in rows.items()
                ):
                    raise DomainError(
                        "conflict", "Workloads are not retained and stopped"
                    )
        with context.step("backup-data-to-s3"):
            evidence = data.backup(actor, snapshot["data"], context)
            snapshot = update_snapshot(
                context,
                dataBackups=evidence["dataBackups"],
                dataJobs=evidence["dataJobs"],
            )
        with context.step("pause-exclusive-data"):
            data.stop(actor, snapshot["data"], context)
        with context.step("pause-private-gateway"):
            agent_call(
                rollout,
                context,
                rollout.routes.gateway_id(env),
                active.gateway.vpsId,
                "stop",
                {"retain": True},
                "-suspend",
            )
            route_action(
                context,
                "suspend-dns",
                lambda suffix: rollout.routes.dns(
                    operation, env, None, context.check, suffix
                ),
            )
        with service.repository.transaction(write=True) as records:
            service.repository.check(records, operation["id"], context.owner)
            state = records.environment(env.id)
            state["suspended"].update(
                phase="suspended",
                dataJobs=deepcopy(operation["request"].get("dataJobs", {})),
            )
            state["lifecycleCompletion"] = dict(
                operationId=operation["id"], result=final_result
            )
            state.update(
                active=None,
                revision=state["revision"] + 1,
                clientsNeedRefresh=False,
                pendingReservations={},
            )
            records.save_environment(state)
    else:
        context.attention("Restoration requires retry until all steps finish")
        with context.step("start-preserved-data"):
            data.start(
                actor,
                {
                    **snapshot["data"],
                    "dataJobs": snapshot.get("dataJobs", {}),
                    "dataBackups": snapshot.get("dataBackups", {}),
                },
                context,
            )
        manifest, declared, config, services, _, versions = inspect_bindings(
            service, actor, app, env, state, active, release
        )
        for key, value in snapshot["versions"].items():
            if (
                key.startswith("secret:")
                or key in {"network", "observability"}
                or key.startswith("egress:")
            ):
                if fingerprint(value) != fingerprint(versions.get(key)):
                    raise DomainError(
                        "conflict", "Runtime binding changed while suspended: " + key
                    )
        from .planning import ZERO, add, amount, fits, workload_resources

        demand = {}
        for endpoint in active.instances:
            request = endpoint.resources or workload_resources(
                manifest.components[endpoint.component],
                declared.workloads[endpoint.component],
            )
            demand[endpoint.vpsId] = add(
                demand.get(endpoint.vpsId, ZERO), amount(request)
            )
        with service.repository.transaction(write=True) as records:
            service.repository.check(records, operation["id"], context.owner)
            current = records.environment(env.id)
            if not current.get("pendingReservations"):
                hosts = sorted({p.vpsId for p in active.instances})
                guard = service.dependencies.relocation_guard(
                    app, env, hosts, records.connection
                )
                capacity, _ = service.reserved_capacity(
                    records, guard["capacity"], env.id, None
                )
                if {host.id for host in capacity} != set(hosts) or any(
                    not fits(
                        demand.get(host.id, ZERO), (host.cpu, host.memory, host.disk)
                    )
                    for host in capacity
                ):
                    raise DomainError(
                        "conflict", "Saved VPS do not have sufficient current capacity"
                    )
                current["pendingReservations"] = {
                    host: dict(cpu=v[0], memory=v[1], disk=v[2])
                    for host, v in demand.items()
                }
                records.save_environment(current)
        restored = []
        for endpoint in active.instances:
            with context.step("resume/" + endpoint.id):
                result = agent_call(
                    rollout,
                    context,
                    endpoint.id,
                    endpoint.vpsId,
                    "restore",
                    {
                        "port": endpoint.containerPort
                        or manifest.components[endpoint.component].httpPort,
                        **snapshot["proofs"][endpoint.id],
                    },
                    "-resume",
                )
                if result["ip"] != endpoint.ip or result["port"] != endpoint.port:
                    raise DomainError(
                        "conflict",
                        "Retained publication changed; inspect before restoring routes",
                    )
                rollout.agents.ready(
                    f"http://{endpoint.ip}:{endpoint.port}{manifest.components[endpoint.component].readiness}",
                    context.check,
                )
                restored.append(endpoint)
        with context.step("resume-private-gateway") as result:
            gateway = route_action(
                context,
                "resume-gateway",
                lambda suffix: rollout.routes.gateway(
                    operation,
                    env,
                    active.gateway.vpsId,
                    restored,
                    context.check,
                    suffix,
                ),
            )
            if (gateway.vpsId, gateway.ip) != (active.gateway.vpsId, active.gateway.ip):
                raise DomainError("conflict", "Private gateway host or address changed")
            for key, component in manifest.components.items():
                rollout.agents.ready(
                    f"http://{gateway.ip}:{gateway.port}/{key}{component.readiness}",
                    context.check,
                )
            route_action(
                context,
                "resume-dns",
                lambda suffix: rollout.routes.dns(
                    operation, env, gateway, context.check, suffix
                ),
            )
            result["port"] = gateway.port
            if gateway.port != active.gateway.port:
                result["previousPort"] = active.gateway.port
        with context.step("resume-public-ingress"):
            if config.ingressPoolId:
                edge = rollout.routes.traffic.repository.one(config.ingressPoolId)
                try:
                    applied = rollout.routes.apply_public(
                        edge,
                        rollout.routes.candidate(
                            edge, app, env, config, declared, services, restored
                        ),
                        context.check,
                    )
                    rollout.routes.probe_public(
                        applied, config, declared, context.check
                    )
                except Exception:
                    rollout.routes.remove_public(
                        app, env, context.check, pool_ids=[edge.id]
                    )
                    raise
        with service.repository.transaction(write=True) as records:
            service.repository.check(records, operation["id"], context.owner)
            state = records.environment(env.id)
            state["lifecycleCompletion"] = dict(
                operationId=operation["id"], result=final_result
            )
            state.update(
                active=active.model_copy(update={"gateway": gateway}).model_dump(),
                suspended=None,
                revision=state["revision"] + 1,
                clientsNeedRefresh=gateway.port != active.gateway.port
                and any(component.clients for component in manifest.components.values()),
            )
            records.save_environment(state)
    operation.pop("attention", None)
    return dict(
        releaseId=active.releaseId,
        suspensionId=snapshot["id"],
        dataRetained=True,
        imagesRetained=True,
    )


def data_referenced(connection, kind, identity, *, exclusive=False):
    from .repository import environments

    for payload in connection.scalars(select(environments.c.payload)):
        snapshot = json.loads(payload).get("suspended")
        if not snapshot:
            continue
        data = snapshot.get("data", {})
        if kind == "clusters" and any(
            c["id"] == identity and (not exclusive or c["stop"])
            for c in data.get("clusters", [])
        ):
            return True
        if kind == "resources" and identity in data.get("resourceIds", []):
            return True
        if kind == "connections":
            for key, value in snapshot.get("versions", {}).items():
                if key.startswith("existing-data:") and any(
                    isinstance(item, dict) and item.get("id") == identity
                    for item in value[2:]
                ):
                    return True
    return False


def require_mutable_data(connection, kind, identity, *, exclusive=False):
    if data_referenced(connection, kind, identity, exclusive=exclusive):
        raise DomainError(
            "conflict",
            "Data is retained by a suspended application; resume it before changing bindings or lifecycle",
        )


def abort_preflight(context):
    """A failed read-only preflight must not leave a running app stuck in suspension."""
    with context.service.repository.transaction(write=True) as records:
        context.service.repository.check(
            records, context.operation["id"], context.owner
        )
        state = records.environment(context.operation["environmentId"])
        snapshot = state.get("suspended")
        if (
            state["operationId"] == context.operation["id"]
            and snapshot
            and snapshot["id"] == context.operation["id"]
        ):
            state.update(suspended=None, revision=state["revision"] + 1)
            records.save_environment(state)
