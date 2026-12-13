"""Platform-owned routing configuration and scoped managed-HTTP discovery."""
import base64
import hashlib
import json
import ipaddress
import time
from collections import OrderedDict
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import insert, select

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import authority_advisory_lock
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.state_repository import audit_events
from platform_backend.modules.vps.repository import jobs

from .egress_contracts import InternetConfiguration, NodeObservation, NodeApplyRequest, NodeApplyReceipt
from .egress_routing import Exit, ExitState, Proxy, RoutePolicy, RouteSession, RouteUnavailable
from .discovery_selection import verified_route
from .egress_topology import compile_topology

ISSUER = "platform-internet-egress"
RUNTIME_ROUTE = "/api/v1/network/internet/routes/resolve"
RUNTIME_REPORT = "/api/v1/network/internet/observations"
NODE_OPERATIONS = "/api/v1/network/internet/node-operations"
APPLICATION_CONFIG = "/api/v1/network/internet/application/configuration"
CONTROLLER_CONFIG = "/api/v1/network/internet/controller/configuration"
SYSTEM = Principal("service:internet-egress", True)


class _SigningMaterialRequired(Exception):
    def __init__(self, proxy):
        self.proxy = proxy
        super().__init__('Current proxy signing material required')


class InternetEgressService:
    def __init__(self, repository, catalog, store, secrets, workloads, *, clock=time.time):
        self.repository, self.catalog, self.store = repository, catalog, store
        self.secrets, self.workloads, self.clock = secrets, workloads, clock
        self._verification_keys = OrderedDict()
        self._verification_keys_lock = Lock()

    @staticmethod
    def verification_key(private_pem):
        try:
            key = serialization.load_pem_private_key(private_pem.encode(), password=None)
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError
            return key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        except (ValueError, TypeError):
            raise DomainError("unavailable", "Proxy signing credential is not configured") from None

    def create_proxy_key(self, actor, vps_id):
        actor.require("network.internet.manage")
        if not self.store.host(vps_id):
            raise DomainError("not_found", "VPS not found")
        private = Ed25519PrivateKey.generate().private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        from platform_backend.modules.secrets.protected_credentials import credential,PROXY_SIGNING
        with self.repository.transaction() as records:
            secret = self.secrets.create(actor, "VPN proxy " + vps_id + " signing key",
                "Platform-only signing key; VPN nodes receive the public verification key", [], private,connection=records.connection)
            credential(records.connection,secret.id,secret.currentVersion,PROXY_SIGNING,reserve=True)
        return {"vpsId": vps_id, "signingSecretRef": secret.id,
                "signingSecretVersion": secret.currentVersion, "verificationKey": self.verification_key(private)}

    def proxy_signing_key(self,proxy):
        from platform_backend.modules.secrets.protected_credentials import credential,PROXY_SIGNING
        with self.secrets.repository.audited_read_transaction() as records:
            credential(records.connection,proxy.signingSecretRef,proxy.signingSecretVersion,PROXY_SIGNING)
            value=self.secrets.reveal(SYSTEM,proxy.signingSecretRef,proxy.signingSecretVersion,
                connection=records.connection)['value']
            credential(records.connection,proxy.signingSecretRef,proxy.signingSecretVersion,PROXY_SIGNING)
        # A successfully decrypted read stays audited even if crypto validation
        # fails. Keep this outside the committed private-read transaction.
        self.verification_key(value)
        return value

    def proxy_verification_key(self,proxy):
        # Cache only immutable public cryptographic material. Callers must still
        # validate the current secret version/purpose and controller authority
        # before returning it; no positive authorization is cached here.
        identity=(proxy.signingSecretRef,proxy.signingSecretVersion)
        with self._verification_keys_lock:
            if identity not in self._verification_keys:
                self._verification_keys[identity]=self.verification_key(self.proxy_signing_key(proxy))
            self._verification_keys.move_to_end(identity)
            result=self._verification_keys[identity]
            while len(self._verification_keys)>512:self._verification_keys.popitem(last=False)
            return result

    def _catalog_scope(self, scope, connection=None):
        app = self.catalog.one("applications", scope.applicationId, connection=connection)
        env = self.catalog.one("environments", scope.environmentId, connection=connection)
        service = self.catalog.one("services", scope.serviceId, connection=connection)
        if (app.projectId != scope.projectId or env.applicationId != app.id
                or service.applicationId != app.id or service.discoveryStatus != "present"):
            raise DomainError("forbidden", "Internet binding scope does not match the catalog")

    def _labels(self, connection=None):
        return {row["id"]: json.loads(row["public"]).get("labels", {})
                for row in self.store.list_hosts(connection=connection) if row["status"] != "detached"}

    @staticmethod
    def _audit(records, actor, action, revision, now, operation_id=None):
        records.connection.execute(insert(audit_events).values(
            id="audit_" + uuid4().hex, host_id=None, action=action,
            actor=actor.user_id, operation_id=operation_id, created_at=now,
            details=json.dumps({"revision": revision})))

    @staticmethod
    def _required_nodes(configuration):
        return {g.vpsId for g in configuration.topology.gateways} | {
            ident for pool in configuration.topology.pools for ident in pool.exits}

    @staticmethod
    def _retiring_nodes(records, revision, active):
        # Durable tombstones outlive queue retention and offline nodes.
        return records.pending_retirements() - active

    def get_configuration(self, actor):
        actor.require("network.internet.read")
        # This view issues no permissions. Read committed metadata as one
        # snapshot instead of queuing the admin UI behind grant mutations.
        with self.repository.read_snapshot() as records:
            revision, payload = records.config()
            return {"revision": revision, "configuration": payload,
                    "observations": records.nodes()}

    def configure(self, actor, configuration, expected_revision, idempotency_key):
        actor.require("network.internet.manage")
        if not idempotency_key or len(idempotency_key) > 256:
            raise DomainError("invalid_input", "Idempotency-Key is required")
        configuration = InternetConfiguration.model_validate(configuration)
        try:
            compiled = compile_topology(configuration.topology, self._labels())
        except ValueError:
            raise DomainError("invalid_input", "Internet topology does not match VPS assignments") from None
        if configuration.transportAddressSpace:
            space = configuration.transportAddressSpace
            networks = (ipaddress.ip_network(space.ipv4Network), ipaddress.ip_network(space.ipv6Network))
            management = [ipaddress.ip_network(value) for value in (self.store.config.mesh_cidr, self.store.config.vpn_cidr)]
            for network in networks:
                if any(network.version == other.version and network.overlaps(other) for other in management):
                    raise DomainError("invalid_input", "Transport address space overlaps management VPN")
                if any(network.version == ipaddress.ip_interface(address).version
                        and network.overlaps(ipaddress.ip_interface(address).network)
                        for ingress in configuration.ingresses for address in ingress.serverAddresses):
                    raise DomainError("invalid_input", "Transport address space overlaps internet devices")
        for ingress in configuration.ingresses:
            if ingress.directProfileId is not None and self._labels().get(ingress.vpsId,{}).get('region')!='RU':
                raise DomainError('invalid_input','WG direct routing requires an explicitly Russian ingress')
            for address in ingress.serverAddresses:
                network = ipaddress.ip_interface(address).network
                for management in (self.store.config.mesh_cidr, self.store.config.vpn_cidr):
                    other = ipaddress.ip_network(management)
                    if network.version == other.version and network.overlaps(other):
                        raise DomainError("invalid_input", "Internet device network overlaps management VPN")
        if configuration.controller is None:
            raise DomainError("invalid_input", "A VPN controller assignment is required")
        scopes = (*configuration.bindings, configuration.controller)
        for scope in scopes:
            self._catalog_scope(scope)
        if configuration.controller and configuration.controller.vpsId not in self._labels():
            raise DomainError("not_found", "VPN controller VPS not found")
        for proxy in configuration.proxies:
            if (urlsplit(proxy.url).port or 443)!=8443:
                raise DomainError('invalid_input','Managed relay requires the assigned fixed port8443')
            actor.require('secret.reveal')
            self.verification_key(self.secrets.reveal(actor, proxy.signingSecretRef, proxy.signingSecretVersion)["value"])
        for ingress in configuration.ingresses:
            if ingress.privateKeySecretRef:
                self.secrets.authorize_reference(actor, ingress.privateKeySecretRef)
                value = self.secrets.reveal(actor, ingress.privateKeySecretRef, ingress.privateKeySecretVersion)["value"]
                from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
                try:
                    key = X25519PrivateKey.from_private_bytes(base64.b64decode(value, validate=True))
                    public = base64.b64encode(key.public_key().public_bytes(
                        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
                    if public != ingress.publicKey:
                        raise ValueError
                except (ValueError, TypeError):
                    raise DomainError("invalid_input", "Ingress secret does not match its WireGuard public key") from None
        now = self.clock()
        with self.repository.transaction() as records:
            # The network lock is already held. Serialize the final scope check with catalog deletion.
            authority_advisory_lock(records.connection, 721411)
            for scope in scopes:
                self._catalog_scope(scope, connection=records.connection)
            revision, previous = records.config()
            controller = configuration.controller
            required = self._required_nodes(configuration)
            if previous:
                previous_config = InternetConfiguration.model_validate(previous)
                required |= self._required_nodes(previous_config)
                required |= self._retiring_nodes(records, revision, self._required_nodes(previous_config))
            payload = {"revision": expected_revision + 1,
                "ownerGeneration": configuration.ownerGeneration,
                "requiredNodes": sorted(required),
                "configurationHash": hashlib.sha256(configuration.model_dump_json().encode()).hexdigest()}
            idem_scope = controller.vpsId + ":internet.reconcile:" + actor.user_id + ":" + idempotency_key
            old_operation = records.connection.execute(select(jobs).where(
                jobs.c.idempotency == idem_scope)).mappings().first()
            if old_operation:
                old_payload = json.loads(old_operation["input"])
                if (old_payload.get("configurationHash") != payload["configurationHash"]
                        or old_payload.get("revision") != expected_revision + 1):
                    raise DomainError("conflict", "Idempotency key was reused for a different configuration")
                payload = old_payload
            try:
                operation = self.store.enqueue(controller.vpsId, "internet.reconcile",
                    payload, idempotency_key, connection=records.connection, actor=actor)["id"]
            except ValueError:
                raise DomainError("conflict", "Idempotency key was reused for a different configuration") from None
            if old_operation:
                return {"desiredRevision": expected_revision + 1, "operationId": operation,
                        "status": "superseded" if json.loads(old_operation["result"] or "{}").get("supersededBy")
                        else "applied" if json.loads(old_operation["result"] or "{}").get("applied")
                        else old_operation["status"] if old_operation["status"] in ("needs_attention", "failed", "cancelled") else "pending"}
            if revision != expected_revision:
                raise DomainError("revision_mismatch", "Internet configuration revision changed")
            if previous and configuration.ownerGeneration < previous["ownerGeneration"]:
                raise DomainError("conflict", "Controller generation cannot move backwards")
            try:
                records.reconcile_allocations(compiled.links,
                    configuration.transportAddressSpace.model_dump(mode="json") if configuration.transportAddressSpace else None,
                    revision+1)
                from platform_backend.modules.vps.control_routes import check_data_ports
                check_data_ports(records.connection,records.allocations())
            except ValueError as exc:
                raise DomainError("invalid_input", str(exc)) from None
            from platform_backend.modules.secrets.protected_credentials import credential,PROXY_SIGNING
            for proxy in configuration.proxies:
                credential(records.connection,proxy.signingSecretRef,proxy.signingSecretVersion,PROXY_SIGNING,reserve=True)
            desired = configuration.model_dump(mode="json")
            # The shared durable operations queue is used, not a second job stack.
            active = self._required_nodes(configuration)
            previous_active = self._required_nodes(InternetConfiguration.model_validate(previous)) if previous else set()
            records.reactivate(active)
            for ident in previous_active - active:
                records.retire(ident, revision + 1, configuration.ownerGeneration)
            records.save_config(revision + 1, desired, new=previous is None)
            from .transport_delivery import withdraw_retired_in_transaction
            withdraw_retired_in_transaction(self.store,self.secrets,records.connection)
            self._audit(records, actor, "internet.configure", revision + 1, now, operation)
        return {"desiredRevision": revision + 1, "operationId": operation, "status": "pending"}

    def bind_instance(self, workload_id, *, instance_id, host_id, release_id):
        """Trusted delivery-only call. No HTTP endpoint accepts these fields."""
        current = self.workloads.repository.get(workload_id)
        if not current or current["revoked"] or not self.store.host(host_id):
            raise DomainError("conflict", "Cannot bind an inactive workload or VPS")
        with self.repository.transaction() as records:
            old = records.location(workload_id)
            expected = dict(id=workload_id, instance_id=instance_id, host_id=host_id, release_id=release_id)
            if old:
                if old != expected:
                    raise DomainError("conflict", "Workload location is immutable")
            else:
                records.bind_location(workload_id, instance_id, host_id, release_id)

    def _workload(self, records, workload, *, lock=False):
        from platform_backend.infrastructure.database import authority_is_read
        if lock:
            from platform_backend.modules.observability.repository import workload_identities
            row=records.connection.execute(select(workload_identities).where(
                workload_identities.c.id==workload['id']).with_for_update(read=authority_is_read(records.connection))).mappings().first()
            current=dict(row) if row else None
        else:
            current = self.workloads.repository.get(workload["id"], connection=records.connection)
        location = records.location(workload["id"])
        if not current or current["revoked"] or not location:
            raise DomainError("forbidden", "A live instance-bound workload is required")
        if lock:
            from platform_backend.modules.vps.repository import hosts
            host=records.connection.execute(select(hosts).where(hosts.c.id==location['host_id']).with_for_update(read=authority_is_read(records.connection), key_share=not authority_is_read(records.connection))).mappings().first()
        else:
            host = self.store.host(location["host_id"], connection=records.connection)
        if not host or host["status"] == "detached":
            raise DomainError("forbidden", "Workload VPS is unavailable")
        return current, location

    def controller_configuration(self, workload, *, verification_proxy_ids=None):
        with self.repository.transaction(read_authority=True) as records:
            current, location = self._workload(records, workload)
            revision, raw = records.config()
            if not raw:
                raise DomainError("unavailable", "Internet configuration is not installed")
            config = InternetConfiguration.model_validate(raw)
            if (not config.controller or not config.controller.matches_workload(current)
                    or config.controller.vpsId != location["host_id"]):
                raise DomainError("forbidden", "Workload is not the assigned VPN controller")
            self._catalog_scope(config.controller, records.connection)
        requested={p.vpsId for p in config.proxies} if verification_proxy_ids is None else set(verification_proxy_ids)
        if not requested<={p.vpsId for p in config.proxies}:raise DomainError('forbidden','Unassigned relay signing peer')
        key_proxies=[p for p in config.proxies if p.vpsId in requested]
        verification_keys = {proxy.vpsId: self.proxy_verification_key(proxy) for proxy in key_proxies}
        with self.repository.transaction(read_authority=True) as records:
            # Secret-store reads above use an independent audited transaction.
            # Revalidate authority and revision after it, before returning data.
            current, location = self._workload(records, workload)
            fresh_revision, fresh_raw = records.config()
            if fresh_revision != revision or fresh_raw != raw:
                raise DomainError("revision_mismatch", "Internet configuration changed during delivery")
            from platform_backend.modules.secrets.protected_credentials import credential,PROXY_SIGNING
            for proxy in key_proxies:
                credential(records.connection,proxy.signingSecretRef,proxy.signingSecretVersion,PROXY_SIGNING)
            self._catalog_scope(config.controller, records.connection)
            active = self._required_nodes(config)
            retiring = self._retiring_nodes(records, revision, active)
            rows = {row["id"]: row for row in self.store.list_hosts(connection=records.connection)}
            try:
                compile_topology(config.topology, {
                    ident: json.loads(row["public"]).get("labels", {})
                    for ident, row in rows.items() if row["status"] != "detached"})
            except ValueError:
                raise DomainError("unavailable", "Internet VPS assignments require reconciliation") from None
            nodes = []
            for ident in sorted(active | retiring | {client.sourceVpsId for client in config.topology.clients}):
                row = rows.get(ident)
                if not row:
                    # Retirement stays visible even if inventory was removed.
                    nodes.append(dict(vpsId=ident, name=ident, status="detached",
                        transportHost=None, meshAddress=None, labels={}))
                    continue
                public = json.loads(row["public"])
                nodes.append(dict(vpsId=ident, name=row["name"], status=row["status"],
                    transportHost=public.get("sshHost"), meshAddress=row["mesh_ip"],
                    labels={key: value for key, value in public.get("labels", {}).items()
                            if key in ("type", "region", "vpn.proxy", "vpn.ingress", "vpn.exit")}))
            if any(ingress.directProfileId is not None and json.loads(rows[ingress.vpsId]['public']).get('labels',{}).get('region')!='RU' for ingress in config.ingresses):
                raise DomainError('unavailable','WG direct routing ingress region requires reconciliation')
            allocations = records.allocations()
            records_nodes = self.published_dns_observations(records)
            revoked = records.inactive_subjects()
            disabled_bindings = []
            for binding in config.bindings:
                try:
                    self._catalog_scope(binding, records.connection)
                except DomainError as exc:
                    if exc.code not in ("not_found", "forbidden"):
                        raise
                    disabled_bindings.append(binding.id)
        issued_at = self.clock()
        return {"issuedAt": issued_at, "validUntil": issued_at + 60,
                "revision": revision, "configuration": raw, "verificationKeys": verification_keys,
                "retiringNodes": sorted(retiring), "nodes": nodes, "revokedSubjects": revoked, "allocations": allocations,
                "disabledBindingIds": sorted(disabled_bindings),
                "observations": [node for node in records_nodes if node["vpsId"] in active | retiring]}

    def published_dns_observations(self,records):
        result=[]
        for value in records.nodes():
            if value.get('gatewayDNS') is not None:
                try:
                    from .dns_readiness import confirm
                    confirm(self,records,NodeObservation.model_validate(value))
                except (DomainError,ValueError,KeyError,TypeError):
                    # Read-only projection: retain stored evidence for diagnostics,
                    # but never publish an old proof after a newer pending/failed
                    # WG operation, revoked controller or expired listener proof.
                    value={**value,'gatewayDNS':None,'gatewayDNSOperationId':None,
                        'deviceRevision':0,'devicePolicyHash':None,'deviceValidUntil':None}
            result.append(value)
        return result

    def application_configuration(self, workload):
        """Read-only app replicas; controller mutations remain host-bound."""
        with self.repository.transaction(read_authority=True) as records:
            current, location = self._workload(records, workload)
            revision, raw = records.config()
            if not raw:
                raise DomainError("unavailable", "Internet configuration is not installed")
            config = InternetConfiguration.model_validate(raw)
            if not config.controller or not config.controller.matches_workload(current):
                raise DomainError("forbidden", "Workload is not the assigned VPN application")
            self._catalog_scope(config.controller, records.connection)
            active = self._required_nodes(config)
            inventory_ids = active | {client.sourceVpsId for client in config.topology.clients}
            rows = {row["id"]: row for row in self.store.list_hosts(connection=records.connection)}
            from .relay_metrics import application_telemetry,host_usage
            telemetry=application_telemetry(self,records)
            from .transport_metrics import application_telemetry as transport_telemetry
            transport_metrics=transport_telemetry(self,records)
            nodes = []
            for ident in sorted(inventory_ids):
                row = rows.get(ident)
                public = json.loads(row["public"]) if row else {}
                nodes.append(dict(vpsId=ident, name=row["name"] if row else ident,
                    status=row["status"] if row else "detached", transportHost=public.get("sshHost"),
                    meshAddress=row["mesh_ip"] if row else None,
                    resources=host_usage(row["observation"],self.clock()) if row and ident in active else None,
                    labels={key: value for key, value in public.get("labels", {}).items()
                            if key in ("type", "region", "vpn.proxy", "vpn.ingress", "vpn.exit")}))
            observations = [node for node in self.published_dns_observations(records) if node["vpsId"] in active]
            from .metric_history import telemetry_scope
            from .wg_forward_readiness import configured_paths
            forwarding = configured_paths(self,records)
        now = self.clock()
        return dict(issuedAt=now, validUntil=now + 60, revision=revision,
            ownerGeneration=config.ownerGeneration, topology=config.topology.model_dump(mode="json"),
            ingresses=[ingress.model_dump(mode="json", exclude={"privateKeySecretRef", "privateKeySecretVersion"})
                       for ingress in config.ingresses], nodes=nodes, observations=observations,wgForwarding=forwarding,relayTelemetry=telemetry,transportTelemetry=transport_metrics,
            telemetryScope=telemetry_scope(config.controller))

    def _node_authority(self, records, workload, request, *, require_forwarding=True):
        current, location = self._workload(records, workload)
        revision, raw = records.config()
        if not raw:
            raise DomainError("unavailable", "Internet configuration is not installed")
        config = InternetConfiguration.model_validate(raw)
        if (not config.controller or not config.controller.matches_workload(current)
                or config.controller.vpsId != location["host_id"]):
            raise DomainError("forbidden", "Workload is not the assigned controller instance")
        self._catalog_scope(config.controller, records.connection)
        if revision != request.revision or config.ownerGeneration != request.generation:
            raise DomainError("revision_mismatch", "Node operation no longer matches desired configuration")
        ingress = next((item for item in config.ingresses if item.vpsId == request.nodeId), None)
        if ingress is None or request.nodeId not in self._labels(records.connection):
            raise DomainError("forbidden", "Node is not an active assigned WireGuard ingress")
        gateway = next((item for item in config.topology.gateways if item.vpsId == request.nodeId), None)
        if not gateway or "ingress" not in gateway.roles:
            raise DomainError("forbidden", "Node ingress role was removed")
        try:
            compile_topology(config.topology, self._labels(records.connection))
        except ValueError:
            raise DomainError("unavailable", "Node assignments require reconciliation") from None
        if config.wireguardAccountGuard:
            from .account_authority import authorize_catalog
            authorize_catalog(records.connection,request)
        if require_forwarding:
            pools = {pool.id: set(pool.exits) for pool in config.topology.pools}
            devices = {device.id: device for device in request.catalog.devices}
            for ident, exit_id in request.selections.items():
                device = devices.get(ident)
                if (not device or not device.enabled or device.deleted or exit_id not in pools[gateway.poolId]
                        or (device.exitPool is not None and exit_id not in device.exitPool)):
                    raise DomainError("forbidden", "Device exit selection is not authorized")
            from .wg_forward_delivery import guard_node_policy
            guard_node_policy(self,records.connection,workload,request)
        return current, config

    def submit_node(self, workload, request, idempotency_key):
        request = NodeApplyRequest.model_validate(request)
        if not idempotency_key or len(idempotency_key) > 256:
            raise DomainError("invalid_input", "Idempotency-Key is required")
        actor = Principal("service:internet:" + workload["id"], True)
        with self.repository.transaction() as records:
            self._node_authority(records, workload, request)
            payload = {"workloadId": workload["id"], "request": request.model_dump(mode="json")}
            try:
                job = self.store.enqueue(request.nodeId, "internet.node.apply", payload, idempotency_key,
                                         connection=records.connection, actor=actor)
            except ValueError:
                raise DomainError("conflict", "Node operation idempotency key changed payload") from None
            self._audit(records, actor, "internet.node.apply", request.revision, self.clock(), job["id"])
        if job["status"]=="succeeded":return self.node_operation(workload,job["id"])
        return {"operationId": job["id"], "status": job["status"], "revision": request.revision, "result": None}

    def node_operation(self, workload, identity):
        with self.repository.transaction(read_authority=True) as records:
            job = records.connection.execute(select(jobs).where(jobs.c.id == identity)).mappings().first()
            if not job or job["kind"] != "internet.node.apply":
                raise DomainError("not_found", "Node operation not found")
            stored = json.loads(job["input"])
            request = NodeApplyRequest.model_validate(stored["request"])
            current, location = self._workload(records, workload)
            _, raw = records.config()
            config = InternetConfiguration.model_validate(raw) if raw else None
            if (not config or not config.controller or not config.controller.matches_workload(current)
                    or config.controller.vpsId != location["host_id"]):
                raise DomainError("forbidden", "Workload is not the current assigned controller")
            self._catalog_scope(config.controller, records.connection)
            result = json.loads(job["result"] or "{}")
            receipt = NodeApplyReceipt.model_validate(result["receipt"]).model_dump() if result.get("receipt") else None
            return {"operationId": identity, "status": job["status"], "revision": request.revision, "result": receipt}

    def authorize_node_job(self, job):
        payload = json.loads(job["input"])
        if job.get("actor_user_id") != "service:internet:" + payload["workloadId"]:
            raise DomainError("forbidden", "Node operation has no trusted controller provenance")
        request = NodeApplyRequest.model_validate(payload["request"])
        with self.repository.transaction(read_authority=True) as records:
            self._node_authority(records, {"id": payload["workloadId"]}, request)
        return request, payload["workloadId"]

    def node_dispatch(self, job):
        request, workload_id = self.authorize_node_job(job)
        with self.repository.transaction(read_authority=True) as records:
            saved = records.dispatch(job["id"])
        if saved is not None:
            return saved
        # Public keys are revealed in an independently audited transaction.
        # The entire root task envelope is frozen once, so replay never changes
        # idempotency digest or extends issued authority after worker restart.
        authority = self.controller_configuration({"id": workload_id},verification_proxy_ids=[])
        envelope = {"nodeId": request.nodeId, "controllerView": authority,
                    "catalog": request.catalog.model_dump(mode="json"), "sequence": request.sequence,
                    "selections": request.selections}
        with self.repository.transaction() as records:
            if not self.store.owns_lease(job, records.connection):
                from platform_backend.infrastructure.execution import LeaseLost
                raise LeaseLost("Node operation lease was lost")
            self._node_authority(records, {"id": workload_id}, request)
            saved = records.dispatch(job["id"])
            if saved is None:
                records.save_dispatch(job["id"], envelope)
                saved = envelope
        return saved

    def report(self, observations, *, actor=None, workload=None):
        now = self.clock()
        with self.repository.observation_transaction() as records:
            revision, raw = records.config()
            if not raw:
                raise DomainError("unavailable", "Internet configuration is not installed")
            config = InternetConfiguration.model_validate(raw)
            if workload:
                current, location = self._workload(records, workload, lock=True)
                if (not config.controller or not config.controller.matches_workload(current)
                        or config.controller.vpsId != location["host_id"]):
                    raise DomainError("forbidden", "Workload cannot report VPN observations")
                self._catalog_scope(config.controller, records.connection)
            else:
                actor.require("network.internet.report")
            compiled = compile_topology(config.topology, self._labels(records.connection))
            known_nodes = {g.vpsId for g in config.topology.gateways} | {
                ident for pool in config.topology.pools for ident in pool.exits}
            known_nodes |= self._retiring_nodes(records, revision, known_nodes)
            links = {(link.source_vps_id, link.exit_vps_id) for link in compiled.links}
            old = {value["vpsId"]: value for value in records.nodes()}
            parsed = [NodeObservation.model_validate(value) for value in observations]
            if len({node.vpsId for node in parsed}) != len(parsed):
                raise DomainError("invalid_input", "Duplicate node observation")
            for node in parsed:
                if (node.vpsId not in known_nodes or node.revision != revision
                        or node.generation != config.ownerGeneration
                        or not now < node.validUntil <= now + 60
                        or any((node.vpsId, exit_id) not in links for exit_id in node.readyExits)):
                    raise DomainError("conflict", "Observation does not match desired configuration")
                if node.gatewayDNS is not None:
                    from .dns_readiness import confirm
                    confirm(self,records,node)
                previous = old.get(node.vpsId)
                if previous and (node.generation, node.sequence) <= (previous["generation"], previous["sequence"]):
                    raise DomainError("conflict", "Stale node observation")
            active = self._required_nodes(config)
            if any(node.state == "retired" and node.vpsId in active for node in parsed):
                raise DomainError("conflict", "Assigned node cannot acknowledge retirement")
            for node in parsed:
                records.save_node(node.model_dump(mode="json"))
                if node.state == "retired":
                    records.acknowledge_retirement(node.vpsId, node.revision)
        return {"revision": revision, "accepted": len(parsed)}

    def transport_health(self,records,*,pairs=None):
        from .transport_readiness import ready_links
        return ready_links(self,records,pairs=pairs)

    def relay_health(self,records,*,pairs=None):
        from .relay_readiness import ready_paths
        return ready_paths(self,records,pairs=pairs)

    def _path_deadline(self,records,config,revision,proxy_id,exit_id,binding,destination,*,health=None,relays=None):
        now=self.clock()
        health=self.transport_health(records,pairs={(proxy_id,exit_id)}) if health is None else health
        until=health.get((proxy_id,exit_id))
        if until is None or until<=now:
            raise DomainError('unavailable','Current paired transport proof is required')
        relays=self.relay_health(records,pairs={(proxy_id,exit_id)}) if relays is None else relays
        relay=relays.get((proxy_id,exit_id))
        if relay is None or relay.until<=now:
            raise DomainError('unavailable','Current paired HTTP relay proof is required')
        nodes={value['vpsId']:NodeObservation.model_validate(value) for value in records.nodes()}
        proxy,exit=nodes.get(proxy_id),nodes.get(exit_id)
        if (not proxy or not exit or not proxy.ready or not exit.ready or proxy.state!='ready'
                or exit.state not in ('ready','draining') or exit_id not in proxy.readyExits
                or binding.ipFamily not in exit.ipFamilies
                or (not destination.allowUnknownHealth and (destination.id not in exit.readyTargets
                    or exit.targetFamilies is not None and binding.ipFamily not in exit.targetFamilies.get(destination.id,[])))
                or any(node.revision!=revision or node.generation!=config.ownerGeneration
                       for node in (proxy,exit))):
            raise DomainError('unavailable','Current route observations are required')
        from .http_observation_lag import deadline
        return deadline(self,records,config,proxy,exit,binding,destination,until,relay.until)

    @staticmethod
    def _route_subject(current,binding,request):
        affinity=hashlib.sha256((request.affinityKey or 'default').encode()).hexdigest()
        subject=current['id']
        if request.affinityKey is not None:
            scope=[binding.projectId,binding.applicationId,binding.environmentId,binding.serviceId]
            subject='service:'+hashlib.sha256(json.dumps(scope).encode()).hexdigest()
        return subject,affinity

    def _discovery_session_scope(self,workload,request):
        # Optimistic metadata only: no route, key, native permission or writes.
        # Close this connection before waiting for the logical-session lock;
        # all authority and ownership are checked again under that lock.
        with self.repository.read_snapshot() as records:
            current,_=self._workload(records,workload)
            _,raw=records.config()
            if not raw:raise DomainError('unavailable','Internet configuration is not installed')
            config=InternetConfiguration.model_validate(raw)
            binding=next((b for b in config.bindings if b.name==request.bindingId and b.matches_workload(current)),None)
            if not binding or not binding.enabled:
                raise DomainError('forbidden','Internet binding is not available to this workload')
            subject,affinity=self._route_subject(current,binding,request)
            if request.routeSessionId:
                saved=records.session(request.routeSessionId)
                if saved is None:raise DomainError('not_found','Route session not found')
                if saved['subject']!=subject or saved['binding']!=binding.id:
                    raise DomainError('forbidden','Route session belongs to another binding')
                affinity=saved['affinity']
            return subject,binding.id,affinity

    def _discovery_signer_hint(self, workload, request, session_scope):
        # Optimistic metadata chooses only which key to audit-read. It grants no
        # route. The admission transaction below rechecks all current authority.
        with self.repository.read_snapshot() as records:
            current, location = self._workload(records, workload)
            _, raw = records.config()
            if not raw:
                raise DomainError('unavailable', 'Internet configuration is not installed')
            config = InternetConfiguration.model_validate(raw)
            binding = next((b for b in config.bindings if b.name == request.bindingId
                            and b.matches_workload(current) and b.enabled), None)
            if binding is None:
                raise DomainError('forbidden', 'Internet binding is not available to this workload')
            subject, affinity = self._route_subject(current, binding, request)
            saved = (records.session(request.routeSessionId) if request.routeSessionId else
                     records.affinity_session(subject, binding.id, affinity, self.clock()))
            if saved:
                if saved['subject'] != subject or saved['binding'] != binding.id:
                    raise DomainError('forbidden', 'Route session belongs to another binding')
                if request.routeSessionId:
                    affinity = saved['affinity']
            if (subject, binding.id, affinity) != session_scope:
                raise DomainError('unavailable', 'Internet session scope changed during discovery')
            compiled = compile_topology(config.topology, self._labels(records.connection))
            permitted = {proxy for source, proxy in compiled.client_proxy_access
                         if source == location['host_id']}
            candidates = [p for p in config.proxies if p.vpsId in permitted]
            observations = {v['vpsId']: v for v in records.nodes()}
            candidates.sort(key=lambda p: (
                not (saved and saved['proxy_id'] == p.vpsId),
                not observations.get(p.vpsId, {}).get('ready', False),
                observations.get(p.vpsId, {}).get('score', 0), p.vpsId))
            expectation = tuple(saved[k] for k in ('id', 'subject', 'binding', 'exit_id', 'proxy_id', 'affinity')) if saved else None
            return (candidates[0] if candidates else None), expectation

    @staticmethod
    def _signer_identity(proxy):
        return proxy.vpsId, proxy.signingSecretRef, proxy.signingSecretVersion

    def resolve(self, workload, request):
        session_scope = self._discovery_session_scope(workload, request)
        hint, expected_session = self._discovery_signer_hint(workload, request, session_scope)
        signers = {}
        if hint is not None:
            try:
                signers[self._signer_identity(hint)] = self.proxy_signing_key(hint)
            except DomainError as error:
                # A stale hint must not hide a different, currently valid path.
                # The full native selection below still checks every candidate.
                if error.code not in ('conflict', 'not_found', 'unavailable'):
                    raise
        # A changed configuration or a native-verified alternate proxy can
        # require a different key. Close the entire authority transaction before
        # its separately committed audit read, then revalidate from scratch.
        for _ in range(4):
            try:
                return self._resolve_with_signers(workload, request, session_scope, signers, expected_session)
            except _SigningMaterialRequired as needed:
                identity = self._signer_identity(needed.proxy)
                if identity in signers:
                    raise DomainError('unavailable', 'Internet signing scope changed during discovery') from None
                try:
                    signers[identity] = self.proxy_signing_key(needed.proxy)
                except DomainError as error:
                    if error.code not in ('conflict', 'not_found', 'unavailable'):
                        raise
                    raise DomainError('unavailable', 'Proxy signing credential is not configured') from None
        raise DomainError('unavailable', 'Internet signing scope changed during discovery')

    def _resolve_with_signers(self, workload, request, session_scope, signers, expected_session):
        with self.repository.discovery_transaction(session_scope=session_scope) as records:
            now=self.clock()
            current, location = self._workload(records, workload, lock=True)
            revision, raw = records.config()
            if not raw:
                raise DomainError("unavailable", "Internet configuration is not installed")
            config = InternetConfiguration.model_validate(raw)
            binding = next((b for b in config.bindings if b.name == request.bindingId
                            and b.matches_workload(current)), None)
            if not binding or not binding.enabled:
                raise DomainError("forbidden", "Internet binding is not available to this workload")
            self._catalog_scope(binding, records.connection)
            compiled = compile_topology(config.topology, self._labels(records.connection))
            pool = next(pool for pool in config.topology.pools if pool.id == binding.poolId)
            destination = next(d for d in config.destinations if d.id == binding.destinationProfileId)
            permitted_proxies = {proxy for source, proxy in compiled.client_proxy_access
                                 if source == location["host_id"]}
            from .http_observation_lag import MAX_PUBLICATION_LAG
            nodes = {n["vpsId"]: NodeObservation.model_validate(n) for n in records.nodes()
                     if n["revision"] == revision and n["generation"] == config.ownerGeneration
                     and n["validUntil"] > now-MAX_PUBLICATION_LAG}
            exits = tuple(Exit(ident, ExitState(nodes[ident].state), nodes[ident].score)
                          for ident in pool.exits if ident in nodes and nodes[ident].ready
                          and binding.ipFamily in nodes[ident].ipFamilies
                          and (nodes[ident].targetFamilies is None or now-MAX_PUBLICATION_LAG<(nodes[ident].originValidUntil or 0))
                          and (destination.allowUnknownHealth or destination.id in nodes[ident].readyTargets
                              and (nodes[ident].targetFamilies is None or binding.ipFamily in nodes[ident].targetFamilies.get(destination.id,[]))))
            subject,affinity=self._route_subject(current,binding,request)
            saved = records.session(request.routeSessionId) if request.routeSessionId else records.affinity_session(
                subject, binding.id, affinity, now)
            if request.routeSessionId and saved is None:
                raise DomainError("not_found", "Route session not found")
            if saved and (saved["subject"] != subject or saved["binding"] != binding.id):
                raise DomainError("forbidden", "Route session belongs to another binding")
            actual_scope=(subject,binding.id,saved['affinity'] if request.routeSessionId else affinity)
            if actual_scope!=session_scope:
                raise DomainError('unavailable','Internet session scope changed during discovery')
            session = RouteSession(saved["id"], binding.id, saved["exit_id"], saved["proxy_id"],
                                   saved["valid_until"]) if saved else None
            if expected_session is not None and (saved is None or tuple(saved[k] for k in
                    ('id', 'subject', 'binding', 'exit_id', 'proxy_id', 'affinity')) != expected_session):
                raise DomainError('unavailable', 'Route session changed during discovery')
            # Missing/negative observations remain a cheap refusal. A recent
            # positive publication may be delayed; exact native pair and origin
            # evidence below must validate any such candidate before selection.
            eligible_exits = {exit.id for exit in exits}
            if not eligible_exits or not any(
                ident in nodes and nodes[ident].ready and nodes[ident].state == 'ready'
                and eligible_exits.intersection(nodes[ident].readyExits)
                for ident in permitted_proxies
            ):
                raise DomainError("unavailable", "No permitted internet route is available")
            candidate_pairs={(ident,exit_id) for ident in permitted_proxies
                if ident in nodes and nodes[ident].ready and nodes[ident].state=='ready'
                for exit_id in eligible_exits.intersection(nodes[ident].readyExits)}
            # Reported readiness only ranks candidates. Deep-check the policy's
            # preferred path first; remove failed edges locally and keep the
            # original sticky-exit/rotation/exclusion rules for the next choice.
            transport_health={};relay_health={}
            proxies=tuple(Proxy(ident,frozenset(exit_id for candidate,exit_id in candidate_pairs
                if candidate==ident),True,nodes[ident].score) for ident in permitted_proxies
                if ident in nodes and nodes[ident].ready and nodes[ident].state=='ready')
            def verify_pair(proxy_id,exit_id):
                pair=(proxy_id,exit_id)
                transport_health.update(self.transport_health(records,pairs={pair}))
                until=transport_health.get(pair)
                if until is None or until<=self.clock():return False
                relay_health.update(self.relay_health(records,pairs={pair}))
                try:
                    self._path_deadline(records,config,revision,proxy_id,exit_id,binding,destination,
                        health=transport_health,relays=relay_health)
                except DomainError as error:
                    if error.code!='unavailable':raise
                    return False
                return True
            try:
                choice=verified_route(RoutePolicy(binding.id,frozenset(pool.exits),frozenset(permitted_proxies),
                    binding.allowExitChangeOnPathLoss,binding.allowRotation),exits,proxies,verify_pair,
                    now=now,session=session,exclude_proxy_id=request.excludeProxyId,force_rotate=request.forceRotate)
            except RouteUnavailable:
                raise DomainError('unavailable','No permitted internet route is available') from None
            ident = saved["id"] if saved else "route_" + uuid4().hex
            session_expiry = saved["valid_until"] if saved and saved["valid_until"] > now else now + binding.sessionSeconds
            proxy = next(proxy for proxy in config.proxies if proxy.vpsId == choice.proxy_id)
            key = signers.get(self._signer_identity(proxy))
            if key is None:
                raise _SigningMaterialRequired(proxy)
            from platform_backend.modules.secrets.protected_credentials import credential, PROXY_SIGNING
            credential(records.connection, proxy.signingSecretRef, proxy.signingSecretVersion, PROXY_SIGNING)
            connection_expiry = min(now + binding.leaseSeconds, session_expiry)
            expiry = min(connection_expiry,
                self._path_deadline(records,config,revision,choice.proxy_id,choice.exit_id,binding,destination,health=transport_health,relays=relay_health))
            proxy_trust=relay_health[choice.proxy_id,choice.exit_id].proxy_trust
            if int(expiry)<=now:raise DomainError('unavailable','Route proof has insufficient remaining lifetime')
            claims = {"iss": ISSUER, "aud": proxy.vpsId, "sub": current["id"],
                "iat": int(now), "nbf": int(now), "exp": int(connection_expiry), "admitUntil": int(expiry),
                "routeSessionId": ident, "bindingId": binding.id, "exitId": choice.exit_id,
                "sourceVpsId": location["host_id"], "destinationProfileId": destination.id,
                "ipFamily": binding.ipFamily, "revision": revision, "generation": config.ownerGeneration}
            records.save_session(dict(id=ident, subject=subject, binding=binding.id,
                affinity=saved["affinity"] if saved else affinity, exit_id=choice.exit_id,
                proxy_id=choice.proxy_id, valid_until=session_expiry), new=saved is None)
            # All native grants, revocation, scope and trust were checked on
            # this same locked authority snapshot. No authority lock is released
            # between the positive check, session write and signing.
            if int(expiry) <= self.clock():
                raise DomainError('unavailable', 'Route proof expired during discovery')
            token = jwt.encode(claims, key, algorithm='EdDSA')
        # Signing, protected-credential reads and transaction exit can outlive the final
        # in-transaction check. Never emit an already-expired admission token;
        # callers can retry the explicit503 before any origin request exists.
        if int(expiry)<=self.clock():
            raise DomainError('unavailable','Route proof expired during discovery')
        return {"routeSessionId": ident, "proxyId": choice.proxy_id, "exitId": choice.exit_id,
                "proxyUrl": proxy.url, "credential": token, "proxyTrust":proxy_trust, "validUntil": int(expiry),
                "revision": revision}
