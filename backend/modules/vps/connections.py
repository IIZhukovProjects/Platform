from __future__ import annotations
import json
import time
from platform_backend.common.errors import DomainError
from . import repository
from .models import HostKeyConfirmation, SshConnectionChange
from .access import require_host
from platform_backend.infrastructure.ssh import (
    inspect_host_key as inspect_key,
    trust_host_key,
)


def confirm_host_key(store, id: str, body: HostKeyConfirmation, *, inspector=None):
    row = require_host(store, id)
    public = json.loads(row["public"])
    raw = repository.secret_setting(store, "hostkey:" + body.challengeId)
    if not raw:
        raise DomainError("not_found", "Host key challenge not found")
    challenge = store.decrypt(raw)
    if (
        challenge["hostId"] != id
        or challenge["host"] != public["sshHost"]
        or challenge["port"] != public["sshPort"]
        or (challenge["expiresAt"] < time.time())
    ):
        raise DomainError(
            "conflict", "Host key challenge expired or connection changed"
        )
    if challenge["key"]["fingerprint"] != body.fingerprint:
        raise DomainError("conflict", "Host key fingerprint does not match challenge")
    current = (inspector or inspect_key)(challenge["host"], challenge["port"])
    if current != challenge["key"]:
        raise DomainError("conflict", "SSH host key changed after check")
    trust_host_key(store.state_dir, challenge, current)
    credential = store.decrypt(row["credential"])
    credential["expected_fingerprint"] = body.fingerprint
    credential["host_key_confirmation_required"] = False
    public["hostKeyFingerprint"] = body.fingerprint
    repository.consume_host_key_challenge(
        store,
        id,
        body.challengeId,
        raw,
        row["public"],
        row["credential"],
        public,
        credential,
    )
    from platform_backend.modules.vps.service import audit

    audit(store, id, "host-key.confirmed", details={"fingerprint": body.fingerprint})
    return {
        "vpsId": id,
        "hostKeyFingerprint": body.fingerprint,
        "hostKeyState": "verified",
    }


def change_connection(store, id: str, body: SshConnectionChange, if_match: str):
    row = store.host(id)
    if not row:
        raise DomainError("not_found", "VPS not found")
    public = json.loads(row["public"])
    credential = store.decrypt(row["credential"])
    revision = public.get("revision", 1)
    if if_match != f'"{revision}"':
        raise DomainError("revision_mismatch", "VPS revision mismatch")
    import re

    if body.host is not None and (
        not re.fullmatch("[a-zA-Z0-9_.:\\[\\]-]{1,253}", body.host)
    ):
        raise DomainError("invalid_input", "Invalid SSH host")
    if body.port is not None and (not 1 <= body.port <= 65535):
        raise DomainError("invalid_input", "Invalid SSH port")
    if body.username is not None and (
        not re.fullmatch("[a-zA-Z_][a-zA-Z0-9_-]{0,63}", body.username)
    ):
        raise DomainError("invalid_input", "Invalid SSH username")
    if body.password is not None and body.privateKey is not None:
        raise DomainError("invalid_input", "Choose password or privateKey")
    if body.privateKey is not None:
        from platform_backend.infrastructure.ssh import parse_private_key as _parse_key

        try:
            _parse_key(body.privateKey.get_secret_value())
        except Exception:
            raise DomainError("invalid_input", "Invalid private key")
        credential.update(private_key=body.privateKey.get_secret_value(), password=None)
    if body.password is not None:
        if not body.password.get_secret_value():
            raise DomainError("invalid_input", "Password cannot be empty")
        credential.update(password=body.password.get_secret_value(), private_key=None)
    changed = (
        body.host is not None
        and body.host != public["sshHost"]
        or (body.port is not None and body.port != public["sshPort"])
    )
    for key, field, private in [
        ("host", "sshHost", "ssh_host"),
        ("port", "sshPort", "ssh_port"),
        ("username", "sshUser", "ssh_user"),
    ]:
        value = getattr(body, key)
        if value is not None:
            public[field] = value
            credential[private] = value
    if changed:
        public["hostKeyFingerprint"] = None
        credential["expected_fingerprint"] = None
        credential["host_key_confirmation_required"] = True
    public["revision"] = revision + 1
    changed_record = repository.replace_credentials(
        store, id, row["public"], row["credential"], public, credential
    )
    if not changed_record:
        raise DomainError(
            "revision_mismatch", "Concurrent credential update; reload before retry"
        )
    from platform_backend.modules.vps.service import audit

    audit(
        store,
        id,
        "connection.updated",
        details={"hostKeyConfirmationRequired": changed},
    )
    return {
        "vpsId": id,
        "revision": revision + 1,
        "hostKeyConfirmationRequired": changed,
        "ssh": {
            "host": public["sshHost"],
            "port": public["sshPort"],
            "username": public["sshUser"],
        },
    }


def request_connection_check(store, identity, key):
    require_host(store, identity)
    return store.enqueue(identity, "vps.connection-check", {}, key)
