"""Privileged download of the exact already-persisted desired host enrollment."""
import hmac
import json
from pathlib import Path

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.vps.enrollment import agent_archive,render_enrollment
from . import repository
from .access import require_host


def export_enrollment(store,actor,host_id):
    actor.require("vps.agent.manage")
    actor.require("vps.prepare")
    host=require_host(store,host_id)
    agent=repository.ensure_agent(store,host_id)
    if host["status"]=="detached" or agent["status"]=="revoked" or agent["desired_status"]=="revoked":
        raise DomainError("conflict","Re-enroll the host before exporting its agent installer")
    latest=repository.latest_config(store,host_id)
    if not latest:raise DomainError("conflict","Prepare desired host configuration before export")
    spec=store.decrypt(latest["encrypted_spec"])
    credential=store.decrypt(host["credential"])
    token=credential.get("agent_token")
    if not token or not hmac.compare_digest(spec["agent"]["token"],token):
        raise DomainError("conflict","Prepare enrollment using the current agent credential")
    import agent as package
    source=store.config.agent_source or str(Path(package.__file__).resolve().parent)
    artifact=render_enrollment(spec,agent_archive(source))
    # Do not return a source/config snapshot superseded during rendering.
    current=require_host(store,host_id)
    fresh=repository.latest_config(store,host_id)
    state=repository.ensure_agent(store,host_id)
    if (not fresh or fresh["id"]!=latest["id"] or current["credential"]!=host["credential"]
            or current["status"]=="detached" or state["status"]=="revoked" or state["desired_status"]=="revoked"):
        raise DomainError("conflict","Host enrollment changed during export")
    repository.audit(store,host_id,"agent.enrollment.export",actor=actor.user_id,
        details={"configurationId":latest["id"],"generation":artifact.generation,"artifactSha256":artifact.sha256})
    return artifact



def request_preparation(store,actor,host_id,idempotency,preparation=None):
    actor.require("vps.agent.manage");actor.require("vps.prepare")
    host=require_host(store,host_id);state=repository.ensure_agent(store,host_id)
    if host['status'] in ('ready','detached') or state['status']=='revoked' or state['desired_status']=='revoked':
        raise DomainError('conflict','Initial script preparation requires an unready, active enrollment; use explicit upgrade/re-enrollment otherwise')
    payload={}
    if preparation is not None:
        if (json.loads(host['public']).get('enrollmentMode')!='ssh-script'
                or state['applied_generation'] or state['remote_identity']
                or repository.latest_config(store,host_id) is None):
            raise DomainError('conflict','Initial settings require an unconfirmed manual enrollment')
        payload=Preparation.model_validate(preparation).model_dump(mode='json')
    owner=None if actor.admin and actor.user_id=='service:control' and actor.session_id is None else actor
    try:return store.enqueue(host_id,'vps.enrollment.prepare',payload,idempotency,actor=owner)
    except ValueError:raise DomainError('conflict','Enrollment preparation idempotency conflict') from None



def request_confirmation(store, actor, host_id, idempotency):
    actor.require("vps.agent.manage")
    actor.require("vps.prepare")
    host = require_host(store, host_id)
    agent = repository.ensure_agent(store, host_id)
    if (host["status"] in ("ready", "detached") or agent["status"] == "revoked"
            or agent["desired_status"] == "revoked"):
        raise DomainError("conflict", "Initial script confirmation requires an unready, active enrollment")
    if json.loads(host["public"]).get("enrollmentMode") != "ssh-script":
        raise DomainError("conflict", "Prepare script enrollment before confirmation")
    latest = repository.latest_config(store, host_id)
    if not latest:
        raise DomainError("conflict", "Enrollment has not been prepared")
    owner = None if actor.admin and actor.user_id == "service:control" and actor.session_id is None else actor
    try:
        return store.enqueue(host_id, "vps.enrollment.confirm", {"configurationId": latest["id"]},
                             idempotency, actor=owner)
    except ValueError:
        raise DomainError("conflict", "Enrollment confirmation idempotency conflict") from None


def commit_confirmation(store, host, latest, spec, identity, observed):
    """Atomically acknowledge only the exact still-current desired enrollment."""
    import hashlib
    import json
    import time
    from sqlalchemy import select, update
    from . import service as state
    from .state_repository import agents, configs
    digest = hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if (identity.get("status") != "ready" or not identity.get("identity")
            or identity.get("version") != state.AGENT_VERSION
            or identity.get("configGeneration") != spec["generation"]
            or observed.get("hostId") != host["id"] or observed.get("phase") != "applied"
            or observed.get("desiredGeneration") != spec["generation"]
            or observed.get("appliedGeneration") != spec["generation"]
            or observed.get("drift") != "in_sync" or observed.get("digest") != digest):
        raise DomainError("conflict", "Live agent did not confirm the exact enrollment")
    with store.engine.begin() as connection:
        current = connection.execute(select(repository.hosts).where(
            repository.hosts.c.id == host["id"]).with_for_update()).mappings().one()
        agent = connection.execute(select(agents).where(
            agents.c.host_id == host["id"]).with_for_update()).mappings().one()
        fresh = connection.execute(select(configs).where(configs.c.host_id == host["id"])
            .order_by(configs.c.generation.desc()).limit(1)).mappings().one()
        if (current["status"] == "detached" or current["credential"] != host["credential"]
                or agent["status"] == "revoked" or agent["desired_status"] == "revoked"
                or fresh["id"] != latest["id"] or agent["desired_generation"] != spec["generation"]
                or identity.get("credentialGeneration") != agent["credential_generation"]):
            raise DomainError("conflict", "Enrollment changed before acknowledgement")
        from platform_backend.infrastructure.execution import checkpoint
        checkpoint(connection)
        repository.observe_agent(store, host["id"], identity, connection=connection)
        connection.execute(update(repository.hosts).where(repository.hosts.c.id == host["id"])
                           .values(status="ready", updated_at=time.time()))



