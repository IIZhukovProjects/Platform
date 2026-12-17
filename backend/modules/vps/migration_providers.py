"""Domain adapters submit durable child operations; no shell process migration."""

import json
from copy import deepcopy
from ipaddress import IPv4Address


from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.contracts import TargetSettings
from platform_backend.modules.traffic.models import PoolSpec, ProxyNode


class MigrationProviders:
    def __init__(self, app, store, checkpoint=None):
        self.app, self.store = app, store
        self._checkpoint = checkpoint

    def checkpoint(self, operation):
        if self._checkpoint is None:
            raise DomainError("conflict", "Durable migration checkpoint is unavailable")
        self._checkpoint(operation)

    def hook(self, kind):
        explicit = getattr(self.app.state, "migration_" + kind.replace("-", "_"), None)
        if explicit is not None:
            return explicit
        from .migration_authority import require_parent

        if kind in ("paused-application", "paused-consumer"):
            from platform_backend.modules.delivery.paused_migration import (
                PausedMigration,
            )
            from platform_backend.infrastructure.data.agent import AgentTasks

            return PausedMigration(
                self.app.state.delivery, AgentTasks(self.store), self.checkpoint
            )
        if kind == "platform-installation":
            from .migration_platform import PlatformInstallationMigrationProvider

            return PlatformInstallationMigrationProvider(
                self.app, self.store, self.checkpoint
            )
        if kind == "observability":
            from platform_backend.modules.observability.site_migration import (
                ObservabilityMigrationProvider,
            )
            from platform_backend.modules.observability.site_migration_runtime import (
                SiteTransferRuntime,
            )

            return ObservabilityMigrationProvider(
                SiteTransferRuntime(self.store, require_parent)
            )
        if kind == "monitoring":
            from platform_backend.modules.observability.monitoring_migration import (
                MonitoringMigrationProvider,
            )

            return MonitoringMigrationProvider(self.store, require_parent)
        if kind in ("observability-collector", "observability-host-monitoring"):
            from platform_backend.modules.observability.collector_retirement import (
                CollectorRetirementProvider,
            )

            return CollectorRetirementProvider(self.store, require_parent)
        return None

    def preflight(self, actor, item, source, target):
        kind = item["kind"]
        payload = item["payload"]
        if kind in ("application", "configuration", "platform-configuration"):
            if not payload.get("applicationId"):
                return ["Application catalog owner is missing"]
            if kind == "application":
                try:
                    plan = self.app.state.delivery.relocation_plan(
                        actor,
                        payload["applicationId"],
                        payload["environmentId"],
                        [target["id"]],
                        payload["revision"],
                        gateway_target=target["id"],
                    )
                except DomainError as error:
                    return [str(error)]
                payload["childPlanId"] = plan.id
            return []
        if kind == "refresh":
            service = self.app.state.delivery
            plan = service.plan(
                actor,
                payload["applicationId"],
                payload["environmentId"],
                payload["releaseId"],
                True,
                True,
            )
            return list(plan.errors)
        if kind == "data":
            request = {
                "migrationId": "preview",
                "nodeId": payload["node"]["id"],
                "targetVpsId": target["id"],
                "nodeHash": payload["nodeHash"],
                "expectedRevision": payload["clusterRevision"],
            }
            try:
                preview = self.app.state.data_infrastructure.relocation_preflight(
                    actor, payload["clusterId"], request, preview=True
                )
                payload["footprint"] = preview["footprint"]
                payload["reservation"] = preview["reservation"]
            except DomainError as error:
                return [str(error)]
            return []
        if kind == "backup-target":
            from .migration_backups import BackupRepositoryMigration

            return BackupRepositoryMigration(
                self.app.state.data_infrastructure
            ).preflight(actor, item, source, target)
        if kind == "ingress":
            try:
                IPv4Address(json.loads(target["public"])["sshHost"])
            except (ValueError, KeyError):
                return [
                    "Destination requires an explicit public IPv4 address for ingress"
                ]
            from .migration_dns import public_records

            try:
                payload["dnsBaseline"] = {
                    hostname: public_records(hostname)
                    for hostname in sorted(
                        {route["hostname"] for route in payload["spec"]["routes"]}
                    )
                }
            except DomainError as error:
                return [str(error)]
            return []
        hook = self.hook(kind)
        if hook is not None:
            return hook.preflight(actor, item, source, target)
        return ["No verified migration provider for " + kind]

    def advance(self, actor, item, operation, step):
        """Return False while waiting; True only after durable domain proof."""
        kind = item["kind"]
        if kind == "application":
            return self.application(actor, item, operation, step)
        if kind == "refresh":
            return self.refresh(actor, item, operation, step)
        if kind == "data":
            return self.data(actor, item, operation, step)
        if kind == "backup-target":
            from .migration_backups import BackupRepositoryMigration

            return BackupRepositoryMigration(
                self.app.state.data_infrastructure, self.checkpoint
            ).advance(actor, item, operation, step)
        if kind in ("configuration", "platform-configuration"):
            payload = item["payload"]
            service = self.app.state.delivery
            with service.repository.transaction() as records:
                current = records.environment(payload["environmentId"])
            spec = deepcopy(current["configuration"])
            source, target = operation["sourceVpsId"], operation["targetVpsId"]
            if source not in spec["hosts"]:
                if target not in spec["hosts"]:
                    raise DomainError(
                        "conflict",
                        "Configuration no longer references either migration VPS",
                    )
                return True
            if current["revision"] != payload["revision"] or current["operationId"]:
                raise DomainError(
                    "revision_mismatch", "Environment changed after planning"
                )
            spec["hosts"] = list(
                dict.fromkeys(target if h == source else h for h in spec["hosts"])
            )
            service.configure(
                actor,
                payload["applicationId"],
                payload["environmentId"],
                TargetSettings.model_validate(spec),
                current["configurationRevision"],
            )
            return True
        if kind == "ingress":
            return self.ingress(actor, item, operation, step)
        hook = self.hook(kind)
        if hook is None:
            raise DomainError("conflict", "Migration provider is unavailable")
        return hook.advance(actor, item, operation, step)

    def application(self, actor, item, operation, step):
        service = self.app.state.delivery
        payload = item["payload"]
        app = payload["applicationId"]
        if not step.get("childPlanId"):
            with service.repository.transaction() as records:
                current = records.environment(payload["environmentId"])
            if current["revision"] != payload["revision"]:
                raise DomainError(
                    "revision_mismatch", "Environment changed since migration approval"
                )
            plan = service.relocation_plan(
                actor,
                app,
                payload["environmentId"],
                [operation["targetVpsId"]],
                current["revision"],
                gateway_target=operation["targetVpsId"],
            )
            step["childPlanId"] = plan.id
            step["childAttemptGeneration"] = operation.get("retryGeneration", 0)
            with service.repository.transaction() as records:
                baseline = records.environment(payload["environmentId"])
            step["childBaseline"] = {key: deepcopy(baseline[key]) for key in ("configuration", "configurationRevision", "active")}
            step.setdefault("childConfirmKey", operation["id"] + ":" + item["id"])
            self.checkpoint(operation)
        step.setdefault("childConfirmKey", operation["id"] + ":" + item["id"])
        child = (
            service.operation(actor, app, step["operationId"])
            if step.get("operationId")
            else service.confirm(
                actor,
                app,
                payload["environmentId"],
                step["childPlanId"],
                step["childConfirmKey"],
                kind="relocate",
            )
        )
        step["operationId"] = child["id"]
        if child["status"] == "succeeded":
            with service.repository.transaction() as records:
                active = records.environment(payload["environmentId"])["active"]
            source = operation["sourceVpsId"]
            if (
                not active
                or active["gateway"]["vpsId"] == source
                or any(e["vpsId"] == source for e in active["instances"])
            ):
                raise DomainError(
                    "conflict",
                    "Application still has source references after relocation",
                )
            return True
        if child["status"] not in ("queued", "running"):
            return self.recover_delivery_child(actor, item, operation, step, child)
        return False

    def recover_delivery_child(self, actor, item, operation, step, child):
        """Explicit parent retry authorizes bounded compensation, never blind redeploy."""
        from platform_backend.modules.delivery.repository import plans
        service = self.app.state.delivery
        payload = item["payload"]
        generation = operation.get("retryGeneration", 0)
        if generation <= step.get("childAttemptGeneration", 0) or generation <= step.get("recoveryConsumedGeneration", 0):
            raise DomainError("conflict", "Explicit migration retry is required to recover child " + child["id"])
        with service.repository.transaction() as records:
            original_plan = records.one(plans, step["childPlanId"])
        if (child["applicationId"], child["environmentId"], child.get("actorId"), child.get("request", {}).get("planId"), original_plan.get("migrationId")) != (payload["applicationId"], payload["environmentId"], actor.user_id, step["childPlanId"], operation["id"]):
            raise DomainError("forbidden", "Failed delivery child differs from the original migration authority")
        if child["status"] == "needs_attention":
            intent = step.get("recoveryIntent")
            if not intent or intent["generation"] != generation:
                if step.get("recoveryAttempts", 0) >= 3:
                    raise DomainError("conflict", "Recovery attempt limit reached; inspect the retained child receipts")
                step["recoveryAttempts"] = step.get("recoveryAttempts", 0) + 1
                intent = {"operationId": child["id"], "failedOperationId": step.get("recoveryId") or child["id"], "generation": generation, "key": operation["id"] + ":" + item["id"] + ":recover:" + str(generation)}
                step["recoveryIntent"] = intent
                step.pop("recoveryId", None)
                self.checkpoint(operation)
            recovering = service.operation(actor, payload["applicationId"], step["recoveryId"]) if step.get("recoveryId") else service.recover(actor, payload["applicationId"], intent["failedOperationId"], intent["key"])
            step["recoveryId"] = recovering["id"]
            self.checkpoint(operation)
            if recovering["status"] in ("queued", "running"):
                step["message"] = "Recovering the previous deployment under the migration lock"
                return False
            if recovering["status"] != "succeeded":
                step["recoveryConsumedGeneration"] = generation
                self.checkpoint(operation)
                raise DomainError("conflict", "Delivery compensation requires inspection: " + recovering["id"])
        elif child["status"] != "failed":
            raise DomainError("conflict", "Unsupported delivery child recovery state")
        with service.repository.transaction() as records:
            current = records.environment(payload["environmentId"])
        baseline = step.get("childBaseline")
        if not baseline or current["operationId"] or current["needsAttention"] or any(current[key] != value for key, value in baseline.items()):
            raise DomainError("conflict", "Previous deployment recovery is not proven; inspect child/configuration before retry")
        # Only the proven original environment is replanned. Configuration and
        # release are taken from the frozen baseline/original child plan.
        if item["kind"] == "application":
            plan = service.relocation_plan(actor, payload["applicationId"], payload["environmentId"], [operation["targetVpsId"]], current["revision"], gateway_target=operation["targetVpsId"])
        else:
            plan = service.plan(actor, payload["applicationId"], payload["environmentId"], original_plan["releaseId"], True, True)
        if plan.errors:
            raise DomainError("conflict", "Recovered environment cannot be replanned: " + ", ".join(plan.errors))
        step.setdefault("recoveredChildren", []).append({"operationId": child["id"], "recoveryId": step.get("recoveryId")})
        step.update(childPlanId=plan.id, childAttemptGeneration=generation, childConfirmKey=operation["id"] + ":" + item["id"] + ":retry:" + str(generation), recoveryConsumedGeneration=generation)
        step.pop("operationId", None)
        step.pop("recoveryId", None)
        step.pop("recoveryIntent", None)
        self.checkpoint(operation)
        return False

    def data(self, actor, item, operation, step):
        service = self.app.state.data_infrastructure
        payload = item["payload"]
        request = {
            "migrationId": operation["id"],
            "nodeId": payload["node"]["id"],
            "targetVpsId": operation["targetVpsId"],
            "nodeHash": payload["nodeHash"],
            "expectedRevision": payload["clusterRevision"],
        }
        child = (
            service.job(actor, step["operationId"])
            if step.get("operationId")
            else service.request_relocation(
                actor, payload["clusterId"], request, operation["id"] + ":" + item["id"]
            )
        )
        step["operationId"] = child.id
        if child.status == "succeeded":
            node = service.get(actor, "nodes", payload["node"]["id"])
            if node.vpsId != operation["targetVpsId"]:
                raise DomainError(
                    "conflict", "Data placement was not adopted on destination"
                )
            return True
        if child.status not in ("queued", "running"):
            retry_generation = operation.get("retryGeneration", 0)
            if retry_generation > step.get("resumedGeneration", 0):
                step["resumedGeneration"] = retry_generation
                self.checkpoint(operation)
                service.resume(actor, child.id)
                return False
            raise DomainError("conflict", "Data relocation needs recovery: " + child.id)
        return False

    def refresh(self, actor, item, operation, step):
        service = self.app.state.delivery
        payload = item["payload"]
        if not step.get("childPlanId"):
            plan = service.plan(
                actor,
                payload["applicationId"],
                payload["environmentId"],
                payload["releaseId"],
                True,
                True,
            )
            if plan.errors:
                raise DomainError(
                    "conflict", "Consumer refresh is blocked: " + ", ".join(plan.errors)
                )
            step["childPlanId"] = plan.id
            step["childAttemptGeneration"] = operation.get("retryGeneration", 0)
            with service.repository.transaction() as records:
                baseline = records.environment(payload["environmentId"])
            step["childBaseline"] = {key: deepcopy(baseline[key]) for key in ("configuration", "configurationRevision", "active")}
            step.setdefault("childConfirmKey", operation["id"] + ":" + item["id"])
            self.checkpoint(operation)
        step.setdefault("childConfirmKey", operation["id"] + ":" + item["id"])
        child = (
            service.operation(actor, payload["applicationId"], step["operationId"])
            if step.get("operationId")
            else service.confirm(
                actor,
                payload["applicationId"],
                payload["environmentId"],
                step["childPlanId"],
                step["childConfirmKey"],
            )
        )
        step["operationId"] = child["id"]
        if child["status"] == "succeeded":
            return True
        if child["status"] not in ("queued", "running"):
            return self.recover_delivery_child(actor, item, operation, step, child)
        return False

    def ingress(self, actor, item, operation, step):
        """Keep the old edge until destination config and public DNS are ready."""
        service = self.app.state.traffic
        pool = service.get(actor, item["payload"]["poolId"])
        source, target = operation["sourceVpsId"], operation["targetVpsId"]

        def shape(spec):
            value = deepcopy(spec)
            value["nodes"] = [
                node for node in value["nodes"] if node["vpsId"] not in (source, target)
            ]
            for backend in value["backends"]:
                backend.pop("replicas", None)
            return value

        if shape(pool.spec.model_dump()) != shape(item["payload"]["spec"]):
            raise DomainError(
                "revision_mismatch",
                "Ingress routes or ownership changed after migration approval",
            )
        if not any(n.vpsId == source for n in pool.spec.nodes):
            if not any(n.vpsId == target for n in pool.spec.nodes):
                raise DomainError("conflict", "Ingress nodes changed outside migration")
            return self.edge_ready(service, actor, pool.id, target, step)
        if not any(n.vpsId == target for n in pool.spec.nodes):
            address = json.loads(self.store.host(target)["public"])["sshHost"]
            old = next(n for n in pool.spec.nodes if n.vpsId == source)
            values = pool.spec.model_dump()
            values["nodes"].append(
                ProxyNode(
                    vpsId=target, bindAddress=address, httpPort=old.httpPort
                ).model_dump()
            )
            service.update(
                actor, pool.id, PoolSpec.model_validate(values), pool.revision
            )
            step["message"] = (
                "Preparing destination ingress; source continues serving requests"
            )
            return False
        if not self.edge_ready(service, actor, pool.id, target, step):
            return False
        from .migration_dns import public_records
        import time

        address = next(n.bindAddress for n in pool.spec.nodes if n.vpsId == target)
        source_address = next(
            n.bindAddress for n in pool.spec.nodes if n.vpsId == source
        )
        drain = 300
        for hostname in sorted({route.hostname for route in pool.spec.routes}):
            try:
                observed = public_records(hostname)
            except DomainError:
                step.pop("dnsVerifiedAt", None)
                step["message"] = (
                    "Waiting for authoritative DNS verification: " + hostname
                )
                return False
            baseline = item["payload"]["dnsBaseline"].get(hostname)
            if baseline is None:
                raise DomainError(
                    "conflict", "Ingress domain was not in the approved DNS plan"
                )
            drain = max(drain, baseline["ttl"], observed["ttl"])
            if (
                address not in observed["addresses"]
                or source_address in observed["addresses"]
            ):
                step.pop("dnsVerifiedAt", None)
                step["message"] = (
                    "Update DNS for "
                    + hostname
                    + " to "
                    + address
                    + "; old ingress remains available"
                )
                return False
        if not step.get("dnsVerifiedAt"):
            step["dnsVerifiedAt"] = time.time()
        if time.time() - step["dnsVerifiedAt"] < drain:
            step["message"] = (
                "Waiting for original DNS TTL drain; both ingress nodes remain available"
            )
            return False
        values = pool.spec.model_dump()
        values["nodes"] = [node for node in values["nodes"] if node["vpsId"] != source]
        service.update(actor, pool.id, PoolSpec.model_validate(values), pool.revision)
        step["message"] = (
            "Removing the old ingress after destination readiness and DNS drain"
        )
        return False

    @staticmethod
    def edge_ready(service, actor, pool_id, target, step):
        deployments = service.deployments(actor, pool_id)
        current = next((node for node in deployments if node.vpsId == target), None)
        if current is None:
            raise DomainError("conflict", "Destination ingress deployment is missing")
        step["operationId"] = current.operationId
        if current.status in ("failed", "needs_attention", "cancelled"):
            raise DomainError(
                "conflict",
                "Ingress deployment requires recovery: " + current.operationId,
            )
        return (
            current.status == "succeeded"
            and current.appliedRevision == current.desiredRevision
        )
