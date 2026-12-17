"""Platform control-runtime migration provider; native guardian owns outages.

This never reuses a local CLI session, calls arbitrary SSH or imports secrets
into operation records. A private target is not a completed migration: traffic
CAS/deployment proofs, monitor references and source-retirement ACK are required.
"""

import hashlib
import json
import time
from ipaddress import IPv4Address
import httpx
from copy import deepcopy

from sqlalchemy import select, update

from platform_backend.common.errors import DomainError
from platform_backend.modules.traffic.models import PoolSpec, ProxyNode
from platform_backend.modules.observability.repository import delivery_safety_configurations
from platform_backend.modules.observability.monitoring_repository import monitoring, monitoring_payload
from .access import agent_client
from .repository import audit


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def api_reference_transform(config, source, target):
    """Refs-only change: retain every Telegram field and encrypted credential."""
    result = config.model_copy(deep=True)
    result.platformApiVpsIds = list(dict.fromkeys(target if item == source else item for item in config.platformApiVpsIds))
    if result.platformApiVpsIds != config.platformApiVpsIds:
        result.generation += 1
        result.hostCollectorGeneration = None
    return result


def backend_transform(spec, source, target, projects):
    result = deepcopy(spec)
    for backend in result["backends"]:
        if not any(replica["vpsId"] == source for replica in backend["replicas"]):
            continue
        if backend["projectId"] not in projects or backend["id"] not in ("platform-ui", "platform-public-s3"):
            # Grafana/site backends are owned by the independent site provider.
            continue
        if any(replica["vpsId"] == target for replica in backend["replicas"]):
            raise DomainError("conflict", "Target already owns this Platform public backend")
        for replica in backend["replicas"]:
            if replica["vpsId"] == source:
                replica["vpsId"] = target
                replica["id"] = target + "-" + backend["id"]
    return result


