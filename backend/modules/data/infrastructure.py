"""Placement approval, shared infrastructure operations and daily backup scheduling."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from croniter import croniter
from platform_backend.common.errors import DomainError
from .models import (
    NodeAssignment,
    DeploymentPlan,
    InfrastructureJob,
    BackupTarget,
    BackupPolicy,
    ResourceGrant,
)
from .repository import ident, now
from .infra_repository import public_job
from .placement_ports import free_blocks


class DecommissionBlocked(DomainError):
    def __init__(self, message, operation_id=None):
        super().__init__("conflict", message)
        self.operation_id = operation_id


def placement_hash(body, hosts):
    # Reject a silent downgrade to legacy checks between planning and approval.
    # Do not freeze unrelated ports or expose the observation in the plan API.
    sampled = sorted(h["id"] for h in hosts if "dataPortBlocks" in json.loads(h["observation"]))
    if sampled:
        body = {**body, "listenerChecks": sampled}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def next_backup(hour, zone):
    try:
        local = now().astimezone(ZoneInfo(zone))
    except ZoneInfoNotFoundError:
        raise DomainError("invalid_input", "Unknown backup timezone") from None
    return (
        croniter(f"0 {hour} * * *", local).get_next(datetime).astimezone(timezone.utc)
    )


class InfrastructureService:
    def __init__(self, repository, data, store):
        self.repository, self.data, self.store = repository, data, store

    def relocation_preflight(self, principal, cluster_id, request, *, preview=True):
        from .relocation import preflight, check_agent_capabilities
        with self.repository.transaction() as records:
            source, destination = preflight(self, principal, cluster_id, request, records, preview=preview)
        footprint = check_agent_capabilities(self.store, source, destination)
        return {"source": source.model_dump(mode="json"), "destination": destination.model_dump(mode="json"), "footprint": footprint,
                "reservation": {"disk": max(source.diskBytes, footprint["targetStagingMaxBytes"])}}

    def request_relocation(self, principal, cluster_id, request, key):
        from .relocation import request_relocation
        return request_relocation(self, principal, cluster_id, request, key)

    def _visible(self, principal, records, cluster_id, action="data.cluster.read"):
        cluster = records.catalog.one("clusters", cluster_id)
        self.data._require(principal, action, cluster)
        return cluster

    def _enqueue(self, records, actor, cluster, action, request, key):
        digest = hashlib.sha256(
            json.dumps(
                [cluster.id, action, request], sort_keys=True, default=str
            ).encode()
        ).hexdigest()
        idem = hashlib.sha256((actor + ":" + key).encode()).hexdigest()
        old = None if actor == "service:observe" else records.by_key(idem)
        if old:
            if old["digest"] != digest:
                raise DomainError(
                    "conflict", "Idempotency-Key belongs to another operation"
                )
            return public_job(old)
        for node in records.all("nodes"):
            if node.clusterId == cluster.id:
                host = self.store.host(node.vpsId, connection=records.connection)
                if host and json.loads(host["public"]).get("migrationId"):
                    from platform_backend.modules.vps.migration_authority import require_scheduling_authority
                    require_scheduling_authority(host)
        current = records.catalog.one("clusters", cluster.id)
        generation = current.generation + 1
        updated = current.model_copy(update={"generation": generation})
        records.catalog.save("clusters", updated)
        timestamp = now()
        job = InfrastructureJob(
            id=ident("dij"),
            revision=1,
            createdAt=timestamp,
            updatedAt=timestamp,
            clusterId=cluster.id,
            actorId=actor,
            action=action,
            status="queued",
            requestedAt=timestamp,
            generation=generation,
        )
        payload = {
            **job.model_dump(mode="json"),
            "idem": idem,
            "digest": digest,
            "request": self.store.encrypt({"jobId": job.id, **request}),
        }
        records.save_job(payload, new=True)
        if actor != "service:observe":
            records.catalog.event(actor, cluster.id, "infra.request", job.id)
        return job

    def target(self, principal, values):
        principal.require("data.backup-target.manage")
        kind = values.get("kind", "vps")
        if kind == "vps":
            host = self.store.host(values.get("vpsId"))
            if not host or host["status"] != "ready":
                raise DomainError(
                    "conflict", "Backup target requires a ready managed VPS"
                )
        credential = None
        if kind == "s3":
            # SecretService uses the catalog lock too: never call it from our transaction.
            with self.repository.transaction() as records:
                resource = records.catalog.one("resources", values["resourceId"])
                self.data._require(principal, "data.content.write", resource)
                self.data._require(principal, "data.content.read", resource)
                if resource.kind != "s3-bucket" or not resource.writeConnectionId:
                    raise DomainError(
                        "invalid_input",
                        "S3 destination requires a bucket write connection",
                    )
                connection = records.catalog.one(
                    "connections", resource.writeConnectionId
                )
                credential = (
                    resource.revision,
                    connection.id,
                    connection.revision,
                    connection.credentialRef,
                )
            self.data.authorize_secret(principal, credential[3])
        with self.repository.transaction() as records:
            if kind == "s3":
                resource = records.catalog.one("resources", values["resourceId"])
                self.data._require(principal, "data.content.write", resource)
                self.data._require(principal, "data.content.read", resource)
                if (
                    resource.kind != "s3-bucket"
                    or resource.status == "archived"
                    or not resource.writeConnectionId
                ):
                    raise DomainError(
                        "invalid_input",
                        "S3 destination requires an active bucket and write connection",
                    )
                connection = records.catalog.one(
                    "connections", resource.writeConnectionId
                )
                if credential != (
                    resource.revision,
                    connection.id,
                    connection.revision,
                    connection.credentialRef,
                ):
                    raise DomainError(
                        "conflict", "Backup bucket connection changed; retry"
                    )
            if any(
                t.kind == kind
                and t.status == "active"
                and (
                    (
                        kind == "vps"
                        and t.vpsId == values.get("vpsId")
                        and t.directory == values["directory"]
                    )
                    or (
                        kind == "s3"
                        and t.resourceId == values.get("resourceId")
                        and t.prefix == values.get("prefix", "platform-backups")
                    )
                )
                for t in records.all("targets")
            ):
                raise DomainError("conflict", "Backup target already exists")
            timestamp = now()
            model = BackupTarget(
                id=ident("bt"),
                revision=1,
                createdAt=timestamp,
                updatedAt=timestamp,
                **values,
            )
            return records.save("targets", model, new=True)

    def _validate_targets(self, records, cluster, targets):
        for target in targets:
            if target.status != "active":
                raise DomainError("conflict", "Backup target is archived")
            if target.kind == "s3":
                resource = records.catalog.one("resources", target.resourceId)
                if resource.clusterId == cluster.id:
                    raise DomainError(
                        "invalid_input", "S3 cannot back itself up into its own cluster"
                    )
                if resource.status == "archived" or not resource.writeConnectionId:
                    raise DomainError("conflict", "Backup bucket is unavailable")

    def _backup_warnings(self, records, cluster, targets):
        source_hosts = {
            n.vpsId for n in records.all("nodes") if n.clusterId == cluster.id
        }
        warnings = []
        seen = set()
        for target in targets:
            if target.kind == "vps":
                hosts = {target.vpsId}
            else:
                resource = records.catalog.one("resources", target.resourceId)
                hosts = {
                    n.vpsId
                    for n in records.all("nodes")
                    if n.clusterId == resource.clusterId
                }
            if source_hosts & hosts:
                warnings.append(
                    "Backup destination "
                    + target.id
                    + " shares a VPS with data; loss of that VPS can lose both"
                )
            if seen & hosts:
                warnings.append(
                    "Backup destinations share VPS storage and are not independent failure domains"
                )
            seen.update(hosts)
        return warnings

    def _capacity(self, host, nodes, request):
        public = json.loads(host["public"])
        if public.get("migrationId"):
            from platform_backend.modules.vps.migration_authority import require_scheduling_authority
            require_scheduling_authority(host)
        observation = json.loads(host["observation"])
        if (
            host["status"] != "ready"
            or public.get("maintenance")
            or public.get("schedulingEnabled") is False
        ):
            return False
        observed = observation.get("observedAt", 0)
        if isinstance(observed, str):
            try:
                observed = datetime.fromisoformat(
                    observed.replace("Z", "+00:00")
                ).timestamp()
            except ValueError:
                return False
        if time.time() - observed > 90:
            return False
        owned = [n for n in nodes if n.vpsId == host["id"]]
        pending = [n for n in owned if n.state != "running"]
        cpu = observation.get("cpu", {})
        memory = observation.get("memory", {})
        disk = observation.get("disk", {})
        available_cpu = min(
            cpu.get("cores", 0) - sum(n.cpu for n in owned),
            cpu.get("cores", 0) * (1 - cpu.get("usageRatio", 1))
            - sum(n.cpu for n in pending),
        )
        available_ram = min(
            memory.get("totalBytes", 0) - sum(n.memoryBytes for n in owned),
            memory.get("availableBytes", 0) - sum(n.memoryBytes for n in pending),
        )
        available_disk = min(
            disk.get("totalBytes", 0) - sum(n.diskBytes for n in owned),
            disk.get("freeBytes", 0) - sum(n.diskBytes for n in pending),
        )
        return (
            available_cpu >= request["cpu"]
            and available_ram >= request["memoryBytes"] * 1.1
            and available_disk >= request["diskBytes"] * 2
        )

    def plan(self, principal, cluster_id, request):
        principal.require("data.cluster.manage")
        with self.repository.transaction() as records:
            cluster = records.catalog.one("clusters", cluster_id)
            if cluster.management != "managed" or cluster.phase not in (
                "draft",
                "failed",
                "stopped",
            ):
                raise DomainError(
                    "conflict",
                    "Placement requires an unprovisioned or stopped managed cluster",
                )
            if any(n.clusterId == cluster_id for n in records.all("nodes")):
                raise DomainError(
                    "conflict",
                    "Existing volumes must be explicitly retained; changing placement is not implicit",
                )
            targets = [records.one("targets", id) for id in request["backupTargetIds"]]
            self._validate_targets(records, cluster, targets)
            if any(t.status != "active" for t in targets):
                raise DomainError("conflict", "Backup target is archived")
            hosts = self.store.list_hosts(connection=records.connection)
            existing = records.all("nodes")
            connections = records.catalog.all("connections")
            target_vps = {t.vpsId for t in targets if t.kind == "vps"}
            witness_id = request.get("witnessVpsId")
            if witness_id and (cluster.kind != "postgresql" or cluster.profile != "ha"
                    or len(request["vpsIds"]) != 2 or witness_id in request["vpsIds"]):
                raise DomainError("invalid_input", "A witness requires PostgreSQL HA with two distinct data VPS")
            count = 2 if witness_id else 1 if cluster.profile == "single" else 3
            if request["vpsIds"] and len(request["vpsIds"]) != count:
                raise DomainError("invalid_input", "VPS count does not match profile")
            candidates = []
            available = {}
            for host in hosts:
                public = json.loads(host["public"])
                zone = (public.get("labels") or {}).get("zone") or (
                    public.get("region") or {}
                ).get("code", "unknown")
                if request.get("zone") and zone != request["zone"]:
                    continue
                if request["vpsIds"] and host["id"] not in request["vpsIds"]:
                    continue
                if self._capacity(host, existing, request):
                    available[host["id"]] = free_blocks(host, existing, connections)
                    if available[host["id"]]:
                        candidates.append((host, zone))
            candidates.sort(
                key=lambda item: (
                    item[0]["id"] not in target_vps,
                    json.loads(item[0]["observation"])
                    .get("memory", {})
                    .get("availableBytes", 0),
                ),
                reverse=True,
            )
            selected = candidates[:count]
            if len(selected) != count:
                raise DomainError(
                    "conflict",
                    "Not enough fresh ready VPS capacity outside backup targets",
                )
            if witness_id:
                witness = next((h for h in hosts if h["id"] == witness_id), None)
                sizing = {"cpu": 0.15, "memoryBytes": 268435456, "diskBytes": 1073741824}
                if witness is None or not self._capacity(witness, existing, sizing):
                    raise DomainError("conflict", "Witness requires fresh ready VPS capacity")
                public = json.loads(witness["public"])
                zone = (public.get("labels") or {}).get("zone") or (public.get("region") or {}).get("code", "unknown")
                selected.append((witness, zone))
                available[witness_id] = free_blocks(witness, existing, connections)
            common = set.intersection(*(available[host["id"]] for host, _ in selected))
            port = min(common, default=None)
            if port is None:
                raise DomainError("conflict", "No free data port block")
            timestamp = now()
            assignments = []
            for index, (host, zone) in enumerate(selected):
                assignments.append(
                    NodeAssignment(
                        id=ident("dn"),
                        revision=1,
                        createdAt=timestamp,
                        updatedAt=timestamp,
                        clusterId=cluster_id,
                        vpsId=host["id"],
                        address=host["mesh_ip"],
                        instanceId=cluster_id + "-" + str(index),
                        zone=zone,
                        port=port,
                        memberRole="witness" if host["id"] == witness_id else "data",
                        cpu=0.15 if host["id"] == witness_id else request["cpu"],
                        memoryBytes=268435456 if host["id"] == witness_id else request["memoryBytes"],
                        diskBytes=1073741824 if host["id"] == witness_id else request["diskBytes"],
                    )
                )
            warnings = []
            if any("dataPortBlocks" not in json.loads(h["observation"]) for h, _ in selected):
                warnings.append("Legacy agent lacks TCP listener data. Verify the selected port block before approval.")
            data_assignments = [n for n in assignments if n.memberRole == "data"]
            if count > 1 and len({n.zone for n in data_assignments}) < count:
                warnings.append(
                    "Replicas share a zone; regional failure can affect all nodes"
                )
            if witness_id:
                warnings.append("Witness stores election metadata only, not PostgreSQL data")
                warnings.append("Two-data-node synchronous mode can temporarily continue with one durable copy when a replica is unavailable")
            if cluster.kind in ("postgresql", "kv") and count > 1 and not witness_id:
                warnings.append(
                    "Asynchronous replication can lose recent writes during failover"
                )
            if cluster.kind == "postgresql" and count > 1:
                warnings.append(
                    "Patroni watchdog uses automatic mode; hardware fencing depends on VPS support"
                )
            if any(n.vpsId in target_vps for n in assignments):
                warnings.append(
                    "A backup destination is on a data node; it does not protect against loss of that VPS"
                )
            if cluster.kind == "s3":
                warnings.append(
                    "S3 has no object versioning; backup is a best-effort object archive"
                )
            if request.get("restoreBackupId"):
                backup = records.one("backups", request["restoreBackupId"])
                source = records.catalog.one("clusters", backup.clusterId)
                if (
                    source.kind != cluster.kind
                    or backup.status not in ("ready", "degraded")
                    or not any(s == "verified" for s in backup.copies.values())
                ):
                    raise DomainError("conflict", "Backup cannot restore this cluster")
                if (
                    cluster.kind != "s3"
                    and cluster.profile != "single"
                    and backup.manifest.get("format")
                    not in ("logical-postgres-v1", "logical-kv-v1")
                ):
                    raise DomainError(
                        "invalid_input",
                        "Physical restore starts as single-node, with replicas rebuilt separately",
                    )
            body = {
                "clusterId": cluster_id,
                "clusterRevision": cluster.revision,
                "assignments": [a.model_dump(mode="json") for a in assignments],
                "backupTargetIds": request["backupTargetIds"],
                "restoreBackupId": request.get("restoreBackupId"),
            }
            model = DeploymentPlan(
                id=ident("dp"),
                revision=1,
                createdAt=timestamp,
                updatedAt=timestamp,
                **body,
                warnings=warnings,
                specHash=placement_hash(body, [host for host, _ in selected]),
                expiresAt=timestamp + timedelta(minutes=10),
            )
            return records.save("plans", model, new=True)

    def apply(self, principal, id, revision, hash, key):
        principal.require("data.placement.approve")
        with self.repository.transaction() as records:
            plan = records.one("plans", id)
            cluster = records.catalog.one("clusters", plan.clusterId)
            # Return the original operation even if later observation changed revisions.
            for old in records.jobs(cluster_id=cluster.id):
                if old["action"] in ("apply", "restore"):
                    request = self.store.decrypt(old["request"])
                    if request.get("planId") == id:
                        if plan.specHash != hash:
                            raise DomainError("conflict", "Plan hash mismatch")
                        return public_job(old)
            if plan.revision != revision or cluster.revision != plan.clusterRevision:
                raise DomainError(
                    "revision_mismatch", "Cluster or plan changed; regenerate placement"
                )
            if (
                plan.specHash != hash
                or plan.expiresAt < now()
                or plan.status != "proposed"
            ):
                raise DomainError(
                    "conflict", "Plan expired or does not match confirmation"
                )
            existing = records.all("nodes")
            connections = records.catalog.all("connections")
            checked = []
            for node in plan.assignments:
                request = {"cpu": node.cpu, "memoryBytes": node.memoryBytes, "diskBytes": node.diskBytes}
                host = self.store.host(node.vpsId, connection=records.connection)
                if (
                    not host
                    or not self._capacity(host, existing, request)
                    or host.get("mesh_ip") != node.address
                    or node.port not in free_blocks(host, existing, connections)
                ):
                    raise DomainError(
                        "conflict",
                        "Placement capacity or ports changed; regenerate plan",
                    )
                checked.append(host)
            body = plan.model_dump(mode="json", include={
                "clusterId", "clusterRevision", "assignments", "backupTargetIds", "restoreBackupId",
            })
            if placement_hash(body, checked) != plan.specHash:
                raise DomainError("conflict", "Placement or port checks changed; regenerate plan")
            for node in plan.assignments:
                records.save("nodes", node, new=True)
            records.save(
                "plans",
                plan.model_copy(
                    update={
                        "status": "approved",
                        "approvedBy": principal.user_id,
                        "revision": revision + 1,
                        "updatedAt": now(),
                    }
                ),
            )
            records.catalog.save(
                "clusters",
                cluster.model_copy(
                    update={
                        "phase": "provisioning",
                        "revision": cluster.revision + 1,
                        "updatedAt": now(),
                    }
                ),
            )
            return self._enqueue(
                records,
                principal.user_id,
                cluster,
                "restore" if plan.restoreBackupId else "apply",
                {"planId": id},
                key,
            )

    def set_policy(self, principal, cluster_id, values):
        principal.require("data.backup.manage")
        with self.repository.transaction() as records:
            cluster = records.catalog.one("clusters", cluster_id)
            targets = [records.one("targets", id) for id in values["targetIds"]]
            self._validate_targets(records, cluster, targets)
            previous = next(
                (p for p in records.all("policies") if p.clusterId == cluster_id), None
            )
            timestamp = now()
            model = BackupPolicy(
                id=previous.id if previous else ident("bp"),
                revision=previous.revision + 1 if previous else 1,
                createdAt=previous.createdAt if previous else timestamp,
                updatedAt=timestamp,
                clusterId=cluster.id,
                **values,
                warnings=self._backup_warnings(records, cluster, targets),
                nextRunAt=next_backup(values["hour"], values["timezone"]),
            )
            return records.save("policies", model, new=previous is None)

    def request(self, principal, cluster_id, action, payload, key, *, confirmation=None, guard=None):
        permission = {
            "backup": "data.backup.request",
            "observe": "data.cluster.manage",
            "stop": "data.cluster.manage",
            "start": "data.cluster.manage",
            "decommission": "data.cluster.delete",
            "copy-backup": "data.backup.manage",
            "delete-backup-copy": "data.backup.manage",
            "provision-resource": "data.resource.manage",
            "create-grant": "data.grants.manage",
            "revoke-grant": "data.grants.manage",
        }[action]
        with self.repository.transaction() as records:
            cluster = self._visible(principal, records, cluster_id, permission)
            if "suspensionRestore" in payload:
                if action != "start" or guard is None:
                    raise DomainError("forbidden", "Restoration requires a suspension plan")
                self.data._require(principal, "data.restore", cluster)
            if action != "observe":
                for node in records.all("nodes"):
                    if node.clusterId == cluster_id:
                        host = self.store.host(node.vpsId, connection=records.connection)
                        if host and json.loads(host["public"]).get("migrationId"):
                            from platform_backend.modules.vps.migration_authority import require_scheduling_authority
                            require_scheduling_authority(host)
            if guard is not None:
                guard(records, cluster)
            elif action in {"stop", "start", "decommission", "provision-resource", "create-grant", "revoke-grant"}:
                from platform_backend.modules.delivery.suspension import require_mutable_data
                require_mutable_data(records.connection, "clusters", cluster.id, exclusive=True)
            if action == "decommission":
                if confirmation != (cluster.revision, cluster.name):
                    raise DomainError("conflict", "Cluster confirmation or revision does not match")
                if cluster.phase == "archived":
                    raise DomainError("conflict", "Cluster is already archived")
                active = records.jobs(
                    statuses=("queued", "running", "outcome-unknown"), cluster_id=cluster.id
                )
                for job in active:
                    if job["status"] == "outcome-unknown":
                        visible = principal.admin or job["actorId"] == principal.user_id
                        raise DecommissionBlocked(
                            "Cluster operation requires inspection before decommission",
                            job["id"] if visible else None,
                        )
                for job in active:
                    if job["action"] == "decommission":
                        if (job["actorId"] == principal.user_id
                                and self.store.decrypt(job["request"])["deleteData"] == payload["deleteData"]):
                            return public_job(job)
                        raise DomainError("conflict", "Cluster decommission already in progress")
                if any(job["action"] != "observe" for job in active):
                    raise DomainError("conflict", "Cluster operation in progress")
            if action in ("stop", "decommission") and records.catalog.backup_consumers(
                [
                    r.id
                    for r in records.catalog.all("resources")
                    if r.clusterId == cluster_id
                ]
            ):
                raise DomainError(
                    "conflict",
                    "Move or archive active S3 backup destinations before stopping their cluster",
                )
            if action not in (
                "observe",
                "decommission",
                "start",
                "copy-backup",
                "delete-backup-copy",
            ) and cluster.phase not in (
                "ready",
                "degraded",
                "registered",
            ):
                raise DomainError("conflict", "Cluster is not ready for this operation")
            if action == "backup" and not any(
                p.clusterId == cluster_id and p.enabled for p in records.all("policies")
            ):
                raise DomainError(
                    "conflict", "Configure an enabled backup policy first"
                )
            if (
                action in ("provision-resource", "create-grant", "revoke-grant")
                and cluster.kind == "s3"
                and cluster.engine != "garage"
            ):
                raise DomainError(
                    "invalid_input",
                    "External S3 credentials and bucket creation are managed by the provider; register scoped connections",
                )
            if action == "start" and cluster.phase != "stopped":
                raise DomainError("conflict", "Cluster is not stopped")
            if (
                action in ("stop", "start", "decommission")
                and cluster.management != "managed"
            ):
                raise DomainError(
                    "invalid_input",
                    "External cluster infrastructure belongs to its provider",
                )
            return self._enqueue(
                records, principal.user_id, cluster, action, payload, key
            )

    def grant(self, principal, resource_id, name, access, key):
        principal.require("data.grants.manage")
        with self.repository.transaction() as records:
            resource = records.catalog.one("resources", resource_id)
            cluster = records.catalog.one("clusters", resource.clusterId)
            if cluster.kind == "s3" and cluster.engine != "garage":
                raise DomainError(
                    "invalid_input",
                    "External S3 access keys are managed by the provider",
                )
            if not cluster.adminConnectionId:
                raise DomainError(
                    "conflict", "Cluster administration connection is not configured"
                )
            idem = hashlib.sha256((principal.user_id + ":" + key).encode()).hexdigest()
            for old in records.jobs(cluster_id=cluster.id):
                if old.get("idem") == idem:
                    request = self.store.decrypt(old["request"])
                    if old["action"] != "create-grant":
                        raise DomainError(
                            "conflict", "Idempotency-Key belongs to another operation"
                        )
                    existing = records.one("grants", request["grantId"])
                    if (
                        existing.resourceId != resource_id
                        or existing.name != name
                        or existing.access != access
                    ):
                        raise DomainError("conflict", "Idempotency-Key payload differs")
                    return existing, public_job(old)
            timestamp = now()
            model = ResourceGrant(
                id=ident("dg"),
                revision=1,
                createdAt=timestamp,
                updatedAt=timestamp,
                resourceId=resource_id,
                name=name,
                access=access,
            )
            records.save("grants", model, new=True)
            job = self._enqueue(
                records,
                principal.user_id,
                cluster,
                "create-grant",
                {"grantId": model.id},
                key,
            )
            return model, job

    def listing(self, principal, kind, cluster_id=None, *, vps_id=None):
        if vps_id is not None:
            if kind != "nodes":
                raise DomainError("invalid_input", "VPS filter applies only to data nodes")
            if self.store.host(vps_id) is None:
                raise DomainError("not_found", "VPS not found")
        with self.repository.read_transaction() as records:
            if kind == "targets":
                principal.require("data.backup-target.read")
                return records.all(kind)
            if kind == "grants":
                principal.require("data.grants.manage")
                return records.all(kind)
            values = records.all(kind, cluster_id=cluster_id, vps_id=vps_id)
            clusters = records.catalog.by_ids("clusters", {v.clusterId for v in values})
            action = (
                "data.backup.read"
                if kind in ("backups", "policies")
                else "data.cluster.read"
            )
            result = []
            for model in values:
                cluster = clusters.get(model.clusterId)
                if cluster is None:
                    raise DomainError("not_found", "Data resource not found")
                if principal.allows(action, [b.projectId for b in cluster.bindings]):
                    result.append(model)
            return result

    def job(self, principal, id):
        with self.repository.read_transaction() as records:
            job = public_job(records.job(id))
            self._visible(principal, records, job.clusterId)
            if principal.user_id != job.actorId and not principal.admin:
                raise DomainError(
                    "forbidden", "Infrastructure job belongs to another user"
                )
            return job

    def schedule(self):
        if not self.repository.schedule_pending():
            return
        with self.repository.transaction() as records:
            migrating = {node.clusterId for node in records.all("nodes")
                         if json.loads((self.store.host(node.vpsId, connection=records.connection) or {}).get("public", "{}")).get("migrationId")}
            for policy in records.all("policies"):
                if policy.clusterId in migrating:
                    continue
                if not policy.enabled or policy.nextRunAt > now():
                    continue
                cluster = records.catalog.one("clusters", policy.clusterId)
                if cluster.phase in ("ready", "degraded"):
                    key = "scheduled:" + policy.id + ":" + policy.nextRunAt.isoformat()
                    self._enqueue(records, "service:backup", cluster, "backup", {}, key)
                records.save(
                    "policies",
                    policy.model_copy(
                        update={
                            "nextRunAt": next_backup(policy.hour, policy.timezone),
                            "updatedAt": now(),
                        }
                    ),
                )

            active = records.jobs(statuses=("queued", "running", "outcome-unknown"))
            for cluster in records.catalog.all("clusters"):
                if cluster.id in migrating:
                    continue
                if cluster.phase not in ("ready", "degraded", "registered"):
                    continue
                if (
                    cluster.lastObservedAt
                    and (now() - cluster.lastObservedAt).total_seconds() < 30
                ):
                    continue
                if any(j["clusterId"] == cluster.id for j in active):
                    continue
                if cluster.management == "external" and not any(
                    c.clusterId == cluster.id
                    for c in records.catalog.all("connections")
                ):
                    continue
                self._enqueue(
                    records,
                    "service:observe",
                    cluster,
                    "observe",
                    {},
                    "observe:" + cluster.id + ":" + str(int(time.time() // 30)),
                )

    def resume(self, principal, id):
        principal.require("data.infra.reconcile")
        with self.repository.transaction() as records:
            job = records.job(id)
            if job["status"] not in ("failed", "outcome-unknown"):
                raise DomainError(
                    "conflict",
                    "Only failed or uncertain infrastructure jobs can be reconciled",
                )
            job.update(
                status="queued",
                actorId=principal.user_id,
                error=None,
                finishedAt=None,
                owner=None,
                lease=0,
            )
            records.save_job(job)
            records.catalog.event(
                principal.user_id, job["clusterId"], "infra.resume", id
            )
            return public_job(job)

    def revoke(self, principal, id, key):
        principal.require("data.grants.manage")
        with self.repository.transaction() as records:
            grant = records.one("grants", id)
            resource = records.catalog.one("resources", grant.resourceId)
        return self.request(
            principal, resource.clusterId, "revoke-grant", {"grantId": id}, key
        )

    def decommission(
        self, principal, cluster_id, revision, confirm_name, delete_data, key
    ):
        principal.require("data.cluster.delete")
        return self.request(
            principal, cluster_id, "decommission", {"deleteData": delete_data}, key,
            confirmation=(revision, confirm_name),
        )

    def backup_action(self, principal, backup_id, action, payload, key):
        principal.require("data.backup.manage")
        with self.repository.transaction() as records:
            artifact = records.one("backups", backup_id)
            from platform_backend.infrastructure.delivery.suspension_data import backup_pinned
            if action == "delete-backup-copy" and backup_pinned(records.connection, artifact.id):
                raise DomainError("conflict", "Backup is retained by a suspended application")
            target = records.one("targets", payload["targetId"])
            cluster = records.catalog.one("clusters", artifact.clusterId)
            if action == "copy-backup":
                self._validate_targets(records, cluster, [target])
        return self.request(
            principal,
            artifact.clusterId,
            action,
            {"backupId": backup_id, **payload},
            key,
        )

    def archive_target(self, principal, id, revision):
        principal.require("data.backup-target.manage")
        with self.repository.transaction() as records:
            target = records.one("targets", id)
            if target.revision != revision:
                raise DomainError("revision_mismatch", "Backup target changed")
            if any(
                p.enabled and id in p.targetIds for p in records.all("policies")
            ) or any(b.copies.get(id) == "verified" for b in records.all("backups")):
                raise DomainError(
                    "conflict",
                    "Move policies and verified copies before archiving the destination",
                )
            return records.save(
                "targets",
                target.model_copy(
                    update={
                        "status": "archived",
                        "revision": revision + 1,
                        "updatedAt": now(),
                    }
                ),
            )

    def get(self, principal, kind, id):
        with self.repository.read_transaction() as records:
            model = records.one(kind, id)
            if kind == "targets":
                principal.require("data.backup-target.read")
            else:
                self._visible(
                    principal,
                    records,
                    model.clusterId,
                    "data.backup.read" if kind == "backups" else "data.cluster.read",
                )
            return model

    def cancel(self, principal, id):
        principal.require("data.infra.cancel")
        with self.repository.transaction() as records:
            job = records.job(id)
            if job["status"] not in ("queued", "running"):
                return public_job(job)
            queued = job["status"] == "queued"
            job.update(
                status="cancelled"
                if queued or job["action"] in ("backup", "copy-backup", "observe")
                else "outcome-unknown",
                finishedAt=now().isoformat(),
                owner=None,
                lease=0,
                error=None
                if queued
                else "Cancellation requested; inspect active agent tasks before resolving",
            )
            records.save_job(job)
            if job["action"] in ("apply", "restore"):
                cluster = records.catalog.one("clusters", job["clusterId"])
                if queued:
                    for node in records.all("nodes"):
                        if node.clusterId == cluster.id and node.state == "reserved":
                            records.remove("nodes", node.id)
                records.catalog.save(
                    "clusters",
                    cluster.model_copy(
                        update={
                            "phase": "draft" if queued else "failed",
                            "revision": cluster.revision + 1,
                        }
                    ),
                )
            records.catalog.event(
                principal.user_id, job["clusterId"], "infra.cancel", id
            )
            return public_job(job)

    def resolve(self, principal, id, confirm_name):
        principal.require("data.infra.reconcile")
        with self.repository.transaction() as records:
            job = records.job(id)
            cluster = records.catalog.one("clusters", job["clusterId"])
            if job["status"] != "outcome-unknown" or cluster.name != confirm_name:
                raise DomainError(
                    "conflict",
                    "Inspection confirmation does not match an uncertain job",
                )
            job.update(
                status="failed",
                error="Operator inspected and abandoned the uncertain operation",
                owner=None,
                lease=0,
            )
            records.save_job(job)
            records.catalog.event(principal.user_id, cluster.id, "infra.resolve", id)
            return public_job(job)
