"""Initial desired enrollment only: no SSH, HTTP or host-ready acknowledgement."""

import hashlib
import json

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.modules.vps import repository
from platform_backend.modules.vps import service as state

from . import bootstrap
from .jobs import bootstrap_configuration


def prepare_enrollment(store, job):
    checkpoint()
    state.authorize_queued_command(store, job)
    host = store.host(job["host_id"])
    agent = state.ensure_agent(store, host["id"])
    if (
        host["status"] in ("ready", "detached")
        or agent["status"] == "revoked"
        or agent["desired_status"] == "revoked"
    ):
        raise DomainError(
            "conflict", "Initial script enrollment cannot replace a ready/revoked host"
        )
    public = json.loads(host["public"])
    credentials = store.decrypt(host["credential"])
    config = bootstrap_configuration(store, job)
    previous = repository.latest_config(store, host["id"])
    if previous:
        config.setdefault("host_specs", {})[host["id"]] = store.decrypt(
            previous["encrypted_spec"]
        )
    preparation = None
    raw_preparation = json.loads(job["input"])
    if raw_preparation != {}:
        from platform_backend.modules.vps.enrollment import Preparation

        preparation = Preparation.model_validate(raw_preparation)
        if (
            public.get("enrollmentMode") != "ssh-script"
            or agent["applied_generation"]
            or agent["remote_identity"]
            or previous is None
        ):
            raise DomainError(
                "conflict", "Initial settings require an unconfirmed manual enrollment"
            )
        config["_persist_spec"] = lambda host_id, spec: state.persist_spec(
            store, host_id, spec, expected_generation=preparation.expectedGeneration
        )
    bootstrap._agent_archive(config["agent_source_dir"])
    node = {
        **credentials,
        "id": host["id"],
        "name": host["name"],
        "dns_name": public.get("dnsName"),
        "mesh_ip": host["mesh_ip"],
        "ssh_host": public.get("sshHost", credentials.get("ssh_host")),
        "ssh_port": public.get("sshPort", credentials.get("ssh_port", 22)),
        "ssh_user": public.get("sshUser", credentials.get("ssh_user", "root")),
    }
    prepared = (
        bootstrap.prepare_host(
            node, config, initial_settings=preparation.settings.model_dump(mode="json")
        )
        if preparation is not None
        else bootstrap.prepare_host(node, config)
    )
    config, spec = prepared["network"], prepared["configuration"]
    for name in ("_persist_spec", "_current_agent_token"):
        config.pop(name, None)
    checkpoint()
    state.authorize_queued_command(store, job)
    store.save_network(config)
    if preparation is None:
        public.update(
            agentUrl="http://" + prepared["address"] + ":1111",
            enrollmentMode="ssh-script",
        )
        store.save_host(host["id"], public=json.dumps(public), status="preparing")
    repository.update_agent(store, host["id"], desired_version=state.AGENT_VERSION)
    return dict(
        vpsId=host["id"],
        phase="prepared",
        desiredGeneration=spec["generation"],
        desiredDigest=hashlib.sha256(
            json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        agentVersion=state.AGENT_VERSION,
        enrollmentPath="/api/v1/vps/" + host["id"] + "/enrollment",
    )


def confirm_enrollment(store, job, client_factory):
    """Publish a prepared mesh peer, then require the live native agent's proof."""
    import base64
    import copy

    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    from platform_backend.modules.vps.enrollment import commit_confirmation

    checkpoint()
    state.authorize_queued_command(store, job)
    host = store.host(job["host_id"])
    latest = repository.latest_config(store, host["id"])
    intent = json.loads(job["input"])
    if not latest or latest["id"] != intent["configurationId"]:
        raise DomainError(
            "conflict", "Enrollment configuration changed; request confirmation again"
        )
    spec = store.decrypt(latest["encrypted_spec"])
    credentials = store.decrypt(host["credential"])
    if spec["agent"]["token"] != credentials.get("agent_token"):
        raise DomainError("conflict", "Enrollment credential changed")
    config = bootstrap_configuration(store, job)
    if not spec["network"]["hub"]:
        hub_id = config["hub_host"]["id"]
        hub_latest = repository.latest_config(store, hub_id)
        if not hub_latest:
            raise DomainError("conflict", "Hub desired configuration is unavailable")
        hub_spec = store.decrypt(hub_latest["encrypted_spec"])
        public = base64.b64encode(
            X25519PrivateKey.from_private_bytes(
                base64.b64decode(spec["network"]["privateKey"])
            )
            .public_key()
            .public_bytes(Encoding.Raw, PublicFormat.Raw)
        ).decode()
        address = spec["agent"]["bind"]
        peers = [p for p in config.get("peers", []) if p["public_key"] != public]
        peers.append({"public_key": public, "allowed_ips": [address + "/32"]})
        desired = copy.deepcopy(hub_spec)
        desired["network"]["peers"] = [
            {
                "publicKey": p["public_key"],
                "allowedIps": p["allowed_ips"],
                **({"endpoint": p["endpoint"]} if p.get("endpoint") else {}),
            }
            for p in peers
        ]
        desired["dns"]["records"] = config.get("dns_records", {})
        desired["generation"] += 1
        checkpoint()
        state.authorize_queued_command(store, job)
        bootstrap._http_apply(config, hub_id, desired, store=store)
        config["peers"] = peers
        for name in ("_persist_spec", "_current_agent_token"):
            config.pop(name, None)
        store.save_network(config)
    client = client_factory(
        json.loads(host["public"])["agentUrl"], credentials["agent_token"]
    )
    try:
        identity = client.request("GET", "/v1/identity")
        observed = client.request("GET", "/v1/configuration")
    finally:
        client.close()
    checkpoint()
    state.authorize_queued_command(store, job)
    commit_confirmation(store, host, latest, spec, identity, observed)
    return {
        "vpsId": host["id"],
        "phase": "confirmed",
        "agentVersion": identity["version"],
        "appliedGeneration": spec["generation"],
    }
