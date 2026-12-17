"""Execute a confirmed release with a recorded cutover and compensating operations."""

import hashlib
import logging
import time

from platform_backend.common.errors import DomainError

from .contracts import ActiveEnvironment, Endpoint, Manifest, Plan
from .planning import workload_resources
from .repository import jobs, plans, releases

logger = logging.getLogger(__name__)


class Rollout:
    def __init__(self, delivery, agents, routes):
        self.delivery, self.agents, self.routes = delivery, agents, routes

    def execute(self, actor, context):
        operation = context.operation
        service = self.delivery
        app, env = service.environment(
            actor,
            operation["applicationId"],
            operation["environmentId"],
            "application.deploy",
        )
        with service.repository.transaction() as records:
            plan = Plan.model_validate(
                records.one(plans, operation["request"]["planId"])
            )
        prepared = (service.prepare_relocation(actor, app, env, plan.releaseId, plan.targetHosts)
            if plan.kind == "relocate" else None)
        with service.repository.transaction() as records:
            release = records.one(releases, plan.releaseId)
            state = records.environment(env.id)
            manifest, declared, config, previous, services, _capacities, signature = (
                service.context(actor, records, app, env, release, state,
                    target_hosts=plan.targetHosts, prepared=prepared, auto_hosts=plan.autoHosts)
            )
            if signature != plan.fingerprint or state["operationId"] != operation["id"]:
                raise DomainError(
                    "revision_mismatch", "Confirmed deployment inputs have changed"
                )
            if plan.kind == "relocate" or plan.autoHosts is not None:
                from .relocation import require_capacity
                if plan.kind == "relocate" and operation["kind"] != "relocate":
                    raise DomainError("conflict", "Relocation operation kind changed")
                require_capacity(plan, _capacities)
            previous_operation = (
                records.one(jobs, previous.deploymentId) if previous else None
            )
            previous_manifest = (
                Manifest.model_validate(
                    records.one(releases, previous.releaseId)["manifest"]
                )
                if previous
                else None
            )
        dependencies = service.dependencies
        if plan.kind == "relocate":
            from .relocation import validate_proofs
            validate_proofs(previous.instances, dependencies.relocation_proofs(previous.instances), plan.sourceProofs)
        old = (
            {endpoint.id: endpoint for endpoint in previous.instances}
            if previous
            else {}
        )
        gateway_host = plan.gatewayTargetVpsId or (previous.gateway.vpsId if previous else plan.placement[0].vpsId)
        if plan.gatewayTargetVpsId:
            from .relocation import validate_gateway_proof
            validate_gateway_proof(previous.gateway,
                dependencies.gateway_relocation_proof(env, previous), plan.gatewaySourceProof)
        gateway = previous.gateway if previous else None
        edge_before = None
        if config.ingressPoolId:
            edge_before = self.routes.traffic.repository.one(config.ingressPoolId)
        try:
            with context.step("verify-agent-capabilities"):
                self.agents.verify(
                    {p.vpsId for p in plan.placement}
                    | {e.vpsId for e in old.values()}
                    | {gateway_host},
                    rolling=bool(previous),
                )
            with context.step(
                "prepare-rollout", gatewayHost=gateway_host, poolId=config.ingressPoolId
            ) as result:
                if edge_before:
                    result["publicSpec"] = edge_before.spec.model_dump()
            if plan.gatewayTargetVpsId:
                with context.step("private-gateway/migrate"):
                    gateway = self.routes.gateway(operation, env, gateway_host,
                        previous.instances, context.check, "-migrate", publication_port=previous.gateway.port)
                    if gateway.port != previous.gateway.port:
                        raise DomainError("conflict", "Destination gateway did not preserve its publication")
                    self.routes.dns(operation, env, gateway, context.check, "-migrate")
            if not gateway:
                with context.step("private-gateway/prepare") as result:
                    gateway = self.routes.gateway(
                        operation, env, gateway_host, [], context.check, "-prepare"
                    )
                    result.update(gateway.model_dump())
                    self.routes.dns(operation, env, gateway, context.check, "-prepare")
            urls = self.routes.client_urls(env, gateway, manifest)
            runtime, selected = {}, {}
            for key, component in manifest.components.items():
                runtime[key], selected[key] = dependencies.environment(
                    actor,
                    app,
                    env,
                    manifest,
                    declared,
                    config,
                    component,
                    services[key],
                    urls,
                    context.step,
                    context.check,
                    context.use,
                    **({"provision": False} if plan.kind == "relocate" else {}),
                )
            for key, component in manifest.components.items():
                if operation["kind"] not in {"rollback", "relocate"}:
                    self.migrate(
                        context, key, component, selected[key], plan, dependencies
                    )
                    if component.initialize:
                        with context.step("initialize/" + key):
                            self.command(
                                context,
                                plan,
                                key,
                                component,
                                component.initialize,
                                runtime[key],
                                "initialize",
                            )
            live, new = dict(old), []
            for place in plan.placement:
                key = place.component
                component = manifest.components[key]
                ident = instance_id(operation, key, place.ordinal)
                with context.step(
                    f"start/{key}/{place.ordinal}",
                    instanceId=ident,
                    vpsId=place.vpsId,
                ) as result:
                    instance_env = runtime[key]
                    prepare_instance = getattr(dependencies, "instance_environment", None)
                    if component.egress and prepare_instance is None:
                        raise DomainError("conflict", "Delivery does not support managed HTTP clients")
                    if prepare_instance is not None:
                        instance_env, identity_id = prepare_instance(
                            app, env, component, services[key], instance_id=ident,
                            host_id=place.vpsId, release_id=release["id"],
                            environment=runtime[key], check=context.check,
                        )
                        if identity_id:
                            result["identityId"] = identity_id
                    payload = self.agents.docker_payload(
                        component, instance_env, declared.workloads[key].resources
                    )
                    attrs = instance_env.get("OTEL_RESOURCE_ATTRIBUTES", "")
                    payload["env"] = {
                        **payload["env"],
                        "OTEL_RESOURCE_ATTRIBUTES": ",".join(
                            filter(
                                None,
                                (
                                    attrs,
                                    "platform.release.id=" + release["id"],
                                    "platform.deployment.id=" + operation["id"],
                                ),
                            )
                        ),
                    }
                    agent = self.agents.call(
                        operation, ident, place.vpsId, "start", payload, context.check
                    )
                    endpoint = Endpoint(
                        id=ident,
                        component=key,
                        serviceId=services[key],
                        vpsId=place.vpsId,
                        ip=agent["ip"],
                        port=agent["port"],
                        releaseId=release["id"],
                        image=component.image,
                        resources=place.resources
                        or workload_resources(component, declared.workloads[key]),
                        containerPort=component.httpPort,
                    )
                    new.append(endpoint)
                    result.update(endpoint.model_dump())
                with context.step(f"readiness/{key}/{place.ordinal}"):
                    self.agents.ready(
                        f"http://{endpoint.ip}:{endpoint.port}{component.readiness}",
                        context.check,
                    )
                live[ident] = endpoint
                replaced = live.pop(place.replaces, None)
                with context.step(f"route-replica/{key}/{place.ordinal}"):
                    gateway = self.routes.gateway(
                        operation,
                        env,
                        gateway_host,
                        list(live.values()),
                        context.check,
                        "-" + ident,
                        **({"publication_port": previous.gateway.port} if plan.gatewayTargetVpsId else {}),
                    )
                    if plan.gatewayTargetVpsId:
                        self.routes.gateway(operation, env, previous.gateway.vpsId,
                            list(live.values()), context.check, "-source-" + ident)
                    if edge_before and previous:
                        self.routes.roll_public(
                            edge_before.id, env, live.values(), context.check
                        )
                if replaced:
                    if plan.kind == "relocate":
                        validate_proofs([replaced], dependencies.relocation_proofs([replaced]), plan.sourceProofs)
                    self.retire(context, replaced, previous_manifest, expected=source_reference(plan, replaced.id))
            with context.step("route-cutover"):
                gateway = self.routes.gateway(
                    operation, env, gateway_host, new, context.check, "-final",
                    **({"publication_port": previous.gateway.port} if plan.gatewayTargetVpsId else {}),
                )
                if plan.gatewayTargetVpsId:
                    self.routes.gateway(operation, env, previous.gateway.vpsId,
                        new, context.check, "-source-final")
                if edge_before:
                    edge = self.routes.traffic.repository.one(edge_before.id)
                    edge = self.routes.apply_public(
                        edge,
                        self.routes.candidate(
                            edge, app, env, config, declared, services, new
                        ),
                        context.check,
                    )
                for key, component in manifest.components.items():
                    self.agents.ready(
                        f"http://{gateway.ip}:{gateway.port}/{key}{component.readiness}",
                        context.check,
                    )
                if edge_before:
                    self.routes.probe_public(edge, config, declared, context.check)
            for endpoint in old.values():
                if endpoint.id in live:
                    self.retire(context, endpoint, previous_manifest, expected=source_reference(plan, endpoint.id))
            active = ActiveEnvironment(
                releaseId=release["id"],
                deploymentId=operation["id"],
                instances=new,
                gateway=gateway,
            )
            if plan.kind == "relocate":
                context.activate(active, target_hosts=plan.targetHosts)
            else:
                context.activate(active)
            context.operation["result"] = active.model_dump()
        except Exception:
            restored = self.compensate(
                context, app, env, plan, context.operation, previous_manifest
            )
            if not restored:
                context.attention("Deployment failed and compensation was incomplete")
            raise
        for endpoint in old.values():
            try:
                with context.step("remove-retired/" + endpoint.id):
                    self.agents.call(
                        operation,
                        endpoint.id,
                        endpoint.vpsId,
                        "stop",
                        source_reference(plan, endpoint.id),
                        context.check,
                        suffix="-remove",
                    )
            except Exception as exc:  # noqa: BLE001 - cutover has already committed
                if plan.kind == "relocate":
                    context.attention("Relocation source cleanup requires inspection")
                    raise DomainError("conflict", "Relocation source cleanup requires inspection") from None
                logger.warning(
                    "Retired replica cleanup failed (%s)", type(exc).__name__
                )
        if plan.gatewayTargetVpsId:
            with context.step("private-gateway/drain-source"):
                # DNS consumers can retain the previous address during cutover.
                drain_gateway_dns(context.check)
                self.agents.call(operation, self.routes.gateway_id(env), previous.gateway.vpsId,
                    "stop", dict(expectedContainerId=plan.gatewaySourceProof.containerId,
                        expectedImageId=plan.gatewaySourceProof.relocation.imageId),
                    context.check, suffix="-gateway-remove")
        if previous_operation:
            try:
                with context.step("retire-credentials"):
                    dependencies.revoke(app.id, previous_operation["steps"])
            except Exception as exc:  # noqa: BLE001 - compensation boundary
                # Cutover is committed. Credential cleanup is visible as a failed step.
                logger.warning("Credential cleanup failed (%s)", type(exc).__name__)
        return active.model_dump()

    def command(self, context, plan, key, component, command, env, label):
        host = next(p.vpsId for p in plan.placement if p.component == key)
        resources = next(p.resources for p in plan.placement if p.component == key)
        payload = self.agents.docker_payload(
            component, {name: env[name] for name in command.environment}, resources
        )
        payload["command"] = command.command
        result = self.agents.call(
            context.operation,
            instance_id(context.operation, key + "-" + label, 0),
            host,
            "command",
            payload,
            context.check,
        )
        from .step_logs import active_log

        sink = active_log.get()
        diagnostics = result.get("diagnostics") if isinstance(result, dict) else None
        if sink is not None:
            if diagnostics and diagnostics.get("available"):
                sink.event("Combined container stdout/stderr (last 200 lines)")
                sink.write("stdout", diagnostics.get("text", ""), secrets=tuple(env.values()))
                if diagnostics.get("truncated"):
                    sink.truncated = True
                    sink.event("Agent command output was truncated")
            else:
                sink.event("Agent command logs unavailable (agent upgrade or capture required)")
            if diagnostics and diagnostics.get("waitFailed"):
                sink.event("Command wait failed or timed out; exit status is unknown")
            if isinstance(result, dict) and type(result.get("exitCode")) is int:
                sink.exit_code(result["exitCode"])
        if isinstance(result, dict) and result.get("exitCode", 0) != 0:
            raise DomainError("conflict", "Workload command exited with code " + str(result["exitCode"]))

    def migrate(self, context, key, component, selected, plan, dependencies):
        for kind, dependency in component.resources.items():
            if dependency.migrations:
                cluster, resource = selected[kind]
                with context.step(f"migrate/{key}/{kind}"):
                    completed = False

                    def run_migration(values):
                        nonlocal completed
                        if completed:
                            raise DomainError("conflict", "Migration callback invoked twice")
                        self.command(context, plan, key, component, dependency.migrations, values, "migration")
                        completed = True

                    dependencies.resources.migration(cluster, resource, context.operation, run_migration)
                    if not completed:
                        raise DomainError("conflict", "Declared migration did not complete")

    def retire(self, context, endpoint, previous_manifest, *, expected=None):
        port = (
            endpoint.containerPort
            or previous_manifest.components[endpoint.component].httpPort
        )
        with context.step(
            "retire/" + endpoint.id,
            instanceId=endpoint.id,
            vpsId=endpoint.vpsId,
            containerPort=port,
            **(expected or {}),
        ):
            # Give workers using the old nginx configuration time to drain.
            time.sleep(3)
            self.agents.call(
                context.operation,
                endpoint.id,
                endpoint.vpsId,
                "stop",
                {"retain": True, **(expected or {})},
                context.check,
                suffix="-retain",
            )

    def recover(self, actor, context):
        operation = context.operation
        service = self.delivery
        app, env = service.environment(
            actor,
            operation["applicationId"],
            operation["environmentId"],
            "application.deploy",
        )
        with service.repository.transaction() as records:
            original = records.one(jobs, operation["request"]["operationId"])
            plan = Plan.model_validate(
                records.one(plans, original["request"]["planId"])
            )
            previous_manifest = (
                Manifest.model_validate(
                    records.one(releases, plan.previous.releaseId)["manifest"]
                )
                if plan.previous
                else None
            )
        if not self.compensate(context, app, env, plan, original, previous_manifest):
            raise DomainError(
                "conflict", "Recovery incomplete; inspect the saved steps"
            )
        return {
            "restoredDeploymentId": plan.previous.deploymentId
            if plan.previous
            else None
        }

    def compensate(self, context, app, env, plan, original, previous_manifest):
        steps = list(original["steps"])
        operation = context.operation
        previous = plan.previous
        old = (
            {endpoint.id: endpoint for endpoint in previous.instances}
            if previous
            else {}
        )
        retire = {
            step["name"].removeprefix("retire/"): step
            for step in steps
            if step["name"].startswith("retire/")
        }
        if any(not step.get("request") for step in retire.values()):
            return False  # An older worker might already have removed the container.
        prepare = next(
            (step for step in steps if step["name"] == "prepare-rollout"), {}
        )
        edge_id = prepare.get("request", {}).get("poolId")
        edge_spec = (prepare.get("result") or {}).get("publicSpec")
        gateway_host = (
            previous.gateway.vpsId
            if previous
            else (
                prepare.get("request", {}).get("gatewayHost")
                or (plan.placement[0].vpsId if plan.placement else None)
            )
        )
        start_steps = {
            step["name"] for step in steps if step["name"].startswith("start/")
        }
        gateway_used = any(
            step["name"].startswith(
                ("private-gateway/", "route-replica/", "route-cutover")
            )
            for step in steps
        )
        edge_used = any(
            step["name"].startswith(
                ("public-ingress/", "route-replica/", "route-cutover")
            )
            for step in steps
        )
        if edge_used and not edge_id:
            # Legacy operations before the public cutover can be recovered without editing traffic.
            edge_used = any(
                step["name"].startswith("public-ingress/") for step in steps
            )
            if edge_used:
                return False
        try:
            live = {ep.id: ep for ep in old.values() if ep.id not in retire}
            live.update(
                {
                    ep.id: ep
                    for ep in (
                        Endpoint.model_validate(step["result"])
                        for step in steps
                        if step["name"].startswith("start/")
                        and step["status"] == "succeeded"
                    )
                }
            )

            def restore(identity):
                ep = old[identity]
                port = retire[identity]["request"]["containerPort"]
                with context.step("restore/" + identity):
                    result = self.agents.call(
                        operation,
                        identity,
                        ep.vpsId,
                        "restore",
                        {"port": port, **source_reference(plan, identity)},
                        context.check,
                    )
                    ep = ep.model_copy(
                        update={"ip": result["ip"], "port": result["port"]}
                    )
                    self.agents.ready(
                        f"http://{ep.ip}:{ep.port}{previous_manifest.components[ep.component].readiness}",
                        context.check,
                    )
                live[identity] = ep
                old[identity] = ep

            replaced = {place.replaces for place in plan.placement}
            for identity in retire.keys() - replaced:
                restore(identity)
            for place in reversed(plan.placement):
                if f"start/{place.component}/{place.ordinal}" not in start_steps:
                    continue
                ident = instance_id(original, place.component, place.ordinal)
                if place.replaces in retire:
                    restore(place.replaces)
                live.pop(ident, None)
                with context.step("discard/" + ident):
                    if previous and gateway_used:
                        self.routes.gateway(
                            operation,
                            env,
                            gateway_host,
                            list(live.values()),
                            context.check,
                            "-discard-" + ident,
                        )
                    if edge_used and edge_id:
                        self.routes.restore_public(
                            edge_id,
                            env,
                            edge_spec,
                            live.values() if previous else [],
                            context.check,
                        )
                    self.agents.call(
                        operation,
                        ident,
                        place.vpsId,
                        "stop",
                        {},
                        context.check,
                        suffix="-discard",
                    )
            with context.step("restore-environment"):
                if previous and gateway_used:
                    self.routes.gateway(
                        operation,
                        env,
                        gateway_host,
                        list(old.values()),
                        context.check,
                        "-restore",
                    )
                if plan.gatewayTargetVpsId and gateway_used:
                    self.routes.dns(operation, env, previous.gateway, context.check, "-gateway-restore")
                    self.agents.call(operation, self.routes.gateway_id(env), plan.gatewayTargetVpsId,
                        "stop", {}, context.check, suffix="-gateway-discard")
                if edge_used and edge_id:
                    self.routes.restore_public(
                        edge_id, env, edge_spec, old.values(), context.check
                    )
                if gateway_used and not previous:
                    self.routes.dns(operation, env, None, context.check, "-restore")
                    self.agents.call(
                        operation,
                        self.routes.gateway_id(env),
                        gateway_host,
                        "stop",
                        {},
                        context.check,
                        suffix="-restore",
                    )
                if previous and retire:
                    restored = previous.model_copy(update={"instances": list(old.values())})
                    if plan.kind == "relocate":
                        context.activate(restored, target_hosts=plan.originalHosts,
                            **({"placement_mode": "auto"} if plan.originalPlacementMode == "auto" else {}))
                    else:
                        context.activate(restored)
                context.service.dependencies.revoke(app.id, steps)
            return True
        except Exception as exc:  # noqa: BLE001 - compensation boundary
            logger.warning("Deployment compensation failed (%s)", type(exc).__name__)
            return False


def instance_id(operation, key, ordinal):
    return (
        "di_"
        + hashlib.sha256(f"{operation['id']}/{key}/{ordinal}".encode()).hexdigest()[:32]
    )


def source_reference(plan, identity):
    if plan.kind != "relocate":
        return {}
    proof = plan.sourceProofs[identity]
    return dict(expectedContainerId=proof.containerId, expectedImageId=proof.relocation.imageId)


def drain_gateway_dns(check):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        check()
        time.sleep(0.5)