from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from agent.src.modules.configuration import Packages, Ingress


class InitialSettings(BaseModel):
    """Package ownership, never identity/network/credential overrides."""
    model_config=ConfigDict(extra='forbid')
    packages:Packages=Field(default_factory=lambda:Packages(nginx=True))
    ingress:Ingress=Field(default_factory=lambda:Ingress(enabled=True))
    terminalEnabled:bool=Field(default=True,strict=True)

    @model_validator(mode='after')
    def coherent(self):
        if not self.packages.wireguard:
            raise ValueError('Initial enrollment requires managed WireGuard tools')
        if self.ingress.enabled and not self.packages.nginx:
            raise ValueError('Ingress requires nginx')
        return self


class Preparation(BaseModel):
    model_config=ConfigDict(extra='forbid')
    expectedGeneration:int=Field(ge=0,strict=True)
    settings:InitialSettings


class InitialHostKey(BaseModel):
    """Explicit operator assertion, independently checked using provider console."""
    model_config = ConfigDict(extra="forbid")
    sshHost: str = Field(min_length=1, max_length=253)
    sshPort: int = Field(default=22, ge=1, le=65535, strict=True)
    keyType: Literal["ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521"]
    keyData: str = Field(min_length=1, max_length=16384)
    fingerprint: str = Field(pattern=r"^SHA256:[A-Za-z0-9+/]{43}$")


def confirm_initial_host_key(store, actor, host_id, body, if_match):
    """Pin a fresh script enrollment; never rotate an existing enrolled identity."""
    import base64
    import hashlib
    import time
    import paramiko
    from sqlalchemy import select, update, insert
    from .state_repository import agents, audit_events
    actor.require("vps.agent.manage")
    actor.require("vps.prepare")
    actor.require("vps.connection.update")
    body = InitialHostKey.model_validate(body)
    try:
        raw = base64.b64decode(body.keyData, validate=True)
        key = paramiko.PKey.from_type_string(body.keyType, raw)
        if key.asbytes() != raw or key.get_name() != body.keyType or (body.keyType == "ssh-rsa" and key.get_bits() < 2048):
            raise ValueError("Invalid public key")
    except Exception:
        raise DomainError("invalid_input", "Invalid SSH public key") from None
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
    if not hmac.compare_digest(fingerprint, body.fingerprint):
        raise DomainError("invalid_input", "SSH public key does not match the independently verified fingerprint")
    require_host(store, host_id)
    repository.ensure_agent(store, host_id)
    with store.engine.begin() as connection:
        if store.engine.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        host = connection.execute(select(repository.hosts).where(
            repository.hosts.c.id == host_id).with_for_update()).mappings().one()
        agent = connection.execute(select(agents).where(
            agents.c.host_id == host_id).with_for_update()).mappings().one()
        public, credential = json.loads(host["public"]), store.decrypt(host["credential"])
        if (host["status"] in ("ready", "detached") or public.get("enrollmentMode") != "ssh-script"
                or agent["status"] == "revoked" or agent["desired_status"] == "revoked"
                or agent["remote_identity"] or agent["applied_generation"]):
            raise DomainError("conflict", "Console key confirmation is restricted to fresh script enrollment")
        revision = public.get("revision", 1)
        if if_match != '"' + str(revision) + '"':
            raise DomainError("revision_mismatch", "VPS revision changed before initial key confirmation")
        if public["sshHost"] != body.sshHost or public["sshPort"] != body.sshPort:
            raise DomainError("conflict", "Console key does not match the configured SSH endpoint")
        if any(pin and pin != fingerprint for pin in
               (public.get("hostKeyFingerprint"), credential.get("expected_fingerprint"))):
            raise DomainError("conflict", "Initial console confirmation cannot replace an existing SSH key pin")
        if public.get("hostKeyFingerprint") == fingerprint:
            return {"vpsId": host_id, "hostKeyFingerprint": fingerprint, "revision": revision,
                    "hostKeyState": "verified", "verificationSource": "operator-supplied"}
        public.update(hostKeyFingerprint=fingerprint, revision=revision+1,
            hostKeyVerification={"source": "operator-supplied", "actor": actor.user_id, "verifiedAt": time.time()})
        credential.update(expected_fingerprint=fingerprint, host_key_confirmation_required=False)
        connection.execute(update(repository.hosts).where(repository.hosts.c.id == host_id)
            .values(public=json.dumps(public), credential=store.encrypt(credential), updated_at=time.time()))
        connection.execute(insert(audit_events).values(id=repository.identifier("audit"),host_id=host_id,
            action="host-key.initial-console-confirmed",actor=actor.user_id,operation_id=None,
            created_at=time.time(),details=json.dumps({"fingerprint": fingerprint,"source": "operator-supplied",
                "sshHost": body.sshHost,"sshPort": body.sshPort})))
    return {"vpsId": host_id, "hostKeyFingerprint": fingerprint, "revision": revision+1,
            "hostKeyState": "verified", "verificationSource": "operator-supplied"}