class PlatformInstallationMigrationProvider:
    def __init__(self, app, store, checkpoint):
        self.app, self.store, self.checkpoint = app, store, checkpoint

    def call(self, host, method, path, body=None):
        client = agent_client(self.store, host)
        try:
            return client.request(method, path, body) if body is not None else client.request(method, path)
        except Exception:
            raise DomainError("upstream_unavailable", "Native Platform handover is unavailable; inspect its durable agent receipt") from None
        finally:
            client.close()

    def authority(self, parent):
        from .migration_authority import require_parent
        with self.store.engine.connect() as connection:
            return require_parent(connection, parent["id"], parent["sourceVpsId"], parent["targetVpsId"])

    @staticmethod
    def evidence(item):
        result = item["payload"].get("evidence") or item["payload"].get("native")
        if not isinstance(result, dict) or not result.get("runtimeId") or not result.get("proofHash"):
            raise DomainError("conflict", "Native Platform installation evidence is missing")
        return result

    def preflight(self, actor, item, source, target):
        evidence = self.evidence(item)
        blockers = list(evidence.get("blockers", []))
        reservation = evidence.get("capacity")
        if not reservation or reservation.get("cpu", 0) <= 0 or reservation.get("memory", 0) <= 0 or reservation.get("disk", 0) <= 0:
            blockers.append("Native Platform capacity reservation is missing")
        else:
            item["payload"]["reservation"] = dict(reservation)
        if any(component.get("role") == "vpn" for component in evidence.get("components", [])):
            blockers.append("VPN control components are outside this migration")
        try:
            for host in (source, target):
                capabilities = self.call(host, "GET", "/v1/data/capabilities")
                if "platform-control-runtime-handover-v1" not in capabilities.get("features", ()):
                    blockers.append("Upgrade both VPS agents for native Platform control handover")
            current = self.call(source, "GET", "/v1/platform/installation")
            if len(current["installations"]) != 1:
                blockers.append("This migration supports one native control installation per source VPS")
            native = next((value for value in current["installations"] if value["runtimeId"] == evidence["runtimeId"]), None)
            if current.get("blockers") or native is None or native.get("proofHash") != evidence["proofHash"]:
                blockers.append("Native control installation changed after inventory")
            destination = self.call(target, "GET", "/v1/platform/installation")
            if destination.get("blockers") or any(value["runtimeId"] == evidence["runtimeId"] for value in destination["installations"]):
                blockers.append("Destination already contains this installation or incomplete native evidence")
        except DomainError:
            blockers.append("Upgrade both VPS agents for native Platform installation handover")
        if any(not component.get("running") for component in evidence.get("components", [])):
            blockers.append("Source control components are not healthy and running")
        from platform_backend.modules.data.infra_repository import nodes
        with self.store.engine.connect() as connection:
            node_rows = [json.loads(raw) for raw in connection.scalars(select(nodes.c.payload))]
        # Endpoint identity must be matched to a managed node's observed mesh/port.
        matches = []
        for node in node_rows:
            host = self.store.host(node.get("vpsId")) if node.get("vpsId") else None
            port = node.get("port") or (node.get("endpoint") or {}).get("port")
            if host and port and digest([host["mesh_ip"], port, "platform"]) == evidence.get("metadataEndpointHash"):
                matches.append(node)
        if not matches or any(node.get("vpsId") == source["id"] for node in matches):
            blockers.append("Metadata endpoint needs positive managed external cluster placement proof")
        try:
            approved = self.capture_cutover(actor, source["id"], evidence, item["payload"].get("deferredGrafanaPublications", []))
            from .migration_dns import public_records
            for pool in approved["pools"]:
                if any(node["vpsId"] == source["id"] for node in pool["before"]["nodes"]):
                    pool["dnsBaseline"] = {hostname: public_records(hostname) for hostname in sorted({route["hostname"] for route in pool["before"]["routes"]})}
            item["payload"]["approvedCutover"] = approved
            item["payload"]["privateRelayProof"] = self.capture_private_relay(source, target, evidence, item["payload"].get("privateRelayHubId"))
        except DomainError as error:
            blockers.append(str(error))
        return sorted(set(blockers))

    def advance(self, actor, item, parent, step):
        self.authority(parent)
        source = self.store.host(parent["sourceVpsId"])
        target = self.store.host(parent["targetVpsId"])
        evidence = self.evidence(item)
        if evidence.get("blockers"):
            raise DomainError("conflict", "Native Platform installation layout is blocked")
        if not step.get("platformBinding"):
            origin = self.call(source, "GET", "/v1/identity")
            destination = self.call(target, "GET", "/v1/identity")
            binding = {"migrationId": parent["id"], "runtimeId": evidence["runtimeId"],
                "sourceVpsId": source["id"], "targetVpsId": target["id"],
                "sourceAgentId": origin["identity"], "targetAgentId": destination["identity"],
                "sourceMesh": source["mesh_ip"], "targetMesh": target["mesh_ip"], "proofHash": evidence["proofHash"]}
            step["platformBinding"] = binding
            if "approvedCutover" not in item["payload"]:
                raise DomainError("conflict", "Approved Platform publication snapshot is missing")
            step["platformCutover"] = deepcopy(item["payload"]["approvedCutover"])
            step["privateRelayProof"] = item["payload"].get("privateRelayProof")
            if "api" in {component["role"] for component in evidence["components"]} and not step["privateRelayProof"]:
                raise DomainError("conflict", "Approved private API relay closure is missing")
            self.checkpoint(parent)
        binding = step["platformBinding"]
        if binding["runtimeId"] != evidence["runtimeId"] or binding["proofHash"] != evidence["proofHash"]:
            raise DomainError("conflict", "Platform handover binding changed")
        if not step.get("platformSubmitted"):
            # Every remote mutation is preceded by a durable intention. A lost
            # response is resumed against the exact same native journal/key.
            self.authority(parent)
            step["message"] = "Preparing native control-runtime handover"
            self.checkpoint(parent)
            key = self.call(target, "POST", "/v1/platform/handovers/key", binding)
            step["platformTargetPublicKey"] = key["publicKey"]
            self.checkpoint(parent)
            self.authority(parent)
            envelope = self.call(source, "POST", "/v1/platform/handovers/export", {**binding, "targetPublicKey": key["publicKey"]})
            self.authority(parent)
            step["platformSubmissionIntent"] = True
            self.checkpoint(parent)
            self.call(target, "POST", "/v1/platform/handovers", {**binding, "envelope": envelope["envelope"]})
            step["platformSubmitted"] = True
            self.checkpoint(parent)
        receipt = self.call(target, "GET", "/v1/platform/handovers/" + parent["id"])
        if any(receipt.get(key) != binding[key] for key in ("migrationId", "runtimeId", "sourceVpsId", "targetVpsId", "proofHash")):
            raise DomainError("conflict", "Native Platform receipt belongs to a different migration")
        if receipt.get("grantExpiresAt", 0) < time.time() + 300:
            self.authority(parent)
            self.checkpoint(parent)
            key = {"publicKey": step["platformTargetPublicKey"]} if step.get("platformTargetPublicKey") else self.call(target, "POST", "/v1/platform/handovers/key", binding)
            self.authority(parent)
            renewed = self.call(source, "POST", "/v1/platform/handovers/renew", {**binding, "targetPublicKey": key["publicKey"]})
            self.authority(parent)
            self.checkpoint(parent)
            self.call(target, "POST", "/v1/platform/handovers/" + parent["id"] + "/grant", {**binding, "envelope": renewed["envelope"]})
            if receipt["state"] == "needs_attention":
                self.authority(parent)
                self.checkpoint(parent)
                self.call(target, "POST", "/v1/platform/handovers/" + parent["id"] + "/recover")
                return False
        if receipt["state"] == "needs_attention":
            raise DomainError("conflict", "Native Platform handover needs recovery; source retained")
        if receipt["state"] not in ("private-ready", "committed"):
            step["message"] = "Native target guardian: " + receipt["state"]
            return False
        if not receipt.get("sourceFenced") or not receipt.get("sourceRetained"):
            raise DomainError("conflict", "Native source fence proof is incomplete")
        self.retarget_private_relay(parent, step)
        if not self.cutover(actor, parent, step):
            return False
        self.authority(parent)
        step["message"] = "Confirming public cutover and retained source retirement"
        self.checkpoint(parent)
        receipt = self.call(target, "POST", "/v1/platform/handovers/" + parent["id"] + "/confirm")
        if receipt.get("state") != "committed" or not receipt.get("sourceRetired") or not receipt.get("publicCutoverVerified"):
            raise DomainError("conflict", "Platform source retirement is not acknowledged")
        step["platformReceipt"] = {key: receipt[key] for key in ("migrationId", "runtimeId", "proofHash", "state", "sourceRetained", "sourceRetired", "publicCutoverVerified")}
        self.checkpoint(parent)
        return True

    def capture_cutover(self, actor, source, evidence, deferred_grafana=()):
        with self.store.engine.connect() as connection:
            monitors = delivery_safety_configurations(connection)
        projects = {config.platformProjectId for config in monitors if config.platformProjectId}
        if not projects:
            raise DomainError("conflict", "Owning Platform project is not authoritatively configured")
        roles = {component["role"] for component in evidence["components"]}
        public_required = bool(roles.intersection({"api", "ui"}))
        pools = []
        for pool in self.app.state.traffic.list(actor):
            spec = pool.spec.model_dump()
            for backend in spec["backends"]:
                if any(replica["vpsId"] == source for replica in backend["replicas"]):
                    if backend["projectId"] not in projects or backend["id"] not in ("platform-ui", "platform-public-s3", "grafana"):
                        raise DomainError("conflict", "Unknown source public backend cannot be adopted")
                    if backend["id"] == "grafana":
                        identity = {key: value for key, value in backend.items() if key != "replicas"}
                        replicas = [replica for replica in backend["replicas"] if replica["vpsId"] == source]
                        if not any(proof.get("poolId") == pool.id and proof.get("backend") == identity and all(replica in proof.get("replicas", []) for replica in replicas) for proof in deferred_grafana):
                            raise DomainError("conflict", "Grafana source publication needs an approved matching zone migration")
                    elif any(replica["port"] != (8000 if backend["id"] == "platform-public-s3" else 18101) for replica in backend["replicas"] if replica["vpsId"] == source):
                        raise DomainError("conflict", "Unknown source public backend port cannot be adopted")
                    if backend["id"] in ("platform-ui", "platform-public-s3"):
                        from platform_backend.modules.projects.repository import ProjectRepository
                        service = ProjectRepository(self.store.engine).one("services", backend["serviceId"])
                        if service.key != backend["id"] or service.applicationId != backend["applicationId"]:
                            raise DomainError("conflict", "Unknown source public backend cannot be adopted")
            source_edge = any(node["vpsId"] == source for node in spec["nodes"])
            if source_edge and any(backend["projectId"] not in projects for backend in spec["backends"]):
                raise DomainError("conflict", "Shared ingress still contains non-Platform consumers")
            if source_edge or any(backend["projectId"] in projects and backend["id"] in ("platform-ui", "platform-public-s3")
                   and any(replica["vpsId"] == source for replica in backend["replicas"]) for backend in spec["backends"]):
                pools.append({"id": pool.id, "revision": pool.revision, "before": spec})
        ui_routes = [route for pool in pools for route in pool["before"]["routes"]
                     if any(backend["id"] == route["backendPoolId"] == "platform-ui" and backend["projectId"] in projects
                            and any(replica["vpsId"] == source for replica in backend["replicas"])
                            for backend in pool["before"]["backends"])]
        if public_required and not ui_routes:
            raise DomainError("conflict", "API/UI migration requires an owning Platform public route")
        return {"projects": sorted(projects), "pools": pools,
                "publicationNotRequired": not public_required,
                "monitors": [{"zoneId": config.zoneId, "before": config.model_dump(mode="json")}
                    for config in monitors if source in config.platformApiVpsIds]}

    def cutover(self, actor, parent, step):
        source, target = parent["sourceVpsId"], parent["targetVpsId"]
        service = self.app.state.traffic
        cutover = step["platformCutover"]
        for saved in cutover["pools"]:
            current = service.get(actor, saved["id"])
            desired = backend_transform(saved["before"], source, target, set(cutover["projects"]))
            previous_edge = next((node for node in desired["nodes"] if node["vpsId"] == source), None)
            if previous_edge:
                if any(node["vpsId"] == target for node in desired["nodes"]):
                    raise DomainError("conflict", "Target already owns this Platform ingress edge")
                try:
                    address = str(IPv4Address(json.loads(self.store.host(target)["public"])["sshHost"]))
                except (ValueError, KeyError):
                    raise DomainError("conflict", "Destination ingress requires an explicit public IPv4 address") from None
                desired["nodes"].append(ProxyNode(vpsId=target, bindAddress=address, httpPort=previous_edge["httpPort"]).model_dump())
            final = deepcopy(desired)
            if previous_edge:
                final["nodes"] = [node for node in final["nodes"] if node["vpsId"] != source]
            if current.spec.model_dump() == saved["before"] and current.revision == saved["revision"]:
                self.authority(parent)
                self.checkpoint(parent)
                service.update(actor, current.id, PoolSpec.model_validate(desired), current.revision)
                return False
            actual = current.spec.model_dump()
            is_final = bool(previous_edge and actual == final and current.revision == saved["revision"] + 2)
            if not is_final and (actual != desired or current.revision != saved["revision"] + 1):
                raise DomainError("revision_mismatch", "Platform public routing changed during migration")
            deployments = service.deployments(actor, current.id)
            if {deployment.vpsId for deployment in deployments if deployment.enabled} != {node["vpsId"] for node in actual["nodes"]}:
                raise DomainError("conflict", "Platform routing deployment inventory is incomplete")
            for deployment in deployments:
                if deployment.status in ("failed", "needs_attention", "cancelled"):
                    raise DomainError("conflict", "Platform public routing deployment needs recovery")
                if deployment.status != "succeeded" or deployment.appliedRevision != current.revision:
                    step["message"] = "Waiting for verified Platform public routing deployment"
                    return False
            if previous_edge and not is_final:
                if not self.edge_dns_drained(parent, step, saved, desired, previous_edge):
                    return False
                self.authority(parent)
                self.checkpoint(parent)
                service.update(actor, current.id, PoolSpec.model_validate(final), current.revision)
                return False
            # Real HTTPS checks after native route deployments and DNS cutover.
            for route in actual["routes"]:
                backend = next(backend for backend in actual["backends"] if backend["id"] == route["backendPoolId"])
                if backend["projectId"] in cutover["projects"] and backend["id"] == "platform-public-s3":
                    scheme = "https" if route["tls"] == "automatic" else "http"
                    url = scheme + "://" + route["hostname"] + route["pathPrefix"].rstrip("/") + "/__platform_migration_origin_probe__"
                    try:
                        response = httpx.get(url, timeout=5, follow_redirects=False, trust_env=False)
                    except httpx.HTTPError:
                        raise DomainError("upstream_unavailable", "Public object origin probe is unavailable") from None
                    if response.status_code != 404 or response.headers.get("cache-control") != "no-store":
                        raise DomainError("upstream_unavailable", "Public object origin isolation probe failed")
                if backend["projectId"] in cutover["projects"] and backend["id"] == "platform-ui":
                    scheme = "https" if route["tls"] == "automatic" else "http"
                    for path in ("/", "/readyz"):
                        try:
                            response = httpx.get(scheme + "://" + route["hostname"] + path, timeout=5, follow_redirects=False, trust_env=False)
                        except httpx.HTTPError:
                            raise DomainError("upstream_unavailable", "Platform public readiness probe is unavailable") from None
                        if response.status_code != 200:
                            raise DomainError("upstream_unavailable", "Platform public readiness probe failed")
        for saved in cutover["monitors"]:
            from platform_backend.modules.observability.models import MonitoringConfiguration
            expected = MonitoringConfiguration.model_validate(saved["before"])
            desired = api_reference_transform(expected, source, target)
            self.authority(parent)
            self.checkpoint(parent)
            with self.store.engine.begin() as connection:
                from .migration_authority import require_parent
                require_parent(connection, parent["id"], source, target)
                row = connection.execute(select(monitoring).where(monitoring.c.zone_id == saved["zoneId"]).with_for_update()).mappings().first()
                if row is None:
                    raise DomainError("conflict", "Platform monitoring configuration disappeared")
                actual = MonitoringConfiguration.model_validate_json(row["payload"])
                if actual == desired:
                    continue
                if actual != expected:
                    raise DomainError("revision_mismatch", "Platform monitoring references changed during migration")
                changed = connection.execute(update(monitoring).where(monitoring.c.zone_id == saved["zoneId"], monitoring.c.payload == row["payload"]).values(payload=monitoring_payload(desired)))
                if changed.rowcount != 1:
                    raise DomainError("revision_mismatch", "Platform monitoring reference CAS was lost")
                audit(self.store, source, "vps.migration.platform-api-references", operation_id=parent["id"],
                      actor=actor.user_id, details={"zoneId": saved["zoneId"], "targetVpsId": target}, connection=connection)
        return True

    def edge_dns_drained(self, parent, step, saved, desired, previous):
        target = next(node for node in desired["nodes"] if node["vpsId"] == parent["targetVpsId"])
        from .migration_dns import public_records
        delay = 300
        try:
            for hostname in sorted({route["hostname"] for route in desired["routes"]}):
                current = public_records(hostname)
                original = saved.get("dnsBaseline", {}).get(hostname)
                if original is None:
                    raise DomainError("conflict", "Original Platform DNS TTL proof is missing")
                delay = max(delay, original["ttl"], current["ttl"])
                if target["bindAddress"] not in current["addresses"] or previous["bindAddress"] in current["addresses"]:
                    saved.pop("dnsVerifiedAt", None)
                    step["message"] = "Update Platform ingress DNS to the prepared target; old edge retained"
                    return False
        except DomainError:
            saved.pop("dnsVerifiedAt", None)
            raise
        if not saved.get("dnsVerifiedAt"):
            saved["dnsVerifiedAt"] = time.time()
            self.checkpoint(parent)
        if time.time() - saved["dnsVerifiedAt"] < delay:
            step["message"] = "Waiting for the original Platform DNS cache interval to drain"
            return False
        return True

    def capture_private_relay(self, source, target, evidence, approved_hub=None):
        if "api" not in {component["role"] for component in evidence["components"]}:
            return {"publicationNotRequired": True}
        network = self.store.network()
        hub_ref = network.get("hub_host")
        if not hub_ref:
            raise DomainError("conflict", "Private API hub identity is missing")
        if approved_hub != hub_ref["id"]:
            raise DomainError("conflict", "Private API hub inspection needs an approved non-protected plan identity")
        hub = self.store.host(hub_ref["id"])
        if hub is None or hub["id"] in (source["id"], target["id"]):
            raise DomainError("conflict", "API relocation involving the private hub requires a separate listener handover")
        capabilities = self.call(hub, "GET", "/v1/data/capabilities")
        if "platform-private-api-relay-v1" not in capabilities.get("features", ()):
            raise DomainError("conflict", "Upgrade the approved private API hub agent for relay handover")
        identity = self.call(hub, "GET", "/v1/identity")
        proof = self.call(hub, "POST", "/v1/platform/private-relay/inspect", {"runtimeId": evidence["runtimeId"]})
        if source["mesh_ip"] not in proof["upstreams"] or target["mesh_ip"] in proof["upstreams"] or proof["hubMesh"] != network.get("mesh_hub_ip"):
            raise DomainError("conflict", "Private API relay closure differs from the approved installation")
        return {"hubId": hub["id"], "agentIdentity": identity["identity"], "proof": proof}

    def retarget_private_relay(self, parent, step):
        saved = step.get("privateRelayProof")
        if saved and saved.get("publicationNotRequired"):
            return
        if not saved:
            raise DomainError("conflict", "Private API relay closure is missing")
        hub = self.store.host(saved["hubId"])
        self.authority(parent)
        identity = self.call(hub, "GET", "/v1/identity")
        if identity["identity"] != saved["agentIdentity"]:
            raise DomainError("conflict", "Approved private relay agent identity changed")
        if not step.get("privateRelayReceipt"):
            self.checkpoint(parent)
            result = self.call(hub, "POST", "/v1/platform/private-relay/retarget", {"migrationId": parent["id"], "proof": saved["proof"],
                "sourceMesh": self.store.host(parent["sourceVpsId"])["mesh_ip"], "targetMesh": self.store.host(parent["targetVpsId"])["mesh_ip"]})
            step["privateRelayReceipt"] = result
            self.checkpoint(parent)
        else:
            result = self.call(hub, "POST", "/v1/platform/private-relay/inspect", {"runtimeId": saved["proof"]["runtimeId"]})
            if result != step["privateRelayReceipt"]:
                raise DomainError("conflict", "Private API relay changed after handover")
        desired = [self.store.host(parent["targetVpsId"])["mesh_ip"] if address == self.store.host(parent["sourceVpsId"])["mesh_ip"] else address for address in saved["proof"]["upstreams"]]
        if result["upstreams"] != desired:
            raise DomainError("conflict", "Private API source upstream remains after handover")
        token = self.store.config.control_token
        if not token:
            raise DomainError("conflict", "Authenticated private API readiness is unavailable")
        try:
            from platform_backend.infrastructure import traced_http
            with traced_http.Client(timeout=5, trust_env=False, follow_redirects=False) as client:
                response = client.get("http://" + saved["proof"]["hubMesh"] + ":8000/api/v1/vps/" + parent["targetVpsId"], headers={"Authorization": "Bearer " + token})
                if response.status_code != 200 or response.json().get("id") != parent["targetVpsId"]:
                    raise ValueError("Invalid readiness")
        except Exception:
            raise DomainError("upstream_unavailable", "Authenticated private API hub readiness failed") from None
