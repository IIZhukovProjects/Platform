"""Paused native transfer owned by the VPS migration coordinator."""
from copy import deepcopy
import hashlib
from types import SimpleNamespace
from platform_backend.common.errors import DomainError
from .suspension import authorize
from .management import fingerprint

FEATURE = "delivery-paused-transfer-v1"


class PausedMigration:
    def __init__(self, delivery, agents, checkpoint):
        self.delivery, self.agents, self.checkpoint = delivery, agents, checkpoint

    def read(self, actor, item):
        payload = item["payload"]
        _, env = authorize(self.delivery, actor, payload["applicationId"], payload["environmentId"])
        with self.delivery.repository.transaction() as records:
            state = deepcopy(records.environment(env.id))
        snap = state.get("suspended")
        if not snap or snap["phase"] != "suspended" or state["active"] or state["operationId"] or state["needsAttention"]:
            raise DomainError("conflict", "An idle fully suspended environment is required")
        return state

    def preflight(self, actor, item, source, target):
        try:
            state = self.read(actor, item)
            if state["revision"] != item["payload"]["revision"]:
                raise DomainError("revision_mismatch", "Suspension revision changed")
            remote = item["kind"] == "paused-consumer"
            hosts = sorted({p["vpsId"] for p in state["suspended"]["active"]["instances"]}) if remote else (source["id"], target["id"])
            if remote:
                item["payload"]["pausedRuntimeProof"] = fingerprint([state["suspended"]["active"], state["suspended"]["proofs"]])
            for host in hosts:
                client = self.agents.client(host)
                try:
                    if FEATURE not in client.request("GET", "/v1/data/capabilities").get("features", ()):
                        raise DomainError("conflict", "Upgrade both paused migration agents")
                finally:
                    client.close()
            from platform_backend.infrastructure.delivery.agents import Agents
            native = Agents(self.agents.store)
            frozen = state["suspended"]
            if remote:
                for host in hosts:
                    endpoints = [p for p in frozen["active"]["instances"] if p["vpsId"] == host]
                    rows = native.observe(host, [p["id"] for p in endpoints], relocation=True)
                    for endpoint in endpoints:
                        row = rows[endpoint["id"]]
                        proof = frozen["proofs"][endpoint["id"]]
                        if row.running or row.containerId != proof["expectedContainerId"] or not row.relocation or row.relocation.imageId != proof["expectedImageId"] or (not row.relocation.safe and row.relocation.reasons != ["runtime_changed"]):
                            raise DomainError("conflict", "Remote paused consumer has unsupported or stale runtime")
                self.measure_quota(actor, item, state)
                return []
            endpoints = [p for p in frozen["active"]["instances"] if p["vpsId"] == source["id"]]
            observed = native.observe(source["id"], [p["id"] for p in endpoints], relocation=True) if endpoints else {}
            for endpoint in endpoints:
                row = observed[endpoint["id"]]
                proof = frozen["proofs"][endpoint["id"]]
                if row.running or row.containerId != proof["expectedContainerId"] or not row.relocation or (not row.relocation.safe and row.relocation.reasons != ["runtime_changed"]) or row.relocation.imageId != proof["expectedImageId"]:
                    raise DomainError("conflict", "Paused application has stale proofs or unsupported local mounts")
            identities = [p["id"] for p in endpoints]
            if identities and any(row.containerId for row in native.observe(target["id"], identities).values()):
                raise DomainError("conflict", "Paused destination identity is already occupied")
            self.capacity(actor, item, state, target["id"])
            gateway = state["suspended"]["active"]["gateway"]
            if gateway["vpsId"] == source["id"]:
                from platform_backend.infrastructure.delivery.agents import Agents
                from platform_backend.infrastructure.delivery.routes import gateway_identity
                identity = gateway_identity(SimpleNamespace(id=item["payload"]["environmentId"]))
                client = self.agents.client(source["id"])
                try:
                    rows = client.request("GET", "/v1/delivery/instances?ids=" + identity + "&relocation=true&paused=true")["instances"]
                finally:
                    client.close()
                if len(rows) != 1 or rows[0].get("id") != identity or rows[0].get("pausedTransferSafe") is not True or rows[0].get("running") or not rows[0].get("containerId"):
                    raise DomainError("conflict", "Stopped owned gateway proof is unavailable")
                row = rows[0]
                if any(r.containerId for r in native.observe(target["id"], [identity]).values()):
                    raise DomainError("conflict", "Paused destination gateway identity is occupied")
                item["payload"]["pausedGatewayProof"] = {"expectedContainerId": row["containerId"], "expectedImageId": row["relocation"]["imageId"]}
            self.measure_quota(actor, item, state)
            return []
        except DomainError as error:
            return [str(error)]

    def measure_quota(self, actor, item, state):
        from .contracts import Manifest, WorkloadResources
        from .repository import releases
        from .planning import workload_resources, amount, add, ZERO
        from urllib.parse import urlencode
        snapshot = state["suspended"]
        with self.delivery.repository.transaction() as records:
            release = records.one(releases, snapshot["releaseId"])
        manifest = Manifest.model_validate(release["manifest"])
        _, env = authorize(self.delivery, actor, item["payload"]["applicationId"], item["payload"]["environmentId"])
        demand, footprints = ZERO, {}
        instances = list(snapshot["active"]["instances"])
        if item["kind"] == "paused-application":
            from platform_backend.infrastructure.delivery.routes import gateway_identity
            gateway = snapshot["active"]["gateway"]
            instances.append({**gateway, "id": gateway_identity(SimpleNamespace(id=env.id))})
        for endpoint in instances:
            client = self.agents.client(endpoint["vpsId"])
            try:
                rows = client.request("GET", "/v1/delivery/instances?" + urlencode({"ids": endpoint["id"], "paused": "true"}))["instances"]
            finally:
                client.close()
            if len(rows) != 1 or rows[0].get("id") != endpoint["id"] or rows[0].get("pausedTransferSafe") is not True:
                raise DomainError("conflict", "Measured paused runtime footprint unavailable")
            footprint = rows[0].get("pausedFootprint", {})
            if any(type(footprint.get(k)) is not int or footprint[k] <= 0 for k in ("archiveBound", "peakDiskBytes")):
                raise DomainError("conflict", "Measured paused runtime disk bound unavailable")
            footprints[endpoint["id"]] = {"host": endpoint["vpsId"], **footprint}
            if endpoint.get("component"):
                resources = WorkloadResources.model_validate(endpoint["resources"]) if endpoint.get("resources") else workload_resources(manifest.components[endpoint["component"]], manifest.environments[env.kind].workloads[endpoint["component"]])
                demand = add(demand, amount(resources))
        item["payload"]["pausedFootprints"] = footprints
        item["payload"]["reservation"] = {"cpu": demand[0], "memory": demand[1], "disk": demand[2] + sum(p["peakDiskBytes"] for p in footprints.values())}

    def capacity(self, actor, item, state, target):
        from .contracts import Manifest, WorkloadResources
        from .repository import releases
        from .planning import ZERO, add, amount, fits, workload_resources
        app, env = authorize(self.delivery, actor, item["payload"]["applicationId"], item["payload"]["environmentId"])
        with self.delivery.repository.transaction() as records:
            release = records.one(releases, state["suspended"]["releaseId"])
            manifest = Manifest.model_validate(release["manifest"])
            declared = manifest.environments[env.kind]
            guard = self.delivery.dependencies.relocation_guard(app, env, [target], records.connection)
            capacity, _ = self.delivery.reserved_capacity(records, guard["capacity"], env.id, None)
            host = next((h for h in capacity if h.id == target), None)
            demand = ZERO
            for endpoint in state["suspended"]["active"]["instances"]:
                resources = WorkloadResources.model_validate(endpoint["resources"]) if endpoint.get("resources") else workload_resources(manifest.components[endpoint["component"]], declared.workloads[endpoint["component"]])
                demand = add(demand, amount(resources))
            if host is None or not fits(demand, (host.cpu, host.memory, host.disk)):
                raise DomainError("conflict", "Paused destination lacks current reserved capacity")

    def environment_rebase(self, snapshot, endpoint, operation):
        from .contracts import Manifest
        from .repository import releases
        with self.delivery.repository.transaction() as records:
            release = records.one(releases, snapshot["releaseId"])
        manifest = Manifest.model_validate(release["manifest"])
        variables = {}
        names = {"postgres": "DATABASE_URL", "kv": "KV_URL", "s3": "S3_ENDPOINT_URL"}
        component = endpoint.get("component")
        if component:
            for kind in manifest.components[component].resources:
                versions = snapshot.get("versions", {}).get("existing-data:" + component + "/" + kind, [])
                connections = {row["id"]: row for row in versions[2:] if isinstance(row, dict) and row.get("id")}
                for receipt in snapshot.get("migrationDataReceipts", []):
                    if receipt["parentId"] != operation["id"]:
                        continue
                    if any(row.get("clusterId") == receipt["clusterId"] for row in connections.values()) and not receipt.get("connectionEndpoints"):
                        raise DomainError("conflict", "Paused data receipt lacks frozen endpoint migration proof")
                    for mapping in receipt.get("connectionEndpoints", []):
                        original = connections.get(mapping["connectionId"])
                        if original is None or original.get("clusterId") != receipt["clusterId"]:
                            continue
                        if (original["host"], original["port"]) != (mapping["old"]["host"], mapping["old"]["port"]):
                            raise DomainError("revision_mismatch", "Frozen connection differs from migration receipt")
                        variables.setdefault(names[kind], []).append({"old": mapping["old"], "new": mapping["new"]})
        return {"variables": variables, "sourceVpsId": operation["sourceVpsId"], "targetVpsId": operation["targetVpsId"], "sourceIp": endpoint["ip"], "targetIp": self.agents.store.host(operation["targetVpsId"])["mesh_ip"]}

    def reserve_native_generation(self, item, operation, step, state):
        """The environment sequence fences both old and future resume tasks.

        CAS precedes the parent checkpoint; no native action is allowed until
        checkpoint succeeds. A crash in that gap may safely reserve again.
        """
        from platform_backend.modules.vps.migration_authority import require_parent
        saved = step.get("nativeGeneration")
        if saved is not None:
            if state.get("sequence", 0) != saved:
                raise DomainError("revision_mismatch", "Paused native generation was superseded")
            return state
        baseline = fingerprint(state)
        with self.delivery.repository.transaction(write=True) as records:
            require_parent(records.connection, operation["id"], operation["sourceVpsId"], operation["targetVpsId"])
            current = records.environment(item["payload"]["environmentId"])
            if fingerprint(current) != baseline or current["operationId"]:
                raise DomainError("revision_mismatch", "Paused generation reservation lost CAS")
            current["sequence"] = current.get("sequence", 0) + 1
            records.save_environment(current)
            state = deepcopy(current)
        step["nativeGeneration"] = state["sequence"]
        step["pausedBaseline"] = fingerprint(state)
        self.checkpoint(operation)
        return state

    def advance(self, actor, item, operation, step):
        if item["kind"] == "paused-consumer":
            return self.remote(actor, item, operation, step)
        from platform_backend.modules.vps.migration_authority import require_parent
        state = self.read(actor, item)
        source, target = operation["sourceVpsId"], operation["targetVpsId"]
        def check():
            with self.delivery.repository.transaction() as records:
                plan = require_parent(records.connection, operation["id"], source, target)
                if not any(row["id"] == item["id"] and row["kind"] == "paused-application" and row["payload"] == item["payload"] for row in plan["items"]):
                    raise DomainError("forbidden", "Suspension is outside the approved migration")
        check()
        marker = operation["id"] + ":" + item["id"]
        if state["suspended"].get("migrationReceipt", {}).get("id") == marker:
            return self.retire(actor, item, operation, state["suspended"]["migrationReceipt"], check)
        if state["revision"] != item["payload"]["revision"]:
            raise DomainError("revision_mismatch", "Suspension changed after migration approval")
        state = self.reserve_native_generation(item, operation, step, state)
        from platform_backend.modules.vps.migration_authority import migration_scope
        with migration_scope(operation["id"]):
            self.capacity(actor, item, state, target)
        baseline = fingerprint(state)
        if step.setdefault("pausedBaseline", baseline) != baseline:
            raise DomainError("revision_mismatch", "Frozen suspension changed during transfer")
        self.checkpoint(operation)
        snapshot = deepcopy(state["suspended"])
        moved = []
        for endpoint in snapshot["active"]["instances"]:
            if endpoint["vpsId"] == source:
                moved.append((endpoint["id"], endpoint, snapshot["proofs"][endpoint["id"]]))
        gateway = snapshot["active"]["gateway"]
        if gateway["vpsId"] == source:
            from platform_backend.infrastructure.delivery.routes import gateway_identity
            identity = gateway_identity(SimpleNamespace(id=item["payload"]["environmentId"]))
            proof = item["payload"].get("pausedGatewayProof")
            if not proof:
                raise DomainError("conflict", "Paused gateway requires an immutable approved proof")
            moved.append((identity, gateway, proof))
        ctx = SimpleNamespace(job={"id": operation["id"], "generation": step["nativeGeneration"], "fence": 1}, check=check)
        receipts = step.setdefault("pausedTransfers", {})
        for identity, endpoint, proof in moved:
            checkpoint = receipts.setdefault(identity, {})
            checkpoint.setdefault("sourceProof", deepcopy(proof))
            checkpoint.setdefault("snapshotId", "paused-" + hashlib.sha256((marker + identity).encode()).hexdigest())
            node = SimpleNamespace(instanceId=identity, vpsId=source)
            destination = SimpleNamespace(instanceId=identity, vpsId=target)
            sid = "paused-" + hashlib.sha256((marker + identity).encode()).hexdigest()
            def call(where, action, payload):
                check()
                return self.agents.call(where, action, payload, ctx, action + "-" + identity, feature=FEATURE)
            call(node, "delivery-paused-proof", {**proof, "snapshotId": sid, "archiveBound": item["payload"]["pausedFootprints"][identity]["archiveBound"]})
            if "archive" not in checkpoint:
                checkpoint["archive"] = call(node, "delivery-paused-export", {**proof, "snapshotId": sid, "archiveBound": item["payload"]["pausedFootprints"][identity]["archiveBound"]})
                self.checkpoint(operation)
            archive = checkpoint["archive"]
            if not checkpoint.get("uploaded"):
                upload = SimpleNamespace(vpsId=target, directory="restore")
                chunks, digest, size = [], hashlib.sha256(), 0
                for index, block in enumerate(self.agents.export(node, sid)):
                    check(); digest.update(block); size += len(block)
                    self.agents.upload(upload, sid, index, block, restore=True)
                    chunks.append({"index": index, "size": len(block), "sha256": hashlib.sha256(block).hexdigest()})
                if (size, digest.hexdigest()) != (archive["size"], archive["sha256"]):
                    raise DomainError("conflict", "Paused archive checksum changed")
                self.agents.publish(upload, sid, chunks, restore=True)
                checkpoint["uploaded"] = True
                self.checkpoint(operation)
            if "destination" not in checkpoint:
                checkpoint["destination"] = call(destination, "delivery-paused-import", {"snapshotId": sid, "sha256": archive["sha256"], "rootfsImageId": archive["rootfsImageId"], "archiveBound": item["payload"]["pausedFootprints"][identity]["archiveBound"], "environmentRebase": self.environment_rebase(snapshot, endpoint, operation)})
                self.checkpoint(operation)
            result = checkpoint["destination"]
            call(destination, "delivery-paused-proof", {"snapshotId": sid, "expectedContainerId": result["containerId"], "expectedImageId": result["imageId"]})
            endpoint.update(vpsId=target, ip=result["ip"])
            new_proof = {"expectedContainerId": result["containerId"], "expectedImageId": result["imageId"]}
            if endpoint is gateway:
                snapshot["gatewayProof"] = new_proof
            else:
                snapshot["proofs"][identity] = new_proof
        snapshot["migrationReceipt"] = {"id": marker, "nativeGeneration": step["nativeGeneration"], "sourceRetained": True, "transfers": deepcopy(receipts)}
        configuration = deepcopy(state["configuration"])
        configuration["hosts"] = list(dict.fromkeys(target if h == source else h for h in configuration["hosts"]))
        snapshot["configuration"] = configuration
        snapshot["configurationRevision"] = state["configurationRevision"] + 1
        snapshot["active"]["configurationRevision"] = snapshot["configurationRevision"]
        with self.delivery.repository.transaction(write=True) as records:
            require_parent(records.connection, operation["id"], source, target)
            current = records.environment(state["environmentId"] if "environmentId" in state else item["payload"]["environmentId"])
            if fingerprint(current) != baseline:
                raise DomainError("revision_mismatch", "Suspension adoption lost CAS")
            current.update(suspended=snapshot, configuration=configuration, configurationRevision=snapshot["configurationRevision"], revision=current["revision"] + 1)
            records.save_environment(current)
        return self.retire(actor, item, operation, snapshot["migrationReceipt"], check)

    def retire(self, actor, item, operation, receipt, check):
        """Only a committed destination receipt authorizes source container cleanup."""
        if not receipt.get("sourceRetained"):
            return True
        ctx = SimpleNamespace(job={"id": operation["id"], "generation": receipt["nativeGeneration"], "fence": 1}, check=check)
        for identity, transfer in receipt["transfers"].items():
            check()
            destination = SimpleNamespace(instanceId=identity, vpsId=operation["targetVpsId"])
            result = transfer["destination"]
            self.agents.call(destination, "delivery-paused-proof", {"snapshotId": transfer["snapshotId"], "expectedContainerId": result["containerId"], "expectedImageId": result["imageId"]}, ctx, "retire-destination-proof-" + identity, feature=FEATURE)
            source = SimpleNamespace(instanceId=identity, vpsId=operation["sourceVpsId"])
            self.agents.call(source, "delivery-paused-retire", {"snapshotId": transfer["snapshotId"], **transfer["sourceProof"]}, ctx, "retire-source-" + identity, feature=FEATURE)
        check()
        with self.delivery.repository.transaction(write=True) as records:
            current = records.environment(item["payload"]["environmentId"])
            saved = current.get("suspended", {}).get("migrationReceipt", {})
            if saved.get("id") != receipt["id"]:
                raise DomainError("revision_mismatch", "Suspension cleanup lost adoption proof")
            saved["sourceRetained"] = False
            records.save_environment(current)
        return True

    def remote(self, actor, item, operation, step):
        from platform_backend.modules.vps.migration_authority import require_parent
        state = self.read(actor, item)
        marker = operation["id"] + ":" + item["id"]
        def check():
            with self.delivery.repository.transaction() as records:
                plan = require_parent(records.connection, operation["id"], operation["sourceVpsId"], operation["targetVpsId"])
                if not any(row == item and row["kind"] == "paused-consumer" for row in plan["items"]):
                    raise DomainError("forbidden", "Remote paused consumer is outside approved migration")
        check()
        snapshot = deepcopy(state["suspended"])
        receipt = snapshot.get("consumerMigrationReceipt")
        if not receipt or receipt.get("id") != marker:
            if state["revision"] != item["payload"]["revision"] or fingerprint([snapshot["active"], snapshot["proofs"]]) != item["payload"]["pausedRuntimeProof"]:
                raise DomainError("revision_mismatch", "Remote paused runtime changed after planning")
            state = self.reserve_native_generation(item, operation, step, state)
            snapshot = deepcopy(state["suspended"])
            baseline = fingerprint(state)
            ctx = SimpleNamespace(job={"id": operation["id"], "generation": step["nativeGeneration"], "fence": 1}, check=check)
            transfers = step.setdefault("remotePausedTransfers", {})
            self.checkpoint(operation)
            for endpoint in snapshot["active"]["instances"]:
                identity, host = endpoint["id"], endpoint["vpsId"]
                old = snapshot["proofs"][identity]
                sid = "reconfigure-" + hashlib.sha256((marker + identity).encode()).hexdigest()
                rebase = self.environment_rebase(snapshot, endpoint, operation)
                rebase.update(sourceVpsId=host, targetVpsId=host, sourceIp=endpoint["ip"], targetIp=endpoint["ip"])
                payload = {**old, "snapshotId": sid, "environmentRebase": rebase, "archiveBound": item["payload"]["pausedFootprints"][identity]["archiveBound"]}
                if identity not in transfers:
                    result = self.agents.call(SimpleNamespace(instanceId=identity, vpsId=host), "delivery-paused-reconfigure", payload, ctx, "paused-reconfigure-" + identity, feature=FEATURE)
                    transfers[identity] = {"host": host, "payload": payload, "destination": result}
                    self.checkpoint(operation)
                result = transfers[identity]["destination"]
                snapshot["proofs"][identity] = {"expectedContainerId": result["containerId"], "expectedImageId": result["imageId"]}
            receipt = {"id": marker, "nativeGeneration": step["nativeGeneration"], "transfers": deepcopy(transfers), "finished": False}
            snapshot["consumerMigrationReceipt"] = receipt
            with self.delivery.repository.transaction(write=True) as records:
                require_parent(records.connection, operation["id"], operation["sourceVpsId"], operation["targetVpsId"])
                current = records.environment(item["payload"]["environmentId"])
                if fingerprint(current) != baseline:
                    raise DomainError("revision_mismatch", "Remote paused consumer adoption lost CAS")
                current.update(suspended=snapshot, revision=current["revision"] + 1)
                records.save_environment(current)
        if receipt["finished"]:
            return True
        ctx = SimpleNamespace(job={"id": operation["id"], "generation": receipt["nativeGeneration"], "fence": 1}, check=check)
        for identity, transfer in receipt["transfers"].items():
            check()
            self.agents.call(SimpleNamespace(instanceId=identity, vpsId=transfer["host"]), "delivery-paused-reconfigure-finish", {**transfer["payload"], "newContainerId": transfer["destination"]["containerId"]}, ctx, "paused-reconfigure-finish-" + identity, feature=FEATURE)
        check()
        with self.delivery.repository.transaction(write=True) as records:
            current = records.environment(item["payload"]["environmentId"])
            saved = current.get("suspended", {}).get("consumerMigrationReceipt", {})
            if saved.get("id") != marker:
                raise DomainError("revision_mismatch", "Remote paused consumer completion lost CAS")
            saved["finished"] = True
            records.save_environment(current)
        return True
