"""VPS operation implementations, independent of queue leasing and retry policy."""

import json
import logging
import time

import httpx
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Protocol
import agent
from platform_backend.modules.data.placement_ports import valid_snapshot
from platform_backend.infrastructure.vps.client import AgentClient, AgentHTTPError
from platform_backend.modules.vps import repository, service as state
from .readiness import await_identity
from .dns import update_project_dns
from platform_backend.infrastructure.execution import checkpoint, ReceiptWaitExpired
from platform_backend.modules.observability.collectors import ensure_default_collector
from platform_backend.modules.observability.recovery_staging import trace_configuration_paused
from platform_backend.modules.observability.service import allows_host
from sqlalchemy.exc import SQLAlchemyError


logger = logging.getLogger(__name__)


class AgentConnection(Protocol):
    def request(self, method: str, path: str, data: dict | None = None) -> dict: ...
    def close(self) -> None: ...


ClientFactory = Callable[[str, str], AgentConnection]


def read_observation(store, host, client_factory, trace_targets=None):
    client = client_factory(
        json.loads(host["public"])["agentUrl"],
        store.decrypt(host["credential"])["agent_token"],
    )
    try:
        try:
            sample = client.request("GET", "/v1/system/observation")
        except AgentHTTPError as exc:
            if exc.status_code != 404:
                raise
            sample = client.request("GET", "/v1/system")
        expires = sample.get("traceExpiresAt")
        if (allows_host(store, host['id']) and trace_targets is not None
                and type(expires) is int and expires < time.time() + 600
                and not trace_configuration_paused(store, host['id'])):
            targets = trace_targets()
            if targets:
                try:
                    client.request("PUT", "/v1/telemetry/traces", [asdict(target) for target in targets])
                except (AgentHTTPError, httpx.TransportError, OSError, TimeoutError):
                    # A telemetry configuration failure cannot hide agent health.
                    pass
    finally:
        client.close()
    summary = {
        key: sample[key]
        for key in ("observedAt", "os", "osVersion", "architecture", "bootedAt")
        if key in sample
    }
    fields = {
        "agent": ("identity", "version", "credentialGeneration", "configGeneration"),
        "configuration": ("phase", "drift"),
        "distribution": ("name", "versionId"),
        "runtime": ("dockerVersion", "composeVersion"),
        "cpu": ("cores", "usageRatio"),
        "memory": ("totalBytes", "usedBytes", "availableBytes"),
        "disk": ("totalBytes", "usedBytes", "freeBytes"),
        "docker": ("runningCount",),
    }
    for group, keys in fields.items():
        value = sample.get(group)
        if isinstance(value, dict):
            summary[group] = {key: value[key] for key in keys if key in value}
        elif group == "distribution" and value is None:
            summary[group] = None
    if "dataPortBlocks" in sample:
        blocks = sample["dataPortBlocks"]
        summary["dataPortBlocks"] = blocks if valid_snapshot(blocks) else None
    return summary


def bootstrap_configuration(store, job, **overrides):
    """Transient installer context; callbacks are not persisted in network JSON."""
    config = store.network()
    config.setdefault("mesh_cidr", store.config.mesh_cidr)
    config.update(
        state_dir=str(store.state_dir),
        agent_source_dir=store.config.agent_source
        or str(Path(agent.__file__).resolve().parent),
        **overrides,
    )
    config["_operation_id"] = job["id"]
    config["_persist_spec"] = lambda host_id, spec: state.persist_spec(
        store, host_id, spec
    )
    config["_current_agent_token"] = lambda host_id: store.decrypt(
        store.host(host_id)["credential"]
    )["agent_token"]
    return config


def onboard(store, job, client_factory=AgentClient):
    host = store.host(job["host_id"])
    public = json.loads(host["public"])
    credentials = store.decrypt(host["credential"])
    from .bootstrap import bootstrap_host

    config = bootstrap_configuration(store, job)
    state.step(store, job["id"], "install-agent", "running", attempt=job["fence"])
    result = bootstrap_host(
        {
            "id": host["id"],
            "name": host["name"],
            "dns_name": public.get("dnsName"),
            "mesh_ip": host["mesh_ip"],
            **credentials,
            "expected_fingerprint": public.get("hostKeyFingerprint")
            or credentials.get("expected_fingerprint"),
        },
        config,
    )
    if result.get("network"):
        store.save_network(result["network"])
    public = json.loads(store.host(host["id"])["public"])
    public.update(
        agentUrl=result["agent_url"],
        hostKeyFingerprint=result.get("host_key_fingerprint"),
        meshIp=host["mesh_ip"],
    )
    state.step(store, job["id"], "install-agent", "succeeded", attempt=job["fence"])
    configuration = result.get("configuration", {})
    for key, stage in configuration.get("stages", {}).items():
        state.step(
            store,
            job["id"],
            key,
            stage.get("status", "succeeded"),
            attempt=job["fence"],
        )
    if configuration.get("appliedGeneration"):
        state.mark_applied(store, host["id"], configuration["appliedGeneration"])
    store.save_host(host["id"], status="preparing", public=json.dumps(public))
    connection = client_factory(result["agent_url"], credentials["agent_token"])
    try:
        identity = await_identity(
            lambda: connection.request("GET", "/v1/identity"), state.AGENT_VERSION
        )
        state.observe_agent(store, host["id"], identity)
    finally:
        connection.close()
    store.save_host(host["id"], status="ready")
    try:
        ensure_default_collector(store, host["id"])
    except SQLAlchemyError:
        logger.warning("Could not enqueue the host collector for %s", host["id"])
    return (
        result
        if not result.get("network")
        else {k: v for k, v in result.items() if k != "network"}
    )


