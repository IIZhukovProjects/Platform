"""Execute a confirmed release with a recorded cutover and compensating operations."""

import hashlib
import logging
import time

from platform_backend.common.errors import DomainError

from .contracts import ActiveEnvironment, Endpoint, Plan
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
            release = records.one(releases, plan.releaseId)
            state = records.environment(env.id)
            manifest, declared, config, previous, services, _capacities, signature = (
                service.context(actor, records, app, env, release, state)
            )
            if signature != plan.fingerprint or state["operationId"] != operation["id"]:
                raise DomainError(
                    "revision_mismatch", "Confirmed deployment inputs have changed"
                )
            previous_operation = (
                records.one(jobs, previous.deploymentId) if previous else None
            )
        dependencies = service.dependencies
        old = previous.instances if previous else []
        gateway_host = previous.gateway.vpsId if previous else plan.placement[0].vpsId
        gateway = previous.gateway if previous else None
        started, removed = [], []
        edge_before, edge_changed, private_changed = None, False, False
        if config.ingressPoolId:
            edge_before = self.routes.traffic.repository.one(config.ingressPoolId)
        try:
            with context.step("verify-agent-capabilities"):
                self.agents.verify({p.vpsId for p in plan.placement} | {gateway_host})
            if not gateway:
                with context.step("private-gateway/prepare") as result:
                    private_changed = True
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
                )
            for key, component in manifest.components.items():
                if operation["kind"] != "rollback":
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
            new = []
            for key in start_order(manifest):
                component = manifest.components[key]
                for place in (p for p in plan.placement if p.component == key):
                    ident = instance_id(operation, key, place.ordinal)
                    with context.step(f"start/{key}/{place.ordinal}") as result:
                        started.append((ident, place.vpsId))
                        payload = self.agents.docker_payload(component, runtime[key])
                        agent = self.agents.call(
                            operation,
                            ident,
                            place.vpsId,
                            "start",
                            payload,
                            context.check,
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
                        )
                        new.append(endpoint)
                        result.update(endpoint.model_dump())
                    with context.step(f"readiness/{key}/{place.ordinal}"):
                        self.agents.ready(
                            f"http://{endpoint.ip}:{endpoint.port}{component.readiness}",
                            context.check,
                        )
                if not previous:
                    with context.step("private-gateway/activate/" + key):
                        gateway = self.routes.gateway(
                            operation, env, gateway_host, new, context.check, "-" + key
                        )
            if previous:
                with context.step("private-gateway/rolling"):
                    private_changed = True
                    combined = new + [
                        e for e in old if e.component in manifest.components
                    ]
                    gateway = self.routes.gateway(
                        operation,
                        env,
                        gateway_host,
                        combined,
                        context.check,
                        "-rolling",
                    )
            if edge_before:
                with context.step("public-ingress/rolling") as result:
                    candidate = self.routes.candidate(
                        edge_before, app, env, config, declared, services, new + old
                    )
                    edge_changed = True
                    edge = self.routes.apply_public(
                        edge_before, candidate, context.check
                    )
                    result.update(poolId=edge.id, revision=edge.revision)
            with context.step("route-cutover"):
                gateway = self.routes.gateway(
                    operation, env, gateway_host, new, context.check, "-final"
                )
                if edge_before:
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
            if old:
                with context.step("drain"):
                    time.sleep(3)
                    context.check()
                for endpoint in old:
                    with context.step("retire/" + endpoint.id):
                        removed.append(endpoint)
                        self.agents.call(
                            operation,
                            endpoint.id,
                            endpoint.vpsId,
                            "stop",
                            {},
                            context.check,
                        )
            active = ActiveEnvironment(
                releaseId=release["id"],
                deploymentId=operation["id"],
                instances=new,
                gateway=gateway,
            )
            context.activate(active)
            context.operation["result"] = active.model_dump()
        except Exception:
            restored = self.compensate(
                context,
                app,
                env,
                previous,
                gateway,
                old,
                removed,
                started,
                edge_before,
                edge_changed,
                private_changed,
            )
            if not restored:
                context.attention("Deployment failed and compensation was incomplete")
            raise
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
        payload = self.agents.docker_payload(
            component, {name: env[name] for name in command.environment}
        )
        payload["command"] = command.command
        self.agents.call(
            context.operation,
            instance_id(context.operation, key + "-" + label, 0),
            host,
            "command",
            payload,
            context.check,
        )

    def migrate(self, context, key, component, selected, plan, dependencies):
        for kind, dependency in component.resources.items():
            if dependency.migrations:
                cluster, resource = selected[kind]
                with context.step(f"migrate/{key}/{kind}"):
                    dependencies.resources.migration(
                        cluster,
                        resource,
                        context.operation,
                        lambda values, command=dependency.migrations: self.command(
                            context, plan, key, component, command, values, "migration"
                        ),
                    )

    def compensate(
        self,
        context,
        app,
        env,
        previous,
        gateway,
        old,
        removed,
        started,
        edge_before,
        edge_changed,
        private_changed,
    ):
        try:
            with context.step("compensate"):
                if removed:
                    # Containers are retired only after cutover. Preserve their metadata
                    # and report a mixed state if a retire acknowledgement was lost.
                    raise DomainError(
                        "conflict", "Previous instances require runtime reconciliation"
                    )
                if private_changed and previous:
                    self.routes.gateway(
                        context.operation,
                        env,
                        previous.gateway.vpsId,
                        old,
                        context.check,
                        "-restore",
                    )
                if edge_changed:
                    current = self.routes.traffic.repository.one(edge_before.id)
                    self.routes.apply_public(current, edge_before.spec, context.check)
                for identity, host in started:
                    self.agents.call(
                        context.operation, identity, host, "stop", {}, context.check
                    )
                if private_changed and not previous and gateway:
                    self.routes.dns(
                        context.operation, env, None, context.check, "-restore"
                    )
                    self.agents.call(
                        context.operation,
                        self.routes.gateway_id(env),
                        gateway.vpsId,
                        "stop",
                        {},
                        context.check,
                    )
                context.service.dependencies.revoke(app.id, context.operation["steps"])
            return True
        except Exception as exc:  # noqa: BLE001 - compensation boundary
            logger.warning("Deployment compensation failed (%s)", type(exc).__name__)
            return False


def instance_id(operation, key, ordinal):
    return (
        "di_"
        + hashlib.sha256(f"{operation['id']}/{key}/{ordinal}".encode()).hexdigest()[:32]
    )


def start_order(manifest):
    ready, pending = [], set(manifest.components)
    while pending:
        layer = sorted(
            key
            for key in pending
            if set(manifest.components[key].clients.values()).issubset(ready)
        )
        if not layer:
            # Interdependent services can start against the shared gateway, then
            # become ready as soon as both have opened their listeners.
            layer = sorted(pending)
        ready.extend(layer)
        pending.difference_update(layer)
    return ready
