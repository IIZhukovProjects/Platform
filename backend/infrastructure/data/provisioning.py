"""Cluster deployment and native provisioning; no background failover implementation."""

import json
import secrets
import threading
from collections import OrderedDict
import time
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.data.models import Connection, ResourceGrant
from platform_backend.modules.data.repository import ident, now
from .agent import AgentTasks
from .templates import EngineBundles, certificate_bundle
from .administration import NativeAdministration

SYSTEM = Principal("service:data-infrastructure", True)


class ClusterProvisioner:
    def __init__(self, service, secrets_service, networks, agents=None, metrics=None):
        self.service = service
        self.repository = service.repository
        self.secrets = secrets_service
        self.agents = agents or AgentTasks(service.store)
        self.metrics = metrics
        self.bundles = EngineBundles()
        self.admin = NativeAdministration(networks)
        from .health import ClusterHealth

        self.health = ClusterHealth(self.admin, networks)
        self.cache = OrderedDict()
        self.cache_lock = threading.RLock()

    def secret(self, id):
        metadata = self.secrets.get(SYSTEM, id)
        if metadata.status != "active":
            raise DomainError("conflict", "Infrastructure credential is archived")
        key = (id, metadata.currentVersion)
        with self.cache_lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
            value = self.secrets.reveal(SYSTEM, id)["value"]
            self.cache[key] = value
            while len(self.cache) > 256:
                self.cache.popitem(last=False)
            return value

    def context(self, ctx):
        with ctx.read_transaction() as records:
            cluster = records.catalog.one("clusters", ctx.job["clusterId"])
            nodes = [n for n in records.all("nodes") if n.clusterId == cluster.id]
        return cluster, sorted(nodes, key=lambda n: n.instanceId)

    def prepare(self, ctx):
        cluster, nodes = self.context(ctx)
        if not ctx.request.get("credentialRef"):
            source = ctx.request.get("sourceCredentialRef")
            value = (
                json.loads(self.secret(source))
                if source
                else {
                    k: secrets.token_hex(32)
                    for k in (
                        "postgresPassword",
                        "replicationPassword",
                        "patroniPassword",
                        "redisPassword",
                        "sentinelPassword",
                        "discoveryPassword",
                        "rpcSecret",
                        "adminToken",
                    )
                }
            )
            value.update(
                user="postgres" if cluster.kind == "postgresql" else "default",
                password=value["postgresPassword"]
                if cluster.kind == "postgresql"
                else value["redisPassword"],
            )
            if cluster.kind == "postgresql" and cluster.profile == "ha":
                value["certificates"] = certificate_bundle([n.address for n in nodes])
            secret = self.secrets.create(
                SYSTEM,
                "Cluster " + cluster.id,
                "Platform-managed credentials",
                [],
                json.dumps(value),
            )
            ctx.request["credentialRef"] = secret.id
            ctx.save()
        return cluster, nodes, json.loads(self.secret(ctx.request["credentialRef"]))

    def apply(self, ctx):
        cluster, nodes, credential = self.prepare(ctx)
        if (
            ctx.request.get("physicalRestore")
            and cluster.kind == "postgresql"
            and not ctx.request.get("sanitized")
        ):
            node = nodes[0]
            bundle = self.bundles.render(cluster, node, nodes, credential)
            compose = json.loads(bundle["files"]["compose.json"])
            compose["services"]["postgres"]["ports"] = [f"127.0.0.1:{node.port}:5432"]
            bundle["files"]["compose.json"] = json.dumps(compose)
            self.agents.call(node, "apply", bundle, ctx, "restore-isolated")
            deadline = time.monotonic() + 120
            while True:
                state = self.agents.call(
                    node,
                    "inspect",
                    {},
                    ctx,
                    "restore-health-" + str(time.monotonic_ns()),
                )
                if any(s.get("health") == "healthy" for s in state["services"]):
                    break
                if time.monotonic() > deadline:
                    raise DomainError("unavailable", "Isolated restore did not start")
                time.sleep(1)
            self.agents.call(
                node,
                "postgres-sanitize",
                {"password": credential["postgresPassword"]},
                ctx,
                "restore-sanitize",
            )
            ctx.request["sanitized"] = True
            ctx.save()
        for node in nodes:
            bundle = self.bundles.render(cluster, node, nodes, credential)
            if (
                ctx.request.get("physicalRestore")
                and cluster.kind == "kv"
                and not ctx.request.get("kvAofEnabled")
            ):
                bundle["files"]["valkey.conf"] = bundle["files"]["valkey.conf"].replace(
                    "appendonly yes", "appendonly no"
                )
            self.agents.call(node, "apply", bundle, ctx, "apply")
        if cluster.kind == "s3":
            self._garage_layout(cluster, nodes, ctx)
        connection_id = ctx.request.get("adminConnectionId")
        if not connection_id:
            timestamp = now()
            serving = [n for n in nodes if n.memberRole == "data"]
            first = serving[0]
            port = first.port + (
                10
                if cluster.kind == "postgresql" and cluster.profile == "ha"
                else 3
                if cluster.kind == "s3"
                else 0
            )
            connection = Connection(
                id=ident("dac"),
                revision=1,
                createdAt=timestamp,
                updatedAt=timestamp,
                clusterId=cluster.id,
                name="Cluster administration",
                purpose="administration",
                host=first.address,
                fallbackHosts=[n.address for n in serving[1:]],
                port=port,
                database="postgres" if cluster.kind == "postgresql" else "admin",
                tlsMode="disable",
                credentialRef=ctx.request["credentialRef"],
                sentinelHosts=[n.address for n in nodes]
                if cluster.kind == "kv" and len(nodes) > 1
                else [],
                sentinelPort=first.port + 1
                if cluster.kind == "kv" and len(nodes) > 1
                else None,
                sentinelName=cluster.id
                if cluster.kind == "kv" and len(nodes) > 1
                else None,
            )
            with ctx.transaction() as records:
                records.catalog.save("connections", connection, new=True)
            connection_id = connection.id
            ctx.request["adminConnectionId"] = connection_id
            ctx.save()
        with ctx.transaction() as records:
            current = records.catalog.one("clusters", cluster.id)
            records.catalog.save(
                "clusters",
                current.model_copy(update={"adminConnectionId": connection_id}),
            )
        self.wait_ready(ctx)
        cluster, nodes = self.context(ctx)
        if (
            ctx.request.get("physicalRestore")
            and cluster.kind == "kv"
            and not ctx.request.get("kvAofEnabled")
        ):
            connection, raw = self._administration(cluster)
            client = self.admin.kv.client(connection, raw)
            try:
                client.config_set("appendonly", "yes")
                deadline = time.monotonic() + 120
                while client.info("persistence").get("aof_rewrite_in_progress"):
                    ctx.check()
                    if time.monotonic() > deadline:
                        raise DomainError(
                            "unavailable", "AOF conversion did not finish"
                        )
                    time.sleep(0.5)
            finally:
                client.close()
                client.connection_pool.disconnect()
            ctx.request["kvAofEnabled"] = True
            ctx.save()
            for node in nodes:
                self.agents.call(
                    node,
                    "apply",
                    self.bundles.render(cluster, node, nodes, credential),
                    ctx,
                    "restore-aof-config",
                )
        with ctx.transaction() as records:
            current = records.catalog.one("clusters", cluster.id)
            records.catalog.save(
                "clusters",
                current.model_copy(
                    update={
                        "phase": "provisioning"
                        if ctx.request.get("isRestore")
                        else "ready",
                        "updatedAt": now(),
                        "lastObservedAt": now(),
                        "capabilities": [
                            "resources.provision",
                            "grants.manage",
                            "backup",
                            "restore",
                        ],
                    }
                ),
            )
            for node in nodes:
                records.save(
                    "nodes",
                    node.model_copy(update={"state": "running", "updatedAt": now()}),
                )
            plan = records.one("plans", ctx.request["planId"])
            existing = any(p.clusterId == cluster.id for p in records.all("policies"))
        if plan.backupTargetIds and not existing:
            self.service.set_policy(
                SYSTEM,
                cluster.id,
                {
                    "enabled": True,
                    "hour": 3,
                    "timezone": "UTC",
                    "keepLast": 3,
                    "targetIds": plan.backupTargetIds,
                },
            )

    def _garage_layout(self, cluster, nodes, ctx):
        identities = []
        for node in nodes:
            status = self.agents.call(
                node,
                "garage",
                {"operation": "GetClusterStatus", "body": None},
                ctx,
                "garage-id",
            )
            own = next(n for n in status["nodes"] if n["isUp"])
            identities.append(own["id"])
        for node in nodes:
            self.agents.call(
                node,
                "garage",
                {
                    "operation": "ConnectClusterNodes",
                    "body": [
                        f"{id}@{n.address}:{n.port + 1}"
                        for id, n in zip(identities, nodes)
                    ],
                },
                ctx,
                "garage-connect",
            )
        layout = self.agents.call(
            nodes[0],
            "garage",
            {"operation": "GetClusterLayout", "body": None},
            ctx,
            "garage-layout",
        )
        if layout["version"] == 0:
            roles = [
                {
                    "id": id,
                    "zone": n.zone,
                    "capacity": n.diskBytes,
                    "tags": [n.instanceId],
                }
                for id, n in zip(identities, nodes)
            ]
            self.agents.call(
                nodes[0],
                "garage",
                {"operation": "UpdateClusterLayout", "body": {"roles": roles}},
                ctx,
                "garage-roles",
            )
            self.agents.call(
                nodes[0],
                "garage",
                {"operation": "ApplyClusterLayout", "body": {"version": 1}},
                ctx,
                "garage-apply",
            )

    def _administration(self, cluster):
        with self.repository.authorization_transaction() as records:
            if not cluster.adminConnectionId:
                raise DomainError("conflict", "Administration connection required")
            connection = records.catalog.one("connections", cluster.adminConnectionId)
        return connection, self.secret(connection.credentialRef)

    def inspect_health(self, ctx, *, measurements=False):
        import threading

        cluster, nodes = self.context(ctx)
        if cluster.adminConnectionId:
            connection, credential = self._administration(cluster)
            if measurements:
                return self.health.inspect(cluster, nodes, connection, credential, measurements=True)
            return self.health.inspect(cluster, nodes, connection, credential)
        resources = self._catalog_resources(cluster.id)
        if not resources:
            return {"healthy": None, "nodes": {}}
        for resource in resources:
            if not resource.readConnectionId:
                return {"healthy": False, "nodes": {}}
            with ctx.read_transaction() as records:
                connection = records.catalog.one(
                    "connections", resource.readConnectionId
                )
            action, request = {
                "postgresql-database": ("introspect", {}),
                "s3-bucket": (
                    "objects.list",
                    {"prefix": "", "cursor": None, "limit": 1},
                ),
                "kv-namespace": (
                    "keys.scan",
                    {"cursor": 0, "pattern": "*", "limit": 1},
                ),
            }[resource.kind]
            self.health.browser.execute(
                connection,
                resource,
                self.secret(connection.credentialRef),
                action,
                request,
                threading.Event(),
            )
        return {"healthy": True, "nodes": {}}

    def _catalog_resources(self, cluster_id):
        with self.repository.authorization_transaction() as records:
            return [
                r
                for r in records.catalog.all("resources")
                if r.clusterId == cluster_id and r.status != "archived"
            ]

    def wait_ready(self, ctx):
        deadline = time.monotonic() + 300
        while True:
            ctx.check()
            try:
                health = self.inspect_health(ctx)
                if health["healthy"]:
                    return health
            except Exception:
                pass
            if time.monotonic() > deadline:
                raise DomainError(
                    "unavailable", "Cluster or replica quorum did not become healthy"
                )
            time.sleep(1)

    def observe(self, ctx):
        try:
            health = self.inspect_health(ctx, measurements=bool(self.metrics))
        except Exception:
            health = {"healthy": False, "nodes": {}}
        with ctx.transaction() as records:
            cluster = records.catalog.one("clusters", ctx.job["clusterId"])
            phase = (
                cluster.phase
                if health["healthy"] is None
                else "ready"
                if health["healthy"]
                else "degraded"
            )
            records.catalog.save(
                "clusters",
                cluster.model_copy(update={"phase": phase, "lastObservedAt": now()}),
            )
            nodes = [node for node in records.all("nodes") if node.clusterId == cluster.id]
            for node in nodes:
                records.save(
                    "nodes",
                    node.model_copy(
                        update={
                            **health["nodes"].get(
                                node.id,
                                {"healthy": False, "observedRole": "unknown"},
                            ),
                            "observedAt": now(),
                        }
                    ),
                )
        if self.metrics:
            self.observe_metrics(cluster, nodes, health)

    def observe_metrics(self, cluster, nodes, health):
        from platform_backend.modules.vps.service import active_host, agent_client

        labels = {"platform_cluster_id": cluster.id, "platform_engine": cluster.kind}
        gauges = health.get("gauges", {}).copy()
        if health["healthy"] is not None:
            gauges["platform_database_up"] = int(health["healthy"])
        self.metrics.emit(labels, gauges, health.get("counters"))
        for node in nodes:
            if node.state != "running":
                continue
            try:
                host, _ = active_host(self.service.store, node.vpsId)
                client = agent_client(self.service.store, host)
                try:
                    usage = client.request("GET", "/v1/data/instances/" + node.instanceId + "/usage")
                finally:
                    client.close()
            except Exception:
                continue
            self.metrics.emit(
                {**labels, "platform_node_id": node.id, "platform_vps_id": node.vpsId},
                {"platform_database_memory_bytes": usage.get("memoryBytes")},
                {"platform_database_cpu_seconds_total": usage.get("cpuSeconds")},
            )

    def stop(self, ctx):
        cluster, nodes = self.context(ctx)
        for node in nodes:
            self.agents.call(node, "stop", {}, ctx, "stop")
        with ctx.transaction() as records:
            current = records.catalog.one("clusters", cluster.id)
            records.catalog.save(
                "clusters",
                current.model_copy(update={"phase": "stopped", "updatedAt": now()}),
            )
            for node in nodes:
                records.save("nodes", node.model_copy(update={"state": "stopped"}))

    def provision_resource(self, ctx):
        with ctx.transaction() as records:
            resource = records.catalog.one("resources", ctx.request["resourceId"])
            cluster = records.catalog.one("clusters", resource.clusterId)
        connection, credential = self._administration(cluster)
        if cluster.kind == "postgresql":
            self.admin.create_database(connection, credential, resource)
        elif cluster.kind == "s3":
            self.admin.garage_bucket(connection, credential, resource)
        for access, field in (
            ("read", "readConnectionId"),
            ("write", "writeConnectionId"),
        ):
            if getattr(resource, field):
                continue
            key = "grant-" + resource.id + "-" + access
            if not ctx.request.get(key):
                timestamp = now()
                grant = ResourceGrant(
                    id=ident("dg"),
                    revision=1,
                    createdAt=timestamp,
                    updatedAt=timestamp,
                    resourceId=resource.id,
                    name="Browser " + access,
                    access=access,
                )
                with ctx.transaction() as records:
                    records.save("grants", grant, new=True)
                ctx.request[key] = grant.id
                ctx.save()
            self.create_grant(ctx, ctx.request[key])
            with ctx.transaction() as records:
                grant = records.one("grants", ctx.request[key])
                current = records.catalog.one("resources", resource.id)
                timestamp = now()
                browser = connection.model_copy(
                    update={
                        "id": ident("dbc"),
                        "purpose": "browsing-" + access,
                        "name": "Browser " + access,
                        "database": resource.name,
                        "port": connection.port + 7
                        if cluster.kind == "s3" and cluster.profile == "replicated"
                        else connection.port - 3
                        if cluster.kind == "s3"
                        else connection.port,
                        "credentialRef": grant.secretRef,
                        "createdAt": timestamp,
                        "updatedAt": timestamp,
                        "revision": 1,
                    }
                )
                records.catalog.save("connections", browser, new=True)
                records.catalog.save(
                    "resources",
                    current.model_copy(
                        update={
                            field: browser.id,
                            "lifecycle": "managed",
                            "revision": current.revision + 1,
                            "updatedAt": timestamp,
                        }
                    ),
                )
        with ctx.transaction() as records:
            current = records.catalog.one("resources", resource.id)
            records.catalog.save(
                "resources", current.model_copy(update={"lifecycle": "managed"})
            )

    def create_grant(self, ctx, grant_id=None):
        id = grant_id or ctx.request["grantId"]
        with ctx.transaction() as records:
            grant = records.one("grants", id)
            if grant.status == "active":
                return
            resource = records.catalog.one("resources", grant.resourceId)
            cluster = records.catalog.one("clusters", resource.clusterId)
        connection, credential = self._administration(cluster)
        key = "login-" + id
        if key not in ctx.request:
            ctx.request[key] = {"login": "u_" + id, "password": secrets.token_hex(32)}
            ctx.save()
        login = ctx.request[key]["login"]
        password = ctx.request[key]["password"]
        if cluster.kind == "postgresql":
            value = self.admin.postgres_grant(
                connection, credential, resource, login, password, grant.access
            )
        elif cluster.kind == "kv":
            value = self.admin.kv_grant(
                connection,
                credential,
                resource,
                login,
                password,
                grant.access,
                allow_scan=grant.name.startswith("Browser "),
            )
        else:
            value = self.admin.garage_grant(
                connection, credential, resource, id, grant.access
            )
        secret = self.secrets.create(
            SYSTEM,
            "Data login " + id,
            "Platform-managed resource credential",
            [],
            json.dumps(value),
        )
        with ctx.transaction() as records:
            current = records.one("grants", id)
            records.save(
                "grants",
                current.model_copy(
                    update={
                        "status": "active",
                        "secretRef": secret.id,
                        "login": value.get("user"),
                        "externalId": value.get("accessKeyId"),
                        "revision": current.revision + 1,
                        "updatedAt": now(),
                    }
                ),
            )

    def revoke_grant(self, ctx):
        with ctx.transaction() as records:
            grant = records.one("grants", ctx.request["grantId"])
            if grant.status == "revoked":
                return
            resource = records.catalog.one("resources", grant.resourceId)
            cluster = records.catalog.one("clusters", resource.clusterId)
        connection, credential = self._administration(cluster)
        self.admin.revoke(connection, credential, resource, grant)
        with ctx.transaction() as records:
            records.save(
                "grants",
                grant.model_copy(
                    update={
                        "status": "revoked",
                        "revision": grant.revision + 1,
                        "updatedAt": now(),
                    }
                ),
            )

    def start(self, ctx, *, before_ready=None):
        cluster, nodes = self.context(ctx)
        for node in nodes:
            self.agents.call(node, "start", {}, ctx, "start")
        self.wait_ready(ctx)
        if before_ready is not None:
            before_ready()
        with ctx.transaction() as records:
            current = records.catalog.one("clusters", cluster.id)
            records.catalog.save(
                "clusters",
                current.model_copy(update={"phase": "ready", "updatedAt": now()}),
            )
            for node in nodes:
                records.save("nodes", node.model_copy(update={"state": "running"}))

    def decommission(self, ctx):
        cluster, nodes = self.context(ctx)
        for node in nodes:
            self.agents.call(
                node,
                "destroy",
                {"deleteData": ctx.request["deleteData"]},
                ctx,
                "destroy",
            )
        with ctx.transaction() as records:
            current = records.catalog.one("clusters", cluster.id)
            records.catalog.save(
                "clusters",
                current.model_copy(
                    update={
                        "phase": "archived",
                        "bindings": [],
                        "revision": current.revision + 1,
                        "updatedAt": now(),
                    }
                ),
            )
            records.catalog.disable_backup_policies(cluster.id)
            for resource in records.catalog.all("resources"):
                if resource.clusterId == cluster.id:
                    records.catalog.save(
                        "resources",
                        resource.model_copy(
                            update={
                                "status": "archived",
                                "bindings": [],
                                "revision": resource.revision + 1,
                                "updatedAt": now(),
                            }
                        ),
                    )
            for node in nodes:
                records.remove("nodes", node.id)
