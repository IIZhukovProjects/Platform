"""Warm suspension reuses verified data backups and volume-preserving lifecycle jobs."""

import hashlib
import json
import time

from sqlalchemy import select

from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.repository import environments, jobs


def value(model):
    return model.model_dump(mode="json") if hasattr(model, "model_dump") else model


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class SuspensionData:
    def __init__(self, dependencies):
        self.dependencies = dependencies
        self.infra = dependencies.resources.infrastructure
        self.data = dependencies.resources.data

    @staticmethod
    def _exclusive(bindings, app, env):
        return bool(bindings) and all(
            scope.projectId == app.projectId
            and scope.applicationId == app.id
            and scope.environmentId == env.id
            for scope in bindings
        )

    def _entry(self, records, cluster, app, env, *, require_backup=True):
        resources = [
            r for r in records.catalog.all("resources") if r.clusterId == cluster.id
        ]
        resource_ids = {r.id for r in resources}
        consumers = []
        for raw in records.connection.scalars(select(environments.c.payload)):
            state = json.loads(raw)
            if state["id"] == env.id or not (
                state.get("active")
                or state.get("operationId")
                or state.get("suspended")
            ):
                continue
            selected = set(
                ((state.get("configuration") or {}).get("resources") or {}).values()
            )
            operation_ids = [
                state.get("operationId"),
                (state.get("active") or {}).get("deploymentId"),
            ]
            for ident in filter(None, operation_ids):
                raw_job = records.connection.scalar(
                    select(jobs.c.payload).where(jobs.c.id == ident)
                )
                if raw_job:
                    selected.update(
                        (json.loads(raw_job).get("dependencies") or {}).get(
                            "resources", []
                        )
                    )
            if cluster.id in selected or resource_ids & selected:
                consumers.append(state["id"])
        targets = records.all("targets")
        protects_backup = any(
            t.status == "active" and t.resourceId in resource_ids for t in targets
        )
        reason = None
        if cluster.management != "managed":
            reason = "External infrastructure remains managed by its provider"
        elif any(r.platformInternal for r in resources):
            reason = "Platform internal data must remain available"
        elif protects_backup:
            reason = "Cluster hosts active backup storage and must remain available"
        elif not self._exclusive(cluster.bindings, app, env):
            reason = "Cluster ownership is shared or not explicitly scoped to this application"
        elif any(
            not self._exclusive(r.bindings, app, env)
            for r in resources
            if r.status != "archived"
        ):
            reason = "Cluster contains shared or unscoped resources"
        elif consumers:
            reason = "Another active environment consumes this cluster"
        proof = dict(
            cluster={
                k: value(cluster)[k]
                for k in ("id", "revision", "kind", "management", "bindings")
            },
            resources=[
                {
                    k: value(r)[k]
                    for k in (
                        "id",
                        "revision",
                        "status",
                        "platformInternal",
                        "bindings",
                    )
                }
                for r in resources
            ],
            consumers=sorted(consumers),
            backupStorage=protects_backup,
        )
        entry = dict(
            id=cluster.id,
            revision=cluster.revision,
            kind=cluster.kind,
            name=cluster.name,
            stop=reason is None,
            reason=reason or "Exclusively owned managed cluster; volumes retained",
            phase=cluster.phase,
            backupTargetIds=[],
            restoreBackup=reason is None and cluster.kind in {"s3", "kv"},
            ownership=digest(proof),
        )
        if entry["stop"] and require_backup:
            entry["backupTargetIds"] = self._backup_targets(records, cluster, targets)
        return entry

    @staticmethod
    def _backup_targets(records, cluster, targets):
        policies = [
            p for p in records.all("policies", cluster_id=cluster.id) if p.enabled
        ]
        if len(policies) != 1:
            raise DomainError(
                "conflict", "Configure one enabled backup policy for " + cluster.name
            )
        policy = policies[0]
        allowed = []
        for ident in policy.targetIds:
            target = next((t for t in targets if t.id == ident), None)
            if target is None or target.status != "active":
                continue
            if target.kind == "vps":
                allowed.append(target.id)
            elif target.kind == "s3":
                bucket = records.catalog.one("resources", target.resourceId)
                if (
                    bucket.clusterId != cluster.id
                    and bucket.status != "archived"
                    and bucket.writeConnectionId
                ):
                    allowed.append(target.id)
        if not allowed:
            raise DomainError(
                "conflict",
                "Configure an active VPS or independent S3 backup destination for "
                + cluster.name,
            )
        return sorted(allowed)

    def inspect(self, actor, app, env, manifest, config, *, resource_ids=()):
        actor.require("application.deploy", [app.projectId])
        selected = set(config.resources.values()) | set(resource_ids)
        if manifest is not None:
            for component in manifest.components.values():
                for dependency in component.resources.values():
                    key = dependency.resource
                    selector = key + (
                        "/" + dependency.database if dependency.database else ""
                    )
                    if not (
                        config.resources.get(selector)
                        or config.resources.get(key)
                        or resource_ids
                    ):
                        raise DomainError(
                            "conflict",
                            "Cannot identify declared data dependency " + selector,
                        )
        with self.infra.repository.read_transaction() as records:
            clusters = {}
            for ident in selected:
                if ident.startswith("dr_"):
                    resource = records.catalog.one("resources", ident)
                    cluster = records.catalog.one("clusters", resource.clusterId)
                else:
                    cluster = records.catalog.one("clusters", ident)
                self.data._require(actor, "data.cluster.read", cluster)
                entry = self._entry(records, cluster, app, env, require_backup=False)
                if entry["stop"]:
                    self.data._require(actor, "data.cluster.manage", cluster)
                    self.data._require(actor, "data.backup.request", cluster)
                    if entry["restoreBackup"]:
                        self.data._require(actor, "data.restore", cluster)
                    if cluster.phase not in ("ready", "degraded", "registered"):
                        raise DomainError(
                            "conflict",
                            "Data cluster is not available for a fresh backup",
                        )
                    entry["backupTargetIds"] = self._backup_targets(
                        records, cluster, records.all("targets")
                    )
                clusters[cluster.id] = entry
        return dict(
            applicationId=app.id,
            environmentId=env.id,
            projectId=app.projectId,
            resourceIds=sorted(set(resource_ids)),
            clusters=[clusters[k] for k in sorted(clusters)],
        )

    def _jobs(self, plan, context):
        request = context.operation.setdefault("request", {})
        return request.setdefault("dataJobs", dict(plan.get("dataJobs", {})))

    def _child(self, actor, entry, action, plan, context, *, guard=None, payload=None):
        context.check()
        payload = payload or {}
        receipts = self._jobs(plan, context)
        slot = action + "/" + entry["id"]
        key = (
            "suspend:" + plan.get("suspensionId", context.operation["id"]) + ":" + slot
        )
        ident = receipts.get(slot)
        if not ident:
            # Recover the exact child after a crash between enqueue and parent persist.
            with self.infra.repository.read_transaction() as records:
                old = records.by_key(
                    hashlib.sha256((actor.user_id + ":" + key).encode()).hexdigest()
                )
            if old:
                expected = digest([entry["id"], action, payload])
                if (
                    old["clusterId"] != entry["id"]
                    or old["action"] != action
                    or old["digest"] != expected
                ):
                    raise DomainError(
                        "conflict", "Suspension child job identity changed"
                    )
                ident = old["id"]
            else:
                ident = self.infra.request(
                    actor,
                    entry["id"],
                    action,
                    payload,
                    key,
                    **({"guard": guard} if guard else {}),
                ).id
            receipts[slot] = ident
            context.persist()
        deadline = time.monotonic() + 1800
        while True:
            context.check()
            job = self.infra.job(actor, ident)
            if job.clusterId != entry["id"] or job.action != action:
                raise DomainError("conflict", "Suspension child job scope changed")
            if job.status == "succeeded":
                return ident
            if job.status not in ("queued", "running"):
                raise DomainError(
                    "conflict", "Data job requires inspection or resume: " + ident
                )
            if time.monotonic() >= deadline:
                raise DomainError(
                    "unavailable",
                    "Data job is still pending; resume the same suspension",
                )
            time.sleep(0.5)

    def _verified(self, actor, entry, job_id):
        artifacts = self.infra.listing(actor, "backups", cluster_id=entry["id"])
        valid = [
            a
            for a in artifacts
            if a.sourceJobId == job_id
            and a.clusterId == entry["id"]
            and a.status in ("ready", "degraded")
            and a.verifiedAt
            and any(a.copies.get(t) == "verified" for t in entry["backupTargetIds"])
        ]
        if not valid:
            raise DomainError(
                "conflict",
                "Suspension requires a verified copy from its own backup job",
            )
        return valid[0].id

    def backup(self, actor, plan, context):
        backups = context.operation.setdefault("request", {}).setdefault(
            "dataBackups", {}
        )
        for entry in plan["clusters"]:
            if not entry["stop"]:
                continue
            cluster = self.data.get(actor, "clusters", entry["id"])
            self.data._require(actor, "data.backup.request", cluster)
            payload = (
                {"suspensionLogicalKv": True}
                if entry.get("restoreBackup") and entry["kind"] == "kv"
                else {}
            )
            job_id = self._child(actor, entry, "backup", plan, context, payload=payload)
            backups[entry["id"]] = self._verified(actor, entry, job_id)
            context.persist()
        return dict(dataJobs=dict(self._jobs(plan, context)), dataBackups=dict(backups))

    def stop(self, actor, plan, context):
        from types import SimpleNamespace

        app = SimpleNamespace(id=plan["applicationId"], projectId=plan["projectId"])
        env = SimpleNamespace(id=plan["environmentId"])
        for entry in plan["clusters"]:
            if not entry["stop"]:
                continue
            context.check()
            actor.require("data.cluster.manage")
            receipts = self._jobs(plan, context)
            if "backup/" + entry["id"] not in receipts:
                raise DomainError(
                    "conflict", "Back up data before stopping its infrastructure"
                )
            self._verified(actor, entry, receipts["backup/" + entry["id"]])
            # A completed stop is recovered by child identity; its phase change is expected.
            if "stop/" + entry["id"] not in receipts:
                with self.infra.repository.read_transaction() as records:
                    cluster = records.catalog.one("clusters", entry["id"])
                    current = self._entry(records, cluster, app, env)
                if not current["stop"] or current["ownership"] != entry["ownership"]:
                    raise DomainError(
                        "revision_mismatch",
                        "Data ownership changed; inspect suspension again",
                    )

            def guard(records, cluster):
                current = self._entry(records, cluster, app, env)
                if not current["stop"] or current["ownership"] != entry["ownership"]:
                    raise DomainError(
                        "revision_mismatch", "Data ownership changed before stop"
                    )
                active = records.jobs(
                    statuses=("queued", "running", "outcome-unknown"),
                    cluster_id=cluster.id,
                )
                if active:
                    raise DomainError(
                        "conflict", "Another data operation is in progress"
                    )

            self._child(actor, entry, "stop", plan, context, guard=guard)
        return dict(dataJobs=dict(self._jobs(plan, context)))

    def start(self, actor, plan, context):
        receipts = self._jobs(plan, context)
        for entry in plan["clusters"]:
            if not entry["stop"] or "stop/" + entry["id"] not in receipts:
                continue
            actor.require("data.cluster.manage")
            stopped = self.infra.job(actor, receipts["stop/" + entry["id"]])
            if (
                stopped.clusterId != entry["id"]
                or stopped.action != "stop"
                or stopped.status != "succeeded"
            ):
                raise DomainError(
                    "conflict",
                    "Only infrastructure stopped by this suspension may be restored",
                )

            def guard(records, cluster):
                from types import SimpleNamespace

                app = SimpleNamespace(
                    id=plan["applicationId"], projectId=plan["projectId"]
                )
                env = SimpleNamespace(id=plan["environmentId"])
                current = self._entry(records, cluster, app, env, require_backup=False)
                if not current["stop"] or current["ownership"] != entry["ownership"]:
                    raise DomainError(
                        "revision_mismatch", "Data ownership changed before restore"
                    )
                if records.jobs(
                    statuses=("queued", "running", "outcome-unknown"),
                    cluster_id=cluster.id,
                ):
                    raise DomainError(
                        "conflict", "Another data operation is in progress"
                    )

            payload = {}
            if entry.get("restoreBackup"):
                backup_job = receipts.get("backup/" + entry["id"])
                backup_id = (plan.get("dataBackups") or {}).get(entry["id"])
                if (
                    not backup_job
                    or not backup_id
                    or self._verified(actor, entry, backup_job) != backup_id
                ):
                    raise DomainError(
                        "conflict", "The saved suspension backup is unavailable"
                    )
                payload = {
                    "suspensionRestore": {
                        "backupId": backup_id,
                        "environmentId": plan["environmentId"],
                        "suspensionId": plan["suspensionId"],
                        "operationId": context.operation["id"],
                    }
                }
            self._child(
                actor, entry, "start", plan, context, guard=guard, payload=payload
            )
        return dict(dataJobs=dict(receipts))


def backup_pinned(connection, backup_id):
    """Suspended or partially suspended environments own their recovery evidence."""
    from platform_backend.modules.data.infra_repository import backups

    raw = connection.scalar(select(backups.c.payload).where(backups.c.id == backup_id))
    source_job = json.loads(raw).get("sourceJobId") if raw else None
    for payload in connection.scalars(select(environments.c.payload)):
        state = json.loads(payload)
        snapshot = state.get("suspended")
        if not snapshot:
            continue
        evidence = [snapshot, snapshot.get("data") or {}]
        for ident in {snapshot.get("id"), state.get("operationId")} - {None}:
            job = connection.scalar(select(jobs.c.payload).where(jobs.c.id == ident))
            if job:
                evidence.append(json.loads(job).get("request") or {})
        for record in evidence:
            if backup_id in (record.get("dataBackups") or {}).values():
                return True
            if source_job and source_job in {
                ident
                for slot, ident in (record.get("dataJobs") or {}).items()
                if slot.startswith("backup/")
            }:
                return True
    return False
