"""Resolve and provision the declared logical resources on explicitly selected clusters."""

import hashlib
import json
import time
from urllib.parse import quote

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.administration import NativeAdministration
from platform_backend.modules.data.catalog import Resource, Scope
from platform_backend.modules.data.repository import ident, now
from platform_backend.modules.identity.permissions import Principal
from sqlalchemy.engine import URL

SYSTEM = Principal("service:delivery", True)
KINDS = {
    "postgres": ("postgresql", "postgresql-database"),
    "s3": ("s3", "s3-bucket"),
    "kv": ("kv", "kv-namespace"),
}
ACCESS_WRITE = {"read-write", "write"}


def matches(binding, app, env, service=None):
    return binding.projectId == app.projectId and all(
        actual is None or actual == expected
        for actual, expected in (
            (binding.applicationId, app.id),
            (binding.environmentId, env.id),
            (binding.serviceId, service),
        )
    )


class Resources:
    def __init__(self, data, infrastructure, secrets, networks):
        self.data, self.infrastructure, self.secrets = data, infrastructure, secrets
        self.admin = NativeAdministration(networks)

    def selection(self, app, env, config, manifest, kind, dependency, service):
        cluster_kind, resource_kind = KINDS[kind]
        key = dependency.resource
        binding_key = key + ("/" + dependency.database if dependency.database else "")
        selected = config.resources.get(binding_key) or config.resources.get(key)
        if not selected:
            raise DomainError(
                "conflict", f"Select a cluster or resource for {binding_key}"
            )
        # IDs are allocated in separate data catalog namespaces.
        if selected.startswith("dr_"):
            resource = self.data.get(SYSTEM, "resources", selected)
            cluster = self.data.get(SYSTEM, "clusters", resource.clusterId)
            if (
                resource.kind != resource_kind
                or resource.status != "registered"
                or not any(
                    matches(binding, app, env, service) for binding in resource.bindings
                )
            ):
                raise DomainError(
                    "conflict",
                    f"{binding_key}: resource is outside the deployment scope",
                )
        else:
            resource = None
            cluster = self.data.get(SYSTEM, "clusters", selected)
            if not any(
                matches(binding, app, env, service) for binding in cluster.bindings
            ):
                raise DomainError(
                    "conflict",
                    f"{binding_key}: cluster is outside the deployment scope",
                )
            if cluster.management != "managed":
                raise DomainError(
                    "conflict",
                    f"{binding_key}: select a scoped resource for an external cluster",
                )
        if cluster.kind != cluster_kind or cluster.phase not in {"ready", "registered"}:
            raise DomainError(
                "conflict", f"{binding_key}: cluster is incompatible or unavailable"
            )
        if kind == "postgres" and not cluster.adminConnectionId:
            raise DomainError(
                "conflict",
                f"{binding_key}: PostgreSQL administration access is missing",
            )
        definition = manifest.resources.get(key)
        if not definition:
            raise DomainError(
                "invalid_input", f"{binding_key}: logical resource is not declared"
            )
        database = (definition.get("databases") or {}).get(dependency.database)
        if kind == "postgres" and not database:
            raise DomainError(
                "invalid_input", f"{binding_key}: logical database is not declared"
            )
        return cluster, resource, resource_kind, database

    def provision(self, actor, app, env, cluster, resource, kind, database, key, check):
        if resource is not None:
            return resource
        suffix = hashlib.sha256(f"{env.id}/{key}".encode()).hexdigest()[:14]
        if kind == "postgresql-database":
            name = database["name"][:45] + "_" + suffix
        else:
            name = "app-" + suffix
        # One catalog lock protects the lookup and registration across worker replicas.
        with self.data.repository.transaction() as records:
            candidates = [
                r
                for r in records.all("resources")
                if r.clusterId == cluster.id
                and r.name == name
                and r.status == "registered"
            ]
            if candidates:
                resource = candidates[0]
                if not any(matches(binding, app, env) for binding in resource.bindings):
                    raise DomainError(
                        "conflict", "Generated resource name is already allocated"
                    )
            else:
                timestamp = now()
                resource = Resource(
                    id=ident("dr"),
                    revision=1,
                    createdAt=timestamp,
                    updatedAt=timestamp,
                    clusterId=cluster.id,
                    kind=kind,
                    name=name,
                    lifecycle="managed",
                    bindings=[
                        Scope(
                            projectId=app.projectId,
                            applicationId=app.id,
                            environmentId=env.id,
                        )
                    ],
                )
                records.save("resources", resource, new=True)
                records.event(actor.user_id, resource.id, "resource.register")
        if not resource.readConnectionId or not resource.writeConnectionId:
            for attempt in range(3):
                job = self.infrastructure.request(
                    actor,
                    cluster.id,
                    "provision-resource",
                    {"resourceId": resource.id},
                    f"delivery-resource-{resource.id}-{attempt}",
                )
                try:
                    self.wait(job.id, check)
                    break
                except DomainError as exc:
                    if exc.code != "conflict" or attempt == 2:
                        raise
        return self.data.get(SYSTEM, "resources", resource.id)

    def existing(self, app, env, service, cluster, resource, kind, database, key):
        """Resolve an already provisioned binding; relocation never creates data."""
        if resource is None:
            suffix = hashlib.sha256(f"{env.id}/{key}".encode()).hexdigest()[:14]
            name = database["name"][:45] + "_" + suffix if kind == "postgresql-database" else "app-" + suffix
            with self.data.repository.read_transaction() as records:
                found = [r for r in records.all("resources") if r.clusterId == cluster.id and r.name == name]
            if len(found) != 1:
                raise DomainError("conflict", "Relocation requires the existing provisioned resource")
            resource = found[0]
        if (resource.clusterId != cluster.id or resource.kind != kind or resource.status != "registered"
                or not any(matches(binding, app, env, service) for binding in resource.bindings)
                or not resource.readConnectionId or not resource.writeConnectionId):
            raise DomainError("conflict", "Relocation resource is missing, unready or outside scope")
        self.existing_versions(cluster, resource)
        return resource

    def existing_versions(self, cluster, resource):
        connections = [self.data.get(SYSTEM, "connections", identity)
            for identity in (resource.readConnectionId, resource.writeConnectionId)]
        if any(c.clusterId != cluster.id or c.status == "failed" for c in connections):
            raise DomainError("conflict", "Relocation requires existing ready resource connections")
        return [resource.id, resource.revision, *[c.model_dump(mode="json") for c in connections]]

    def wait(self, identity, check):
        deadline = time.monotonic() + 360
        while time.monotonic() < deadline:
            check()
            with self.infrastructure.repository.transaction() as records:
                job = records.job(identity)
            if job["status"] == "succeeded":
                return
            if job["status"] == "failed":
                raise DomainError(
                    "conflict",
                    "Data provisioning failed, inspect data infrastructure job "
                    + identity,
                )
            if job["status"] not in {"queued", "running"}:
                raise DomainError(
                    "unavailable", "Data provisioning outcome unknown: " + identity
                )
            time.sleep(0.5)
        raise DomainError(
            "unavailable", "Data provisioning is still in progress: " + identity
        )

    def grant(self, actor, app, env, service, cluster, resource, kind, access, check):
        conn_id = (
            resource.writeConnectionId
            if access in ACCESS_WRITE
            else resource.readConnectionId
        )
        if not conn_id:
            raise DomainError("conflict", "Scoped data connection is missing")
        connection = self.data.get(SYSTEM, "connections", conn_id)
        if cluster.kind == "s3" and cluster.engine != "garage":
            credential = json.loads(
                self.secrets.reveal(SYSTEM, connection.credentialRef)["value"]
            )
        else:
            key = hashlib.sha256(
                f"{app.id}/{env.id}/{service}/{resource.id}/{access}".encode()
            ).hexdigest()
            grant, job = self.infrastructure.grant(
                actor,
                resource.id,
                "Workload " + key[:24],
                "write" if access in ACCESS_WRITE else "read",
                "delivery-grant-" + key,
            )
            self.wait(job.id, check)
            with self.infrastructure.repository.transaction() as records:
                grant = records.one("grants", grant.id)
            credential = json.loads(
                self.secrets.reveal(SYSTEM, grant.secretRef)["value"]
            )
        if kind == "postgres":
            return {"DATABASE_URL": postgres_url(connection, resource, credential)}
        if kind == "s3":
            return {
                "S3_ENDPOINT_URL": (
                    "http" if connection.tlsMode == "disable" else "https"
                )
                + f"://{connection.host}:{connection.port}",
                "S3_REGION": connection.region,
                "S3_BUCKET": resource.name,
                "S3_ACCESS_KEY_ID": credential["accessKeyId"],
                "S3_SECRET_ACCESS_KEY": credential["secretAccessKey"],
            }
        return {
            "KV_URL": f"redis://{quote(credential['user'], safe='')}:{quote(credential['password'], safe='')}@{connection.host}:{connection.port}/0",
            "KV_PREFIX": resource.name + ":",
        }

    def migration(self, cluster, resource, operation, action):
        connection = self.data.get(SYSTEM, "connections", cluster.adminConnectionId)
        credential = self.secrets.reveal(SYSTEM, connection.credentialRef)["value"]
        return self.admin.run_schema_migration(
            connection, credential, resource, operation, action
        )


def postgres_url(connection, resource, credential, *, role=None):
    query = {
        "ssl": {
            "disable": "disable",
            "require": "require",
            "verify-full": "verify-full",
        }[connection.tlsMode]
    }
    if connection.fallbackHosts:
        query["host"] = tuple(
            f"{host}:{connection.port}"
            for host in [connection.host, *connection.fallbackHosts]
        )
        query["target_session_attrs"] = "read-write"
    if role:
        query["options"] = role
    return URL.create(
        "postgresql+asyncpg",
        username=credential["user"],
        password=credential["password"],
        host=None if connection.fallbackHosts else connection.host,
        port=None if connection.fallbackHosts else connection.port,
        database=resource.name,
        query=query,
    ).render_as_string(hide_password=False)
