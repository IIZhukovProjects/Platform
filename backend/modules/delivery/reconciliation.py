"""Recover route drift without rebuilding applications or changing release state."""

import logging
import time

from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal

from .contracts import ActiveEnvironment, Manifest, Plan
from .management import fingerprint
from .planning import placement
from .repository import releases, plans, jobs, identifier

logger = logging.getLogger(__name__)
SYSTEM = Principal("service:control", True)


class PortReconciler:
    def __init__(self, delivery, agents, routes, rollout=None):
        self.delivery, self.agents, self.routes = delivery, agents, routes
        self.rollout = rollout

    @staticmethod
    def target(endpoint, manifest):
        return endpoint.containerPort or manifest.components[endpoint.component].httpPort

    def inputs(self, state):
        active = ActiveEnvironment.model_validate(state["active"])
        env = self.delivery.catalog.one("environments", state["id"])
        with self.delivery.repository.transaction() as records:
            manifest = Manifest.model_validate(records.one(releases, active.releaseId)["manifest"])
        return active, env, manifest

    def schedule(self):
        with self.delivery.repository.transaction() as records:
            states = records.all_environments()
        for state in states:
            if state.get("suspended") or not state["active"] or state["operationId"] or state["needsAttention"]:
                continue
            if state.get("reconcileRetryAfter", 0) > time.time():
                continue
            try:
                active, env, manifest = self.inputs(state)
                observations = self.observe_for(env, active)
                drift = bool(state.get("clientsNeedRefresh"))
                references_changed = getattr(self.delivery.dependencies, "references_changed", None)
                if references_changed:
                    drift |= references_changed(env, manifest, active)
                endpoints = []
                for endpoint in active.instances:
                    observed = observations[endpoint.id]
                    if observed.portConflict and not observed.running:
                        drift = True
                        endpoints.append(endpoint)
                    else:
                        ip, port = observed.publication(self.target(endpoint, manifest))
                        drift |= (ip, port) != (endpoint.ip, endpoint.port)
                        endpoints.append(endpoint.model_copy(update={"ip": ip, "port": port}))
                gateway = observations[self.routes.gateway_id(env)]
                drift |= gateway.portConflict and not gateway.running
                if gateway.running:
                    drift |= gateway.publication(8080) != (active.gateway.ip, active.gateway.port)
                drift |= self.routes.reconcile_public(env, endpoints, lambda: None, apply=False)
                if drift:
                    self.delivery.reconcile(
                        SYSTEM, env.applicationId, env.id,
                        fingerprint([state["revision"], {k: v.model_dump() for k, v in observations.items()}, int(time.time() // 60)]),
                        expected_revision=state["revision"],
                    )
            except Exception as exc:  # noqa: BLE001 - unavailable nodes retain their last valid routes
                logger.warning("Cannot observe delivery ports for %s (%s)", state["id"], type(exc).__name__)

    def observe_for(self, env, active):
        # Reconciler is shared by the scheduler and operation runner; never keep
        # request-specific environment state on the instance.
        hosts = {}
        for endpoint in active.instances:
            hosts.setdefault(endpoint.vpsId, []).append(endpoint.id)
        hosts.setdefault(active.gateway.vpsId, []).append(self.routes.gateway_id(env))
        return {key: value for host, ids in hosts.items()
                for key, value in self.agents.observe(host, ids).items()}

    def execute(self, actor, context):
        operation = context.operation
        _, env = self.delivery.environment(actor, operation["applicationId"], operation["environmentId"], "application.deploy")
        with self.delivery.repository.transaction() as records:
            context.check(records.connection)
            state = records.environment(env.id)
        if state["operationId"] != operation["id"] or not state["active"]:
            raise DomainError("conflict", "Environment ownership changed")
        active, env, manifest = self.inputs(state)
        observed = self.observe_for(env, active)
        endpoints = []
        with context.step("reconcile-runtime-ports"):
            for endpoint in active.instances:
                context.check()
                runtime = observed[endpoint.id]
                target = self.target(endpoint, manifest)
                repaired = False
                if runtime.portConflict and not runtime.running:
                    self.agents.call(operation, endpoint.id, endpoint.vpsId, "repair",
                                     {"port": target, "containerId": runtime.containerId}, context.check)
                    runtime = self.agents.observe(endpoint.vpsId, [endpoint.id])[endpoint.id]
                    repaired = True
                ip, port = runtime.publication(target)
                updated = endpoint.model_copy(update={"ip": ip, "port": port})
                # An existing owned container may have an unrelated failing
                # readiness probe. Correct its address regardless; only a newly
                # recreated process needs a readiness gate before routing.
                if repaired:
                    self.agents.ready(f"http://{ip}:{port}{manifest.components[endpoint.component].readiness}", context.check)
                endpoints.append(updated)
            gateway_id = self.routes.gateway_id(env)
            gateway_state = observed[gateway_id]
            if gateway_state.portConflict and not gateway_state.running:
                self.agents.call(operation, gateway_id, active.gateway.vpsId, "repair",
                                 {"port": 8080, "containerId": gateway_state.containerId}, context.check)
            elif not gateway_state.running:
                raise DomainError("unavailable", "Private gateway is not running")
        with context.step("reconcile-private-ingress"):
            gateway = self.routes.gateway(operation, env, active.gateway.vpsId, endpoints, context.check,
                                          "-reconcile-" + fingerprint([e.model_dump() for e in endpoints])[:16])
            if gateway.ip != active.gateway.ip:
                self.routes.dns(operation, env, gateway, context.check, "-reconcile")
        with context.step("reconcile-public-ingress"):
            self.routes.reconcile_public(env, endpoints, context.check)
        updated = active.model_copy(update={"instances": endpoints, "gateway": gateway})
        refresh = bool(state.get("clientsNeedRefresh")) or (
            gateway != active.gateway and any(component.clients for component in manifest.components.values())
        )
        references_changed = getattr(self.delivery.dependencies, "references_changed", None)
        if references_changed:
            refresh |= references_changed(env, manifest, active)
        if updated != active or refresh:
            context.activate(updated, clients_need_refresh=refresh)
        if refresh:
            return self.refresh_clients(actor, context, env)
        return updated.model_dump()

    def refresh_clients(self, actor, context, env):
        """Use the existing quota-aware rolling deployment, with the same release.

        Client URLs are startup environment, so changing only nginx would leave
        those processes talking to the retired gateway port. The durable marker
        survives insufficient capacity and worker restarts until a rollout succeeds.
        """
        if self.rollout is None:
            raise DomainError("unavailable", "Client endpoint refresh needs a rollout worker")
        service, operation = self.delivery, context.operation
        app = service.app(actor, env.applicationId, "application.deploy")
        with context.step("plan-client-endpoint-refresh"):
            with service.repository.transaction(write=True) as records:
                context.check(records.connection)
                state = records.environment(env.id)
                release = records.one(releases, state["active"]["releaseId"])
                selection = {}
                manifest, declared, _, previous, services, capacity, signature = service.context(
                    actor, records, app, env, release, state, selection=selection
                )
                assignments, reservations = placement(manifest, declared, capacity, previous.instances,
                                                       include_reservations=True)
                plan = Plan(id=identifier("plan"), applicationId=app.id, environmentId=env.id,
                            releaseId=release["id"], baseRevision=state["revision"],
                            configurationRevision=state["configurationRevision"], fingerprint=signature,
                            previous=previous, placement=assignments, reservations=reservations,
                            services=services, errors=[], expiresAt=time.time() + 600,
                            schemaCompatible=True,
                            placementMode="auto" if selection else "manual",
                            autoHosts=selection.get("hosts"),
                            hostDecisions=selection.get("decisions", []))
                records.add(plans, plan.id, plan.model_dump(), application=app.id)
                operation["request"]["planId"] = plan.id
                records.save(jobs, operation["id"], operation)
                state["pendingReservations"] = {host: quota.model_dump() for host, quota in plan.reservations.items()}
                records.save_environment(state)
        return self.rollout.execute(actor, context)