def configure(store, job):
    host = store.host(job["host_id"])
    credentials = store.decrypt(host["credential"])
    payload = json.loads(job["input"])
    from .bootstrap import _http_apply
    from platform_backend.modules.vps.repository import latest_config

    current = latest_config(store, host["id"])
    if current is None:
        raise ValueError("Initial configuration must be applied first")
    spec = store.decrypt(current["encrypted_spec"])
    spec["generation"] += 1
    spec["packages"] = payload["packages"]
    spec["ingress"] = payload["ingress"]
    spec["agent"]["terminalEnabled"] = payload["terminalEnabled"]
    spec["agent"]["token"] = credentials["agent_token"]
    spec["agent"]["reenroll"] = False
    network = store.network()
    network["_operation_id"] = job["id"]
    result = _http_apply(network, host["id"], spec, store=store)
    store.save_network(network)
    return result


def publish_dns(store, job):
    payload = json.loads(job["input"])
    from .bootstrap import publish_project_dns

    config = store.network()
    config["state_dir"] = str(store.state_dir)
    config["_operation_id"] = job["id"]
    if not payload["name"].endswith(".apps.platform.internal"):
        raise ValueError("Record outside application zone")
    if not any((row["mesh_ip"] == payload["ip"] for row in store.list_hosts())):
        raise ValueError("Unallocated private IP")
    if config.get("dns_record_owners", {}).get(payload["name"]):
        raise ValueError("Record belongs to a managed project")
    updated = publish_project_dns(config, {payload["name"]: payload["ip"]}, store=store)
    store.save_network(updated)
    return {"record": payload["name"], "ip": payload["ip"], "published": True}


def publish_delivery_dns(store, job):
    import re
    from .bootstrap import publish_project_dns

    request = json.loads(job["input"])
    name, owner, address = request["name"], request["owner"], request["ip"]
    if not re.fullmatch(r"env-[a-f0-9]+\.apps\.platform\.internal", name):
        raise ValueError("Invalid delivery DNS name")
    config = store.network()
    config["_operation_id"] = job["id"]
    config["state_dir"] = str(store.state_dir)
    records = config.setdefault("dns_records", {})
    owners = config.setdefault("dns_record_owners", {})
    if name in records and owners.get(name) != owner:
        raise ValueError("DNS name is owned by a different resource")
    if address:
        if not any(host["mesh_ip"] == address for host in store.list_hosts()):
            raise ValueError("Unallocated private IP")
        records[name], owners[name] = address, owner
    else:
        records.pop(name, None)
        owners.pop(name, None)
    store.save_network(publish_project_dns(config, {}, store=store))
    return {"record": name, "ip": address}


class AgentCommandFailure(RuntimeError):
    def __init__(self, result):
        self.result = result
        self.status = (
            result.get("status")
            if result.get("status") in ("failed", "cancelled", "needs_attention")
            else "needs_attention"
        )
        super().__init__("Agent command did not succeed")


@dataclass(frozen=True)
class ObserveJob:
    client_factory: ClientFactory

    def __call__(self, store, job):
        host = store.host(job["host_id"])
        result = read_observation(store, host, self.client_factory)
        repository.persist_observation_receipt(store, host, job, result)
        return result


@dataclass(frozen=True)
class CommandJob:
    client_factory: ClientFactory
    path: str
    path_fields: tuple[str, ...] = ()
    after_success: Callable | None = None

    def __call__(self, store, job):
        host = store.host(job["host_id"])
        payload = json.loads(job["input"])
        path = self.path.format(**payload)
        body = {
            key: value for key, value in payload.items() if key not in self.path_fields
        }
        body["commandId"] = job["id"]
        client = self.client_factory(
            json.loads(host["public"])["agentUrl"],
            store.decrypt(host["credential"])["agent_token"],
        )
        try:
            result = client.request("POST", path, body)
            deadline = time.monotonic() + store.config.command_wait_seconds
            while result.get("status") in ("queued", "running"):
                checkpoint()
                if time.monotonic() >= deadline:
                    raise ReceiptWaitExpired(
                        "Remote command may still be running; reconcile receipt before retry"
                    )
                time.sleep(0.5)
                result = client.request("GET", "/v1/commands/" + job["id"])
            if result.get("status") != "succeeded":
                raise AgentCommandFailure(result)
            if self.after_success is not None:
                self.after_success(store, host, job, payload, result)
            return result
        finally:
            client.close()


def project_stopped(store, host, job, payload, result):
    update_project_dns(store, host, payload["projectId"], operation_id=job["id"])
    result["privateEndpoints"] = []


@dataclass(frozen=True)
class CancelCommandJob:
    client_factory: ClientFactory

    def __call__(self, store, job):
        host = store.host(job["host_id"])
        payload = json.loads(job["input"])
        client = self.client_factory(
            json.loads(host["public"])["agentUrl"],
            store.decrypt(host["credential"])["agent_token"],
        )
        try:
            return client.request(
                "POST", "/v1/commands/" + payload["commandId"] + "/cancel", {}
            )
        finally:
            client.close()
