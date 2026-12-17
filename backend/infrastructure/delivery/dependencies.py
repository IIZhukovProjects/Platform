"""Dependency inspection and scoped workload environment resolution."""

import ipaddress
import re
import json
import time
import math

from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.contracts import SecretReference
from platform_backend.modules.delivery.client_urls import resolve_gateway_url, declared_gateway_bindings, bindings_changed
from platform_backend.modules.delivery.repository import DeliveryRepository
from platform_backend.modules.delivery.planning import available
from platform_backend.modules.dynamic_config.validation import schema_version
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.repository import host_project_ids

from .resources import SYSTEM, Resources, matches

RESERVED = ("PLATFORM_", "OTEL_", "SERVICE_", "S3_", "KV_", "DATABASE_")
VARIABLE = re.compile(r"[A-Z][A-Z0-9_]{0,127}")


class Dependencies:
    def __init__(self, store, data, infra, secrets, config, observability, traffic):
        self.store, self.secrets, self.config = store, secrets, config
        self.observability, self.traffic = observability, traffic
        self.delivery = DeliveryRepository(store.engine)
        from .suspension_data import SuspensionData
        self.resources = Resources(
            data, infra, secrets, store.config.data_allowed_networks
        )
        self.suspension = SuspensionData(self)

    def relocation_guard(self, app, env, hosts, connection):
        """Use authoritative metadata; no host names, IPs or project IDs are guessed."""
        from platform_backend.modules.network.repository import delivery_safety_configuration
        from platform_backend.modules.observability.repository import delivery_safety_configurations

        monitors = delivery_safety_configurations(connection)
        protected_projects = {m.platformProjectId for m in monitors if m.platformProjectId}
        if app.projectId in protected_projects:
            raise DomainError("conflict", "Control-plane projects require their dedicated relocation provider")
        if not protected_projects:
            # Old installations without the authoritative pointer must opt in.
            if app.labels.get("delivery.relocation") != "stateless":
                raise DomainError("conflict", "Configure the platform project pointer or explicit stateless relocation policy")
        if any(app.labels.get(key) in ("true", "platform", "system", "control")
               for key in ("system", "platform", "type", "role")):
            raise DomainError("conflict", "System applications require their dedicated relocation provider")
        revision, network = delivery_safety_configuration(connection)
        blocked = {m.vpsId for m in monitors} | {h for m in monitors for h in m.platformApiVpsIds}
        # A network cohost may also be an explicit application host. Its VPN
        # processes/network remain outside this HTTP-workload relocation flow.
        mesh = self.store.network(connection=connection)
        if mesh.get("hub_host"):
            blocked.add(mesh["hub_host"]["id"])
        if network:
            if network.controller and network.controller.applicationId == app.id:
                raise DomainError("conflict", "VPN controller applications require their dedicated relocation provider")
            blocked.update(p.vpsId for p in (*network.proxies, *network.ingresses, *network.topology.gateways))
            blocked.update(h for pool in network.topology.pools for h in pool.exits)
            if network.controller:
                blocked.add(network.controller.vpsId)
        for ident in hosts:
            host = self.store.host(ident, connection=connection)
            if not host:
                raise DomainError("not_found", "VPS not found")
            public = json.loads(host["public"])
            labels = public.get("labels") or {}
            network_host = ident in blocked or any(labels.get("vpn." + role) == "true"
                for role in ("exit", "proxy", "ingress"))
            if labels.get("type") == "vpn" or network_host and labels.get("type") != "app":
                raise DomainError("conflict", "Dedicated VPN VPS are not relocation destinations")
            assigned = host_project_ids(self.store, ident, connection=connection)
            if assigned and app.projectId not in assigned:
                raise DomainError("conflict", "Selected VPS is assigned to another project")
        observations = self.relocation_observations(hosts, connection)
        return dict(versions=[revision, sorted(blocked), sorted(protected_projects),
                [(m.zoneId, m.generation, m.platformProjectId, m.platformApiVpsIds) for m in monitors]],
            capacity=[observations[h]["capacity"] for h in hosts],
            hosts=[(h, observations[h]["capacity"].datacenter, observations[h]["capacity"].architecture,
                self.store.host(h, connection=connection)["mesh_ip"]) for h in hosts])

    def relocation_observations(self, hosts, connection):
        result = {}
        for ident in hosts:
            host = self.store.host(ident, connection=connection)
            try:
                capacity = available(host, ())
                observed = json.loads(host["observation"])
                timestamp = observed.get("observedAt", 0)
                if (type(timestamp) not in (int, float) or not 0 <= time.time() - timestamp <= 180
                        or any(not math.isfinite(v) or v < 0 for v in
                            (capacity.cpu, capacity.memory, capacity.disk))):
                    raise ValueError("Invalid observation")
            except (KeyError, TypeError, ValueError):
                raise DomainError("conflict", "Relocation requires fresh valid VPS observations") from None
            result[ident] = dict(observedAt=timestamp, capacity=capacity,
                free=dict(cpu=max(0, capacity.cpu), memory=max(0, capacity.memory), disk=max(0, capacity.disk)))
        return result

    def relocation_proofs(self, endpoints):
        from .agents import Agents
        return Agents(self.store).relocation_proofs(endpoints)

    def gateway_relocation_proof(self, env, previous):
        from .agents import Agents
        from .routes import gateway_identity
        from platform_backend.modules.delivery.relocation import validate_gateway_proof
        identity = gateway_identity(env)
        agents = Agents(self.store)
        client = agents.tasks.client(previous.gateway.vpsId)
        try:
            if "delivery-gateway-publication-v1" not in client.request("GET", "/v1/data/capabilities").get("features", ()):
                raise DomainError("conflict", "Upgrade gateway source agent before migration")
        finally:
            client.close()
        proof = agents.observe(previous.gateway.vpsId, [identity], relocation=True)[identity]
        validate_gateway_proof(previous.gateway, proof)
        return proof

    def resolve_hosts(self, actor, app, config, connection, frozen_hosts=None):
        from platform_backend.modules.network.repository import delivery_safety_configuration
        from platform_backend.modules.observability.repository import delivery_safety_configurations
        from .selection import resolve_hosts

        monitors = delivery_safety_configurations(connection)
        protected = {m.vpsId for m in monitors} | {h for m in monitors for h in m.platformApiVpsIds}
        _revision, network = delivery_safety_configuration(connection)
        if network:
            protected.update(p.vpsId for p in (*network.proxies, *network.ingresses, *network.topology.gateways))
            protected.update(h for pool in network.topology.pools for h in pool.exits)
            if network.controller:
                protected.add(network.controller.vpsId)
        mesh = self.store.network(connection=connection)
        if mesh.get("hub_host"):
            protected.add(mesh["hub_host"]["id"])
        return resolve_hosts(self.store, actor, app, config, connection, frozen_hosts,
                             protected_hosts=protected)

    def references_changed(self, env, manifest, active):
        gateways = self.delivery.gateway_endpoints()
        bindings = self.delivery.gateway_bindings(active.deploymentId)
        private = self.delivery.gateway_bindings(active.deploymentId, kind="internalGatewaySecrets")
        if private:
            references = [self.store.decrypt(value)["endpoint"] for value in private]
            if bindings_changed(references, gateways):
                return True
        if bindings is not None or private is not None:
            return bindings_changed(bindings or [], gateways)
        # Older deployments predate binding receipts; their declared URLs are
        # the startup values. A successful rollout records the resolved ports.
        return declared_gateway_bindings(manifest.environments[env.kind].variables, gateways)[1]

    def assign_observability(self, actor, app, settings):
        self.observability.zones.assign(
            actor, app.projectId, settings.observabilityZoneId
        )

    def validate_settings(self, app, env, config):
        for ident in config.hosts:
            host = self.store.host(ident)
            if not host:
                raise DomainError("not_found", "VPS not found")
            projects = host_project_ids(self.store, ident)
            if projects and app.projectId not in projects:
                raise DomainError(
                    "conflict", "Selected VPS is assigned to another project"
                )
        if config.ingressPoolId:
            self.traffic.repository.one(config.ingressPoolId)

    def inspect(self, actor, app, env, manifest, declared, config, services, *, existing_only=False):
        self.validate_settings(app, env, config)
        hosts = [available(self.store.host(vps), ()) for vps in config.hosts]
        versions = {
            "hosts": [
                (
                    host.id,
                    host.datacenter,
                    host.architecture,
                    self.store.host(host.id)["mesh_ip"],
                )
                for host in hosts
            ]
        }
        mesh = self.store.network()
        address = mesh.get("mesh_hub_ip")
        if (
            not address
            or not mesh.get("hub_host")
            or not ipaddress.IPv4Address(address).is_private
        ):
            raise DomainError(
                "conflict", "Private control endpoint and DNS hub are required"
            )
        versions["network"] = [address, mesh["hub_host"]["id"]]
        if declared.ingress and not config.ingressPoolId:
            raise DomainError(
                "conflict", "Select an ingress pool for the declared routes"
            )
        if config.ingressPoolId:
            pool = self.traffic.repository.one(config.ingressPoolId)
            versions["ingress"] = [node.model_dump() for node in pool.spec.nodes]
            if not pool.spec.nodes:
                raise DomainError("conflict", "Ingress pool does not have any nodes")
            if not declared.ingress and not config.publicIpIngress:
                raise DomainError(
                    "conflict", "Enable IP ingress or declare routes in ingress.yaml"
                )
            if config.publicIpIngress and not declared.ingress:
                raise DomainError(
                    "conflict", "Declare the IP ingress paths in ingress.yaml"
                )
        workload_actor = Principal(
            actor.user_id,
            False,
            grants=(("project", app.projectId, ("application.deploy",)),),
        )
        for key, component in manifest.components.items():
            service = services[key]
            if set(component.clients.values()) - manifest.components.keys():
                raise DomainError("conflict", f"{key}: missing client target")
            if component.egress:
                from .egress import inspect_bindings

                versions["egress:" + key] = inspect_bindings(self, app, env, component, service, config.hosts)
            if component.schema_:
                schema_version(component.schema_)
            if component.observability:
                runtime = self.observability.zones.runtime(
                    workload_actor, app.id, env.id, service, lifetime_seconds=300
                )
                versions["observability"] = [runtime.zoneId, runtime.fallbackEndpoints]
            variables = dict(declared.variables[key])
            for selector, reference in config.secrets.items():
                target, separator, variable = selector.partition("/")
                if separator and target == key:
                    variables[variable] = SecretReference(secretRef={"id": reference})
            for variable, value in variables.items():
                if (
                    not VARIABLE.fullmatch(variable)
                    or variable.startswith(RESERVED)
                    or variable in component.clients
                    or variable in {name.upper().replace("-", "_") + suffix
                                    for name in component.egress for suffix in ("_EGRESS_URL", "_EGRESS_TOKEN")}
                ):
                    raise DomainError(
                        "invalid_input", f"{key}: {variable} is reserved or invalid"
                    )
                if not isinstance(value, str):
                    secret = self.secret(
                        app, env, service, config, key, variable, value
                    )
                    versions["secret:" + key + "/" + variable] = [
                        secret.id,
                        secret.revision,
                    ]
            for kind, dependency in component.resources.items():
                cluster, resource, resource_kind, database = self.resources.selection(
                    app, env, config, manifest, kind, dependency, service
                )
                if existing_only:
                    logical = dependency.resource + ("/" + dependency.database if dependency.database else "")
                    resource = self.resources.existing(app, env, service, cluster, resource, resource_kind, database, logical)
                if resource is None:
                    actor.require("data.resource.manage")
                if cluster.kind != "s3" or cluster.engine == "garage":
                    actor.require("data.grants.manage")
                versions[f"data:{key}/{kind}"] = [
                    cluster.id,
                    cluster.revision,
                    cluster.adminConnectionId,
                    [resource.id, resource.revision] if resource else None,
                ]
                if existing_only:
                    versions[f"existing-data:{key}/{kind}"] = self.resources.existing_versions(cluster, resource)
        return hosts, versions

    def secret(self, app, env, service, config, component, variable, value):
        reference = config.secrets.get(
            component + "/" + variable
        ) or value.secretRef.get("id")
        if not reference:
            raise DomainError("conflict", f"Set a secret for {component}/{variable}")
        secret = self.secrets.get(SYSTEM, reference)
        if secret.status != "active" or not any(
            matches(binding, app, env, service) for binding in secret.bindings
        ):
            raise DomainError(
                "conflict",
                f"{component}/{variable}: secret is outside the deployment scope",
            )
        return secret

    def environment(
        self,
        actor,
        app,
        env,
        manifest,
        declared,
        config,
        component,
        service,
        client_urls,
        step,
        check,
        use,
        *,
        provision=True,
    ):
        values = {
            "SERVICE_ENVIRONMENT": env.kind,
            "SERVICE_HOST": "0.0.0.0",
            "SERVICE_PORT": str(component.httpPort),
            "OTEL_SERVICE_NAME": component.key,
        }
        variables = dict(declared.variables[component.key])
        gateways = self.delivery.gateway_endpoints()
        for selector, reference in config.secrets.items():
            target, separator, variable = selector.partition("/")
            if separator and target == component.key:
                variables[variable] = SecretReference(secretRef={"id": reference})
        for variable, value in variables.items():
            if isinstance(value, str):
                values[variable], binding = resolve_gateway_url(value, gateways)
                if binding:
                    use("internalGateways", binding)
            else:
                secret = self.secret(
                    app, env, service, config, component.key, variable, value
                )
                values[variable] = self.secrets.reveal(
                    SYSTEM, secret.id, secret.currentVersion
                )["value"]
                # Endpoint URLs may also be delivered through scoped secret
                # references. Derive their runtime port without changing the
                # stored secret, credentials, query strings or other values.
                values[variable], binding = resolve_gateway_url(values[variable], gateways)
                if binding:
                    # Operation receipts are readable without secret-value
                    # permission. Even endpoint metadata from a secret stays
                    # encrypted in those receipts.
                    use("internalGatewaySecrets", self.store.encrypt({"endpoint": binding}))
        values.update(
            {
                variable: client_urls[target]
                for variable, target in component.clients.items()
            }
        )
        selected = {}
        for kind, dependency in component.resources.items():
            with step(f"resource/{component.key}/{kind}") as result:
                cluster, resource, resource_kind, database = self.resources.selection(
                    app, env, config, manifest, kind, dependency, service
                )
                logical = dependency.resource + (
                    "/" + dependency.database if dependency.database else ""
                )
                resource = (self.resources.provision(actor, app, env, cluster, resource, resource_kind, database, logical, check)
                    if provision else self.resources.existing(app, env, service, cluster, resource, resource_kind, database, logical))
                use("resources", resource.id)
                use("clusters", cluster.id)
                values.update(
                    self.resources.grant(
                        actor,
                        app,
                        env,
                        service,
                        cluster,
                        resource,
                        kind,
                        dependency.access,
                        check,
                    )
                )
                result.update(resourceId=resource.id, clusterId=cluster.id)
                selected[kind] = (cluster, resource)
        if component.observability:
            with step("observability/" + component.key) as result:
                workload = self.observability.create(SYSTEM, app.id, env.id, service)
                values.update(workload["runtime"].environment)
                result["identityId"] = workload["identity"].id
        if component.schema_:
            with step("configuration/" + component.key) as result:
                target = self.config.register(
                    SYSTEM, service, env.id, component.schema_
                )
                credential, token = self.config.issue(SYSTEM, target.id)
                values.update(
                    PLATFORM_CONFIG_URL=f"http://{self.store.network()['mesh_hub_ip']}:8000",
                    PLATFORM_CONFIG_TOKEN=token,
                )
                result.update(
                    targetId=target.id,
                    schemaVersion=target.schemaVersion,
                    credentialId=credential.id,
                )
        for key, value in values.items():
            if len(value) > 65536 or any(char in value for char in "\0\n\r"):
                raise DomainError(
                    "invalid_input",
                    f"{component.key}: invalid runtime ENV value for {key}",
                )
        return values, selected

    def instance_environment(self, app, env, component, service, **options):
        from .egress import instance_environment

        return instance_environment(self, app, env, component, service, **options)

    def revoke(self, application, steps):
        for step in steps:
            result = step.get("result") or {}
            if "identityId" in result:
                self.observability.revoke(SYSTEM, application, result["identityId"])
            if "credentialId" in result:
                self.config.revoke(SYSTEM, result["targetId"], result["credentialId"])
