"""Device ownership, bounded VPN leases and live account/role checks."""

import base64
import ipaddress
import time
from uuid import uuid4

from platform_backend.common.errors import DomainError

from .models import AuditEvent, Connection, Device


def public(row):
    return Device(
        id=row["id"],
        userId=row["user_id"],
        name=row["name"],
        publicKey=row["public_key"],
        address=row["address"],
        revoked=row["revoked"],
        expiresAt=row["expires_at"],
    )


class NetworkService:
    def __init__(self, repository, identity, settings, encrypt, decrypt):
        self.repository, self.identity, self.settings = repository, identity, settings
        self.encrypt, self.decrypt = encrypt, decrypt

    def gateway_key(self):
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        from cryptography.hazmat.primitives.serialization import (
            Encoding,
            NoEncryption,
            PrivateFormat,
            PublicFormat,
        )

        with self.repository.transaction() as records:
            key = records.key()
            if key is None:
                private = X25519PrivateKey.generate()
                secret = base64.b64encode(
                    private.private_bytes(
                        Encoding.Raw, PrivateFormat.Raw, NoEncryption()
                    )
                ).decode()
                public_key = base64.b64encode(
                    private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
                ).decode()
                records.save_key(self.encrypt({"key": secret}), public_key)
                key = records.key()
            return self.decrypt(key["private_key"])["key"], key["public_key"]

    def _session(self, row):
        session = self.identity.one("sessions", id=row["session_id"])
        now = time.time()
        if (
            not session
            or session["user_id"] != row["user_id"]
            or session["revoked"]
            or session["expires_at"] <= now
            or now - session["last_seen_at"] > self.settings.session_idle_seconds
        ):
            raise DomainError("unauthenticated", "VPN session expired")
        principal = self.identity.principal(row["user_id"])
        principal.require("network.vpn.connect")
        return session

    def register(self, actor, name, key):
        actor.require("network.vpn.connect")
        if not actor.session_id:
            raise DomainError("forbidden", "A user session is required")
        if not self.settings.vpn_endpoint:
            raise DomainError("unavailable", "VPN gateway is not configured")
        try:
            raw = base64.b64decode(key, validate=True)
            if (
                len(raw) != 32
                or raw == bytes(32)
                or base64.b64encode(raw).decode() != key
            ):
                raise ValueError()
        except ValueError:
            raise DomainError("invalid_input", "Invalid WireGuard public key") from None
        with self.repository.transaction() as records:
            rows = records.all()
            existing = next((d for d in rows if d["public_key"] == key), None)
            if existing and existing["user_id"] != actor.user_id:
                raise DomainError("conflict", "Device key is already registered")
            if (
                not existing
                and len(
                    [
                        d
                        for d in rows
                        if d["user_id"] == actor.user_id and not d["revoked"]
                    ]
                )
                >= 10
            ):
                raise DomainError(
                    "conflict", "Device limit reached; revoke an old device"
                )
            used = {d["address"] for d in rows}
            pool = ipaddress.ip_network(self.settings.vpn_cidr)
            address = (
                existing["address"]
                if existing
                else next(
                    (
                        str(ip)
                        for ip in pool.hosts()
                        if str(ip) != self.settings.vpn_address and str(ip) not in used
                    ),
                    None,
                )
            )
            if address is None:
                raise DomainError("unavailable", "VPN address pool exhausted")
            row = {
                "id": existing["id"] if existing else "device_" + uuid4().hex,
                "user_id": actor.user_id,
                "session_id": actor.session_id,
                "name": name,
                "public_key": key,
                "address": address,
                "revoked": False,
                "expires_at": 0,
            }
            session = self._session(row)
            row["expires_at"] = min(
                session["expires_at"], time.time() + self.settings.vpn_lease_seconds
            )
            records.save(row, new=existing is None)
        return self.connection(row)

    def connection(self, row):
        _, key = self.gateway_key()
        ip = self.settings.vpn_address
        return Connection(
            device=public(row),
            endpoint=self.settings.vpn_endpoint,
            gatewayPublicKey=key,
            gatewayAddress=ip,
            dns=ip,
            apiUrl=f"http://{ip}:8000",
            allowedIps=[ip + "/32"],
        )

    def listing(self, actor):
        with self.repository.transaction() as records:
            return [public(d) for d in records.all() if d["user_id"] == actor.user_id]

    def revoke(self, actor, id):
        with self.repository.transaction() as records:
            row = next(
                (
                    d
                    for d in records.all()
                    if d["id"] == id and (d["user_id"] == actor.user_id or actor.admin)
                ),
                None,
            )
            if row is None:
                raise DomainError("not_found", "Device not found")
            records.save({**row, "revoked": True, "expires_at": 0})

    def authorize(self, actor, id, address):
        with self.repository.transaction() as records:
            row = next((d for d in records.all() if d["id"] == id), None)
        if (
            not row
            or row["revoked"]
            or row["expires_at"] <= time.time()
            or row["user_id"] != actor.user_id
            or row["session_id"] != actor.session_id
        ):
            raise DomainError("forbidden", "VPN device is not active for this session")
        self._session(row)
        if address != row["address"]:
            raise DomainError(
                "forbidden", "CLI requests must originate from the device VPN address"
            )
        return public(row)

    def active_peers(self):
        with self.repository.transaction() as records:
            rows = records.all()
        result = []
        for row in rows:
            if row["revoked"] or row["expires_at"] <= time.time():
                continue
            try:
                self._session(row)
            except DomainError:
                continue
            result.append(public(row))
        return result

    def audit_events(self, actor, all_users=False):
        if all_users:
            actor.require("network.vpn.audit.read")
        return [
            AuditEvent(
                id=r["id"],
                actorUserId=r["actor_user_id"],
                deviceId=r["device_id"],
                sourceIp=r["source_ip"],
                method=r["method"],
                route=r["route"],
                targetId=r["target_id"],
                operationId=r["operation_id"],
                status=r["status"],
                createdAt=r["created_at"],
                finishedAt=r["finished_at"],
            )
            for r in self.repository.events(None if all_users else actor.user_id)
        ]
