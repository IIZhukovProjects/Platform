"""Public catalog and access entry points; no HTTP or native database drivers."""

import hashlib
import json
import time
from platform_backend.common.errors import DomainError
from .models import Cluster, Connection, Resource, AccessJob
from .repository import ident, now
from platform_backend.common.cursors import CursorCodec
from . import row_pages

ACTIONS = (
    "data.resource.read",
    "data.content.read",
    "data.content.write",
    "data.content.delete",
    "data.sql.read",
    "data.sql.write",
)


class DataService:
    def __init__(self, repository, encrypt, decrypt, authorize_secret):
        self.repository = repository
        self.encrypt, self.decrypt, self.authorize_secret = (
            encrypt,
            decrypt,
            authorize_secret,
        )

    def _require(self, principal, action, entity):
        principal.require(action, [b.projectId for b in entity.bindings])

    def _scope(self, principal, records, bindings, old=()):
        principal.require("data.bind")
        for binding in [*old, *bindings]:
            principal.require("project.update", [binding.projectId])
        records.validate_scopes(bindings)

    def _public(self, principal, model):
        action = (
            "data.cluster.read" if isinstance(model, Cluster) else "data.resource.read"
        )
        if isinstance(model, Cluster):
            rights = (
                "data.cluster.read",
                "data.cluster.manage",
                "data.cluster.delete",
                "data.bind",
            )
        else:
            rights = ["data.resource.read", "data.resource.manage", "data.bind"]
            if not model.platformInternal or principal.admin:
                if model.readConnectionId:
                    rights += ["data.content.read"]
                    if model.kind == "postgresql-database":
                        rights += ["data.sql.read"]
                if model.writeConnectionId:
                    rights += ["data.content.write", "data.content.delete"]
                    if model.kind == "postgresql-database":
                        rights += ["data.sql.write"]
        return model.model_copy(
            update={
                "bindings": [
                    b for b in model.bindings if principal.allows(action, [b.projectId])
                ],
                "allowedActions": [
                    a
                    for a in rights
                    if principal.allows(a, [b.projectId for b in model.bindings])
                ],
            }
        )

    def _listing(self, principal, records, kind, cluster_id=None):
        values = records.all(kind, cluster_id=cluster_id)
        if kind == "connections":
            return values
        action = "data.cluster.read" if kind == "clusters" else "data.resource.read"
        return [
            self._public(principal, v)
            for v in values
            if principal.allows(action, [b.projectId for b in v.bindings])
        ]

    def listing(self, principal, kind, cluster_id=None):
        if kind == "connections":
            principal.require("data.connection.read")
        with self.repository.read_transaction() as records:
            return self._listing(principal, records, kind, cluster_id)

    def cluster_resources(self, principal, cluster_id):
        # Ownership and the filtered resource read share one short checkout.
        with self.repository.read_transaction() as records:
            cluster = records.one("clusters", cluster_id)
            self._require(principal, "data.cluster.read", cluster)
            return self._listing(principal, records, "resources", cluster_id)

    def get(self, principal, kind, id):
        with self.repository.read_transaction() as records:
            entity = records.one(kind, id)
            if kind == "connections":
                principal.require("data.connection.read")
                return entity
            self._require(
                principal,
                "data.cluster.read" if kind == "clusters" else "data.resource.read",
                entity,
            )
            return self._public(principal, entity)

    def create_cluster(self, principal, values):
        principal.require("data.cluster.create")
        with self.repository.transaction() as records:
            bindings = values.pop("bindings")
            if bindings:
                self._scope(principal, records, bindings)
            timestamp = now()
            cluster = Cluster(
                id=ident("dc"),
                revision=1,
                createdAt=timestamp,
                updatedAt=timestamp,
                **values,
                bindings=bindings,
                phase="draft" if values["management"] == "managed" else "registered",
            )
            records.save("clusters", cluster, new=True)
            records.event(principal.user_id, cluster.id, "cluster.create")
            return self._public(principal, cluster)

    def create_connection(self, principal, values):
        principal.require("data.connection.manage")
        self.authorize_secret(principal, values["credentialRef"])
        with self.repository.transaction() as records:
            cluster = records.one("clusters", values["clusterId"])
            from platform_backend.modules.delivery.suspension import require_mutable_data
            require_mutable_data(records.connection, "clusters", cluster.id, exclusive=True)
            if cluster.phase == "archived":
                raise DomainError(
                    "invalid_input",
                    "Cluster is archived",
                )
            timestamp = now()
            connection = Connection(
                id=ident("dconn"),
                revision=1,
                createdAt=timestamp,
                updatedAt=timestamp,
                **values,
            )
            records.save("connections", connection, new=True)
            records.event(principal.user_id, connection.id, "connection.create")
            return connection

    def _connections(self, records, resource):
        for field, purpose in (
            ("readConnectionId", "browsing-read"),
            ("writeConnectionId", "browsing-write"),
        ):
            id = getattr(resource, field)
            if not id:
                continue
            connection = records.one("connections", id)
            if (
                connection.clusterId != resource.clusterId
                or connection.purpose != purpose
                or connection.database != resource.name
            ):
                raise DomainError(
                    "invalid_input",
                    "Connection must match resource cluster, database and purpose",
                )

    def create_resource(self, principal, cluster_id, values):
        principal.require("data.resource.manage")
        with self.repository.transaction() as records:
            cluster = records.one("clusters", cluster_id)
            from platform_backend.modules.delivery.suspension import require_mutable_data
            require_mutable_data(records.connection, "clusters", cluster.id, exclusive=True)
            if cluster.phase == "archived":
                raise DomainError("conflict", "Cluster is archived")
            expected = {
                "postgresql": "postgresql-database",
                "s3": "s3-bucket",
                "kv": "kv-namespace",
            }[cluster.kind]
            if values["kind"] != expected:
                raise DomainError("invalid_input", "Resource kind must match cluster")
            if any(
                r.clusterId == cluster_id
                and r.name == values["name"]
                and r.status != "archived"
                for r in records.all("resources")
            ):
                raise DomainError(
                    "conflict", "Resource name already registered in cluster"
                )
            if values["kind"] == "kv-namespace":
                import re

                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", values["name"]):
                    raise DomainError(
                        "invalid_input",
                        "KV namespace must be a simple prefix without glob characters",
                    )
            bindings = values.pop("bindings")
            if bindings:
                self._scope(principal, records, bindings)
            timestamp = now()
            resource = Resource(
                id=ident("dr"),
                clusterId=cluster_id,
                revision=1,
                createdAt=timestamp,
                updatedAt=timestamp,
                **values,
                bindings=bindings,
            )
            self._connections(records, resource)
            records.save("resources", resource, new=True)
            records.event(principal.user_id, resource.id, "resource.register")
            return self._public(principal, resource)

    def update(self, principal, kind, id, revision, changes):
        if kind == "resources" and "publicRead" in changes and not principal.admin:
            raise DomainError("forbidden", "Only an administrator can publish a bucket")
        if kind == "resources" and "platformInternal" in changes:
            if not principal.admin:
                raise DomainError("forbidden", "Only an administrator can protect internal data")
            if changes["platformInternal"] is not True:
                raise DomainError("invalid_input", "Platform state can only be marked as protected")
        if set(changes) != {"bindings"}:
            principal.require(
                {
                    "clusters": "data.cluster.manage",
                    "resources": "data.resource.manage",
                    "connections": "data.connection.manage",
                }[kind]
            )
        if "credentialRef" in changes:
            self.authorize_secret(principal, changes["credentialRef"])
        with self.repository.transaction() as records:
            entity = records.one(kind, id)
            from platform_backend.modules.delivery.suspension import require_mutable_data
            require_mutable_data(records.connection, kind, id)
            if kind == "connections":
                require_mutable_data(records.connection, "clusters", entity.clusterId, exclusive=True)
            if entity.revision != revision:
                raise DomainError(
                    "revision_mismatch", "Resource changed; reload before editing"
                )
            if (
                getattr(entity, "phase", None) == "archived"
                or getattr(entity, "status", None) == "archived"
            ):
                raise DomainError("conflict", "Archived resource cannot be edited")
            if kind == "clusters" and changes.get("adminConnectionId"):
                principal.require("data.connection.manage")
                admin = records.one("connections", changes["adminConnectionId"])
                if admin.clusterId != id or admin.purpose != "administration":
                    raise DomainError(
                        "invalid_input",
                        "Administration connection must belong to this cluster",
                    )
            if "bindings" in changes:
                self._scope(principal, records, changes["bindings"], entity.bindings)
            updated = type(entity).model_validate(
                {
                    **entity.model_dump(),
                    **changes,
                    "revision": revision + 1,
                    "updatedAt": now(),
                }
            )
            if kind == "resources":
                if entity.publicRead and "readConnectionId" in changes and not principal.admin:
                    raise DomainError("forbidden", "Only an administrator can change a public bucket connection")
                if updated.publicRead and (
                    updated.kind != "s3-bucket" or updated.platformInternal or not updated.readConnectionId
                ):
                    raise DomainError("invalid_input", "Public reading requires an S3 bucket with a read connection")
                self._connections(records, updated)
            if kind == "connections":
                if not principal.admin and any(
                    item.status != "archived" and item.publicRead
                    for item in records.resources_using_read_connection(id)
                ):
                    raise DomainError("forbidden", "Only an administrator can change a public bucket connection")
                updated = updated.model_copy(
                    update={"status": "unchecked", "lastCheckedAt": None}
                )
            records.save(kind, updated)
            records.event(principal.user_id, id, kind + ".update")
            return (
                updated if kind == "connections" else self._public(principal, updated)
            )

    def archive(self, principal, kind, id, revision):
        principal.require(
            "data.cluster.delete" if kind == "clusters" else "data.resource.manage"
        )
        with self.repository.transaction() as records:
            entity = records.one(kind, id)
            from platform_backend.modules.delivery.suspension import require_mutable_data
            require_mutable_data(records.connection, kind, id)
            if kind == "connections":
                require_mutable_data(records.connection, "clusters", entity.clusterId, exclusive=True)
            if entity.revision != revision:
                raise DomainError(
                    "revision_mismatch", "Resource changed; reload before editing"
                )
            if kind == "clusters" and any(
                r.clusterId == id and r.status != "archived"
                for r in records.all("resources")
            ):
                raise DomainError("conflict", "Archive dependent resources first")
            if kind == "clusters" and records.has_instances(id):
                raise DomainError(
                    "conflict", "Decommission managed instances before archiving"
                )
            ids = (
                [id]
                if kind == "resources"
                else [r.id for r in records.all("resources") if r.clusterId == id]
            )
            if records.backup_consumers(ids):
                raise DomainError(
                    "conflict",
                    "Archive backup destinations before removing their S3 resource",
                )
            if kind == "clusters":
                records.disable_backup_policies(id)
            field = "phase" if kind == "clusters" else "status"
            records.save(
                kind,
                entity.model_copy(
                    update={
                        field: "archived",
                        "bindings": [],
                        "revision": revision + 1,
                        "updatedAt": now(),
                    }
                ),
            )
            records.event(principal.user_id, id, kind + ".archive")

    def authorize_job(self, principal, job, records, *, job_row=None):
        resource = records.one("resources", job.resourceId)
        from platform_backend.modules.vps.migration_authority import require_cluster_authority
        require_cluster_authority(records.connection, resource.clusterId)
        cluster = records.one("clusters", resource.clusterId)
        if resource.status == "archived" or cluster.phase == "archived":
            raise DomainError("conflict", "Data resource is archived")
        if cluster.management == "managed" and cluster.phase not in (
            "ready",
            "degraded",
        ):
            raise DomainError("conflict", "Managed cluster is not ready")
        self._require(principal, "data.resource.read", resource)
        if resource.platformInternal and not principal.admin:
            raise DomainError("forbidden", "Platform state is restricted to administrators")
        if job.action == "query":
            self._require(
                principal, "data.sql.write" if job.write else "data.sql.read", resource
            )
        elif job.action == 'keys.mutate':
            if not job.write:
                raise DomainError('unavailable', 'Invalid KV mutation job context')
            permission = job.requiredPermission
            if permission is None:
                # Old jobs did not retain the operation after input cleanup.
                # Preserve write authorization; uncertain completed jobs also
                # require delete rather than weakening a legacy delete check.
                self._require(principal, 'data.content.write', resource)
                row = job_row if job_row is not None else records.job_row(job.id)
                request = self.decrypt(row['input']) if row['input'] else None
                if request is not None and request.get('jobId') != job.id:
                    raise DomainError('unavailable', 'Invalid request context')
                operation = request['request'].get('operation') if request else None
                if operation != 'replace':
                    self._require(principal, 'data.content.delete', resource)
            else:
                self._require(principal, permission, resource)
        else:
            self._require(
                principal,
                "data.content.write" if job.write else "data.content.read",
                resource,
            )
        return resource

    def submit(self, principal, resource_id, action, payload, key):
        if principal.user_id == "service:control" and not (
            principal.admin is True and principal.session_id is None
        ):
            raise DomainError("forbidden", "Reserved control actor requires trusted control authentication")
        if action == 'rows':
            payload = dict(payload)
            # Keep the digest of requests from older API versions, including when
            # a new client supplies an explicit null cursor.
            if payload.get('cursor') is None:
                payload.pop('cursor', None)
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        cursor = payload.pop('cursor', None) if action == 'rows' else None
        if cursor is not None and payload.get('after') is not None:
            raise DomainError('invalid_input', 'Use cursor or after, not both')
        # Validated inputs are encrypted; idempotency digest uses the plaintext only in memory.
        write = (
            bool(payload.get("write"))
            or action in ("mutations", "objects.mutate", "keys.mutate")
            or (action == "objects.transfer" and payload.get("method") == "upload")
        )
        digest = hashlib.sha256((resource_id + action + encoded).encode()).hexdigest()
        idem = hashlib.sha256((principal.user_id + ":" + key).encode()).hexdigest()
        with self.repository.transaction() as records:
            timestamp = now()
            job = AccessJob(
                id=ident("daj"),
                resourceId=resource_id,
                actorId=principal.user_id,
                action=action,
                write=write,
                requiredPermission=('data.content.delete' if payload.get('operation') == 'delete'
                    else 'data.content.write') if action == 'keys.mutate' else None,
                status="queued",
                requestedAt=timestamp,
            )
            resource = self.authorize_job(principal, job, records)
            families = {
                "postgresql-database": {"introspect", "query", "rows", "mutations"},
                "s3-bucket": {
                    "objects.list",
                    "objects.preview",
                    "objects.mutate",
                    "objects.transfer",
                },
                "kv-namespace": {"keys.scan", "keys.read", "keys.mutate"},
            }
            if action not in families[resource.kind]:
                raise DomainError(
                    "invalid_input", "Operation does not match resource kind"
                )
            if (
                action in ("objects.mutate", "keys.mutate")
                and payload.get("operation") == "delete"
            ):
                self._require(principal, "data.content.delete", resource)
            if action == "mutations" and any(
                m["operation"] == "delete" for m in payload["changes"]
            ):
                self._require(principal, "data.content.delete", resource)
            connection_id = (
                resource.writeConnectionId if write else resource.readConnectionId
            )
            if not connection_id:
                raise DomainError(
                    "conflict", "Configure a connection for the requested purpose"
                )
            old = records.idempotent(idem, digest)
            if old:
                return old
            connection = records.one('connections', connection_id)
            rows_context = row_pages.context(resource, connection, payload) if action == 'rows' else None
            if cursor is not None:
                payload['after'] = row_pages.resume(
                    CursorCodec(self.encrypt, self.decrypt), cursor, principal, rows_context,
                )
            encrypted = self.encrypt(
                {
                    "jobId": job.id,
                    "resourceRevision": resource.revision,
                    "connectionId": connection_id,
                    "connectionRevision": connection.revision,
                    "request": payload,
                    **({"rowsContext": rows_context} if rows_context is not None else {}),
                }
            )
            records.enqueue(job, encrypted, idem, digest)
            records.event(principal.user_id, resource_id, "access.request", job.id)
            return job

    def job(self, principal, id, result=False, offset=0, limit=200):
        with self.repository.read_transaction() as records:
            # Use one version of the row for legacy request authorization and
            # the result, since the worker replaces input with result on commit.
            row = records.job_row(id, include_result=result)
            job = AccessJob.model_validate_json(row["payload"])
            if principal.user_id != job.actorId and not principal.admin:
                raise DomainError("forbidden", "Job belongs to another user")
            self.authorize_job(principal, job, records, job_row=row)
            if not result:
                return job
            if not row["result"] or (row["expires"] or 0) < time.time():
                raise DomainError("not_found", "Result unavailable or expired")
            data = self.decrypt(row["result"])
            if data.pop("jobId", None) != id:
                raise DomainError("unavailable", "Invalid result context")
            connection_context = data.pop("_connection", None)
            if job.action == "objects.transfer" and data.get("method") in (
                "GET",
                "PUT",
            ):
                data["url"] = (
                    "/api/v1/data-access-jobs/"
                    + id
                    + ("/download" if data["method"] == "GET" else "/upload")
                )
            if job.action == 'rows' and 'rows' in data:
                return row_pages.present(
                    CursorCodec(self.encrypt, self.decrypt), principal, data,
                    connection_context, offset, limit,
                )
            if "rows" in data:
                rows = data["rows"]
                data["rows"] = rows[offset : offset + limit]
                data["nextOffset"] = (
                    offset + limit if offset + limit < len(rows) else None
                )
            return data

    def cancel(self, principal, id):
        with self.repository.transaction() as records:
            job = records.job(id)
            if principal.user_id != job.actorId and not principal.admin:
                raise DomainError("forbidden", "Job belongs to another user")
            self.authorize_job(principal, job, records)
            if job.status == "queued":
                job = job.model_copy(
                    update={"status": "cancelled", "finishedAt": now()}
                )
                records.save_job(job, input=None)
            elif job.status == "running":
                job = job.model_copy(update={"status": "cancel-requested"})
                records.save_job(job)
            return job

    def audit(self, principal):
        principal.require("data.audit.read")
        with self.repository.read_transaction() as records:
            return records.events()

    def transfer(self, principal, id, method):
        from urllib.parse import urlsplit

        with self.repository.transaction() as records:
            job = records.job(id)
            if job.actorId != principal.user_id and not principal.admin:
                raise DomainError("forbidden", "Transfer belongs to another user")
            resource = self.authorize_job(principal, job, records)
            if job.action != "objects.transfer" or job.status != "succeeded":
                raise DomainError("conflict", "Transfer is not prepared")
            row = records.job_row(id)
            if not row["result"] or (row["expires"] or 0) < time.time():
                raise DomainError("not_found", "Transfer expired")
            data = self.decrypt(row["result"])
            if data.get("jobId") != id or data.get("method") != method:
                raise DomainError(
                    "invalid_input", "Transfer method does not match prepared operation"
                )
            context = data["_connection"]
            connection = records.one("connections", context["id"])
            if connection.revision != context["revision"]:
                raise DomainError(
                    "conflict", "Connection changed; generate a new transfer"
                )
            if (now() - job.finishedAt).total_seconds() > data.get("expiresIn", 600):
                raise DomainError("not_found", "Signed transfer expired")
            parsed = urlsplit(data["url"])
            if (
                parsed.hostname not in [connection.host, *connection.fallbackHosts]
                or parsed.port != connection.port
            ):
                raise DomainError(
                    "forbidden", "Transfer endpoint differs from its connection"
                )
            return {
                "url": data["url"],
                "headers": data.get("headers") or {},
                "limit": context["maxBytes"],
                "verifyTLS": connection.tlsMode == "verify-full",
                "resourceId": resource.id,
            }


from .access import AccessWorker as AccessWorker

from .infrastructure import InfrastructureService as InfrastructureService

from .infra_worker import InfrastructureWorker as InfrastructureWorker
