"""DB-independent native handover of a CLI-managed control runtime.

The target agent owns its fsynced journal and pulls only immutable artifacts
through a short-lived source grant. Neither the engineer session nor the
control-plane PostgreSQL is an execution dependency. Current v1 supports an
external unchanged metadata DB; local metadata, builder and VPN layouts refuse.
"""

import base64
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path, PurePosixPath

import psutil
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import Depends, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .platform_installation import (
    ROLES,
    containers,
    installation,
    private_file,
    tree_files,
)

FEATURE = "platform-control-runtime-handover-v1"
INSTALL_ROOT = re.compile(r"/opt/platform-installation/[a-zA-Z0-9_-]{1,60}\Z")
MAX_IMAGE_BYTES = 16 * 1024**3


def encoded(raw):
    return base64.b64encode(raw).decode()


def decoded(raw):
    return base64.b64decode(raw, validate=True)


def write_binary(runtime, path, raw):
    # DataRuntime.write is a text writer; capsules may contain binary keyrings.
    import tempfile

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def require_runtime_configuration(runtime, compose, rows):
    allowed = {
        "image",
        "network_mode",
        "restart",
        "init",
        "environment",
        "volumes",
        "security_opt",
        "command",
        "ports",
        "labels",
        "cpus",
        "mem_limit",
    }
    if set(compose) != {"services"} or set(compose["services"]) != set(rows):
        raise ValueError("Unsupported control compose structure")
    for role, spec in compose["services"].items():
        if role not in ROLES or set(spec) - allowed:
            raise ValueError("Unsupported control service properties")
        row = rows[role]
        (image,) = json.loads(
            runtime.run(["docker", "image", "inspect", spec["image"]])
        )
        config, host = row["Config"], row["HostConfig"]
        if row["Image"] != image["Id"]:
            raise ValueError("Control image tag differs from running image")
        expected_env = dict(
            value.split("=", 1) for value in image.get("Config", {}).get("Env", [])
        )
        expected_env.update(spec.get("environment", {}))
        if dict(value.split("=", 1) for value in config.get("Env", [])) != expected_env:
            raise ValueError("Control runtime environment drift")
        for field in ("Entrypoint", "User", "WorkingDir"):
            if (config.get(field) or None) != (
                image.get("Config", {}).get(field) or None
            ):
                raise ValueError("Control runtime process drift")
        if config.get("Cmd") != spec.get("command", image.get("Config", {}).get("Cmd")):
            raise ValueError("Control runtime command drift")
        expected_mounts = []
        for mount in spec.get("volumes", []):
            source, destination, *mode = mount.split(":")
            expected_mounts.append(("bind", source, destination, mode != ["ro"]))
        if sorted(expected_mounts) != sorted(
            (m["Type"], m["Source"], m["Destination"], m["RW"])
            for m in row.get("Mounts", [])
        ):
            raise ValueError("Control runtime mount drift")
        if bool(host.get("Init")) != bool(spec.get("init")) or host.get(
            "NetworkMode"
        ) != spec.get(
            "network_mode",
            row["Config"]["Labels"]["com.docker.compose.project"] + "_default",
        ):
            raise ValueError("Control runtime network or init drift")
        ports = {}
        for value in spec.get("ports", []):
            if not isinstance(value, str):
                raise ValueError("Unsupported control port mapping")
            address, number, container = value.split(":")
            ports.setdefault(container + "/tcp", []).append(
                {"HostIp": address, "HostPort": number}
            )
        if (host.get("PortBindings") or {}) != ports:
            raise ValueError("Control runtime port drift")
        if host.get("Privileged") or any(
            host.get(key)
            for key in (
                "CapAdd",
                "CapDrop",
                "Devices",
                "Tmpfs",
                "ExtraHosts",
                "Dns",
                "GroupAdd",
                "ReadonlyRootfs",
                "CpuQuota",
                "CpuPeriod",
                "CpuShares",
                "CpusetCpus",
                "CpusetMems",
            )
        ):
            raise ValueError("Unsupported control runtime privileges")
        expected_security = spec.get("security_opt", [])

        def normalized_security(values):
            return sorted(
                "no-new-privileges=true"
                if value
                in (
                    "no-new-privileges",
                    "no-new-privileges:true",
                    "no-new-privileges=true",
                )
                else value
                for value in values or []
            )

        if normalized_security(host.get("SecurityOpt")) != normalized_security(
            expected_security
        ):
            raise ValueError("Control runtime security policy drift")
        if host.get("Memory", 0) != spec.get("mem_limit", 0) or host.get(
            "NanoCpus", 0
        ) != int(float(spec.get("cpus", 0)) * 1000000000):
            raise ValueError("Control runtime resource limits drift")
        if host.get("RestartPolicy", {}).get("Name", "no") != spec.get("restart", "no"):
            raise ValueError("Control runtime restart policy drift")
        labels = dict(image.get("Config", {}).get("Labels") or {})
        labels.update(spec.get("labels", {}))
        actual = {
            key: value
            for key, value in (config.get("Labels") or {}).items()
            if not key.startswith("com.docker.compose.")
        }
        if labels != actual:
            raise ValueError("Control runtime labels drift")


def key_material(private, public, binding):
    shared = private.exchange(X25519PublicKey.from_public_bytes(decoded(public)))
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=json.dumps(binding, sort_keys=True).encode(),
    ).derive(shared)


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    migrationId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,90}$")
    runtimeId: str = Field(pattern=r"^ctl-[a-f0-9]{16}$")
    sourceVpsId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    targetVpsId: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,100}$")
    sourceAgentId: str = Field(pattern=r"^agent_[a-zA-Z0-9_-]{1,90}$")
    targetAgentId: str = Field(pattern=r"^agent_[a-zA-Z0-9_-]{1,90}$")
    sourceMesh: str
    targetMesh: str
    proofHash: str = Field(pattern=r"^[a-f0-9]{64}$")


class Export(Binding):
    targetPublicKey: str = Field(max_length=100)


class Start(Binding):
    envelope: SecretStr = Field(max_length=100 * 1024**2)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("Migration peer redirects are forbidden")


class Guardian:
    def __init__(self, runtime, identity):
        self.runtime, self.identity = runtime, identity
        self.root = runtime.root / "platform-handovers"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.threads = {}
        self.lock = threading.RLock()

    def directory(self, binding):
        return self.root / binding["migrationId"]

    def write(self, path, value):
        self.runtime.write(path, json.dumps(value, sort_keys=True))

    def checked(self, binding, *, target):
        if (
            binding["sourceVpsId"] == binding["targetVpsId"]
            or binding["sourceAgentId"] == binding["targetAgentId"]
        ):
            raise ValueError("Distinct source and destination are required")
        for field in ("sourceMesh", "targetMesh"):
            address = ipaddress.IPv4Address(binding[field])
            if address not in self.runtime.settings.wg_network or address.is_loopback:
                raise ValueError(
                    "Migration peers must be in the existing management network"
                )
        own = "target" if target else "source"
        if (
            binding[own + "AgentId"] != self.identity
            or binding[own + "Mesh"] != self.runtime.settings.private_ip
        ):
            raise ValueError("Migration binding does not identify this agent")

    @contextmanager
    def journal(self, binding):
        directory = self.directory(binding)
        directory.mkdir(mode=0o700, exist_ok=True)
        with (directory / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = directory / "binding.json"
            if path.exists() and json.loads(private_file(path)) != binding:
                raise ValueError("Migration journal belongs to another request")
            if not path.exists():
                self.write(path, binding)
            yield directory

    def key(self, binding):
        self.checked(binding, target=True)
        directory = self.directory(binding)
        existing_key = directory / "target-key.json"
        if existing_key.exists():
            if json.loads(private_file(directory / "binding.json")) != binding:
                raise ValueError("Migration journal belongs to another request")
            key = X25519PrivateKey.from_private_bytes(
                decoded(json.loads(private_file(existing_key))["private"])
            )
            return {
                "migrationId": binding["migrationId"],
                "publicKey": encoded(
                    key.public_key().public_bytes(
                        serialization.Encoding.Raw, serialization.PublicFormat.Raw
                    )
                ),
                "feature": FEATURE,
            }
        with self.journal(binding) as directory:
            path = directory / "target-key.json"
            if not path.exists():
                key = X25519PrivateKey.generate()
                self.write(
                    path,
                    {
                        "private": encoded(
                            key.private_bytes(
                                serialization.Encoding.Raw,
                                serialization.PrivateFormat.Raw,
                                serialization.NoEncryption(),
                            )
                        )
                    },
                )
            key = X25519PrivateKey.from_private_bytes(
                decoded(json.loads(private_file(path))["private"])
            )
            return {
                "migrationId": binding["migrationId"],
                "publicKey": encoded(
                    key.public_key().public_bytes(
                        serialization.Encoding.Raw, serialization.PublicFormat.Raw
                    )
                ),
                "feature": FEATURE,
            }

    def source_export(self, binding, target_key):
        self.checked(binding, target=False)
        with self.journal(binding) as directory:
            saved = directory / "export.json"
            if saved.exists():
                result = json.loads(private_file(saved, 100 * 1024**2))
                if result["targetPublicKey"] != target_key:
                    raise ValueError("Target key changed after capture")
                return {"envelope": result["envelope"]}
            root = self.runtime.root / "instances" / binding["runtimeId"]
            with self.runtime.instance(
                binding["runtimeId"], int((root / "fence").read_text()), observe=True
            ):
                proof = installation(self.runtime, binding["runtimeId"])
                if proof["proofHash"] != binding["proofHash"] or proof["blockers"]:
                    raise ValueError(
                        "Control installation changed or requires another migration layout"
                    )
                compose = json.loads(private_file(root / "compose.json"))
                rows = containers(self.runtime, binding["runtimeId"])
                if not all(row["State"]["Running"] for row in rows.values()):
                    raise ValueError("All source control components must be running")
                require_runtime_configuration(self.runtime, compose, rows)
                state_paths = {
                    part.split(":")[0]
                    for spec in compose["services"].values()
                    for part in spec.get("volumes", [])
                    if part.split(":")[1] == "/state"
                }
                state_dir = Path(next(iter(state_paths)))
                base = state_dir.parent
                if not INSTALL_ROOT.fullmatch(str(base)) or state_dir != base / "state":
                    raise ValueError("Unsupported canonical installation root")
                files = {"config.env": encoded(private_file(base / "config.env"))}
                for name, raw in tree_files(state_dir).items():
                    files["state/" + name] = encoded(raw)
                registry = any(
                    "/registry-client:ro" in mount
                    for spec in compose["services"].values()
                    for mount in spec.get("volumes", [])
                )
                if registry:
                    for name, raw in tree_files(base / "registry-client").items():
                        files["registry-client/" + name] = encoded(raw)
                images = sorted({row["Image"] for row in rows.values()})
                for role, row in rows.items():
                    # The target uses precisely the running immutable images.
                    compose["services"][role]["image"] = row["Image"]
                image_rows = json.loads(
                    self.runtime.run(["docker", "image", "inspect", *images])
                )
                image_size = sum(row["Size"] for row in image_rows)
                if (
                    image_size <= 0
                    or image_size > MAX_IMAGE_BYTES
                    or shutil.disk_usage(directory).free < image_size * 3 + 2 * 1024**3
                ):
                    raise ValueError(
                        "Source lacks reserved image export and recovery space"
                    )
                image_file = directory / "images.tar"
                if image_file.exists():
                    raise ValueError("Interrupted image export requires reconciliation")
                self.runtime.run(
                    ["docker", "image", "save", "--output", str(image_file), *images],
                    timeout=1800,
                )
                image_file.chmod(0o600)
                size = image_file.stat().st_size
                if not 0 < size <= MAX_IMAGE_BYTES:
                    raise ValueError("Image archive exceeds migration reservation")
                with image_file.open("rb") as stream:
                    image_hash = hashlib.file_digest(stream, "sha256").hexdigest()
                signing_key = Ed25519PrivateKey.generate()
                self.write(
                    directory / "renewal-key.json",
                    {
                        "private": encoded(
                            signing_key.private_bytes(
                                serialization.Encoding.Raw,
                                serialization.PrivateFormat.Raw,
                                serialization.NoEncryption(),
                            )
                        )
                    },
                )
                renewal_public_key = encoded(
                    signing_key.public_key().public_bytes(
                        serialization.Encoding.Raw, serialization.PublicFormat.Raw
                    )
                )
                token = secrets.token_urlsafe(48)
                capture = {
                    "binding": binding,
                    "root": str(base),
                    "compose": compose,
                    "files": files,
                    "images": images,
                    "imageSize": size,
                    "imageHash": image_hash,
                    "grant": token,
                    "expiresAt": time.time() + 7200,
                    "sourceComponents": proof["components"],
                    "sourceFence": proof["fence"],
                    "capacity": proof["capacity"],
                    "renewalPublicKey": renewal_public_key,
                }
                self.write(directory / "source.json", capture)
                ephemeral = X25519PrivateKey.generate()
                public = encoded(
                    ephemeral.public_key().public_bytes(
                        serialization.Encoding.Raw, serialization.PublicFormat.Raw
                    )
                )
                nonce = os.urandom(12)
                ciphertext = AESGCM(
                    key_material(ephemeral, target_key, binding)
                ).encrypt(
                    nonce,
                    json.dumps(capture, sort_keys=True).encode(),
                    json.dumps(binding, sort_keys=True).encode(),
                )
                envelope = json.dumps(
                    {
                        "publicKey": public,
                        "nonce": encoded(nonce),
                        "ciphertext": encoded(ciphertext),
                    }
                )
                self.write(saved, {"targetPublicKey": target_key, "envelope": envelope})
                return {"envelope": envelope}

    @staticmethod
    def capsule_hash(capture):
        immutable = {
            key: value
            for key, value in capture.items()
            if key not in ("grant", "expiresAt")
        }
        return hashlib.sha256(
            json.dumps(immutable, sort_keys=True).encode()
        ).hexdigest()

    def grant(self, capture, *, source=False):
        directory = self.directory(capture["binding"])
        path = directory / ("source-grant.json" if source else "target-grant.json")
        return (
            json.loads(private_file(path))
            if path.exists()
            else {"grant": capture["grant"], "expiresAt": capture["expiresAt"]}
        )

    def renew_source(self, binding, target_key):
        self.checked(binding, target=False)
        with self.journal(binding) as directory:
            saved = json.loads(private_file(directory / "export.json", 100 * 1024**2))
            capture = json.loads(private_file(directory / "source.json", 100 * 1024**2))
            if saved["targetPublicKey"] != target_key or capture["binding"] != binding:
                raise ValueError("Renewal target or immutable source binding changed")
            root = self.runtime.root / "instances" / binding["runtimeId"]
            marker_path = root / "platform-handover.json"
            if marker_path.exists():
                marker = json.loads(private_file(marker_path))
                rows = containers(self.runtime, binding["runtimeId"])
                if (
                    marker.get("migrationId") != binding["migrationId"]
                    or marker.get("state") not in ("fencing", "fenced", "retired")
                    or {row["Id"] for row in rows.values()}
                    != {row["containerId"] for row in capture["sourceComponents"]}
                ):
                    raise ValueError("Renewal cannot prove retained source ownership")
                if marker["state"] == "fencing":
                    self.verify_partial_fence(capture, rows)
                elif any(
                    row["State"].get("Running")
                    or row["State"].get("Restarting")
                    or row.get("HostConfig", {}).get("RestartPolicy", {}).get("Name")
                    != "no"
                    for row in rows.values()
                ):
                    raise ValueError("Renewal cannot prove retained source ownership")
            elif (
                installation(self.runtime, binding["runtimeId"])["proofHash"]
                != binding["proofHash"]
            ):
                raise ValueError("Unfenced source changed before renewal")
            grant = self.grant(capture, source=True)
            if grant["expiresAt"] < time.time() + 300:
                grant = {
                    "grant": secrets.token_urlsafe(48),
                    "expiresAt": time.time() + 7200,
                }
                self.write(directory / "source-grant.json", grant)
            payload = {
                "binding": binding,
                "capsuleHash": self.capsule_hash(capture),
                **grant,
            }
            signing_key = Ed25519PrivateKey.from_private_bytes(
                decoded(
                    json.loads(private_file(directory / "renewal-key.json"))["private"]
                )
            )
            payload["signature"] = encoded(
                signing_key.sign(json.dumps(payload, sort_keys=True).encode())
            )
            key = X25519PrivateKey.generate()
            nonce = os.urandom(12)
            cipher = AESGCM(key_material(key, target_key, binding)).encrypt(
                nonce,
                json.dumps(payload, sort_keys=True).encode(),
                json.dumps(binding, sort_keys=True).encode(),
            )
            return {
                "envelope": json.dumps(
                    {
                        "publicKey": encoded(
                            key.public_key().public_bytes(
                                serialization.Encoding.Raw,
                                serialization.PublicFormat.Raw,
                            )
                        ),
                        "nonce": encoded(nonce),
                        "ciphertext": encoded(cipher),
                    }
                )
            }

    def verify_partial_fence(self, capture, rows):
        """Renew only the captured runtime, allowing its own partial stop policy."""
        approved = {item["role"]: item for item in capture["sourceComponents"]}
        if set(rows) != set(approved):
            raise ValueError("Partial source fence component set changed")
        for role, row in rows.items():
            expected = approved[role]
            if (
                row["Id"] != expected["containerId"]
                or row["Image"] != expected["imageId"]
            ):
                raise ValueError("Partial source fence identity changed")
            raw = {
                key: deepcopy(row.get(key))
                for key in ("Config", "HostConfig", "Mounts")
            }

            def runtime_hash(value):
                return hashlib.sha256(
                    json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()

            if runtime_hash(raw) == expected["runtimeHash"]:
                continue
            # docker update --restart=no changes only this policy. Reconstruct
            # the original policy and compare the entire approved runtime hash.
            policy = raw["HostConfig"].get("RestartPolicy", {})
            if policy.get("Name") != "no" or policy.get("MaximumRetryCount", 0) != 0:
                raise ValueError("Partial source restart policy changed")
            original = capture["compose"]["services"][role].get("restart", "no")
            raw["HostConfig"]["RestartPolicy"] = {
                "Name": original,
                "MaximumRetryCount": 0,
            }
            if runtime_hash(raw) != expected["runtimeHash"]:
                raise ValueError("Partial source runtime changed")
        current = installation(self.runtime, capture["binding"]["runtimeId"])
        current.pop("proofHash", None)
        current.pop("handover", None)
        current["components"] = capture["sourceComponents"]
        if (
            hashlib.sha256(
                json.dumps(current, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            != capture["binding"]["proofHash"]
        ):
            raise ValueError("Partial source configuration or private state changed")

    def accept_grant(self, binding, envelope):
        self.checked(binding, target=True)
        directory = self.directory(binding)
        # Separate lock: a running native guardian can retain its execution lock
        # while an authorized parent refreshes only the expiring peer grant.
        with (directory / "grant.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if json.loads(private_file(directory / "binding.json")) != binding:
                raise ValueError("Renewal binding changed")
            capture = json.loads(private_file(directory / "target.json", 100 * 1024**2))
            key = X25519PrivateKey.from_private_bytes(
                decoded(
                    json.loads(private_file(directory / "target-key.json"))["private"]
                )
            )
            outer = json.loads(envelope)
            raw = AESGCM(key_material(key, outer["publicKey"], binding)).decrypt(
                decoded(outer["nonce"]),
                decoded(outer["ciphertext"]),
                json.dumps(binding, sort_keys=True).encode(),
            )
            payload = json.loads(raw)
            signature = decoded(payload.pop("signature"))
            Ed25519PublicKey.from_public_bytes(
                decoded(capture["renewalPublicKey"])
            ).verify(signature, json.dumps(payload, sort_keys=True).encode())
            if payload["binding"] != binding or payload[
                "capsuleHash"
            ] != self.capsule_hash(capture):
                raise ValueError("Renewal does not belong to immutable private capsule")
            previous = self.grant(capture)
            if (
                payload["expiresAt"] <= time.time()
                or payload["expiresAt"] < previous["expiresAt"]
            ):
                raise ValueError("Expired or replayed older peer grant")
            self.write(
                directory / "target-grant.json",
                {"grant": payload["grant"], "expiresAt": payload["expiresAt"]},
            )
            return {
                "migrationId": binding["migrationId"],
                "grantExpiresAt": payload["expiresAt"],
            }

    def peer(self, identity, authorization):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,90}", identity):
            raise ValueError("Invalid handover identity")
        directory = self.root / identity
        capture = json.loads(private_file(directory / "source.json", 100 * 1024**2))
        grant = self.grant(capture, source=True)
        if (
            not authorization
            or not hmac.compare_digest(authorization, "Bearer " + grant["grant"])
            or time.time() > grant["expiresAt"]
        ):
            raise HTTPException(401, "Handover grant is absent or expired")
        return directory, capture

    def fence_source(self, identity, authorization):
        directory, capture = self.peer(identity, authorization)
        binding = capture["binding"]
        root = self.runtime.root / "instances" / binding["runtimeId"]
        with self.journal(binding):
            marker = root / "platform-handover.json"
            if marker.exists():
                previous = json.loads(private_file(marker))
                if previous.get("migrationId") != identity:
                    raise ValueError("Source is owned by another handover")
            with self.runtime.instance(
                binding["runtimeId"], capture["sourceFence"], observe=True
            ):
                current = installation(self.runtime, binding["runtimeId"])
                if not marker.exists() and current["proofHash"] != binding["proofHash"]:
                    raise ValueError("Source changed after approval")
                self.write(marker, {"migrationId": identity, "state": "fencing"})
                # Update persistent restart policy BEFORE stopping; daemon reboot
                # must not silently resurrect the source controllers.
                rows = containers(self.runtime, binding["runtimeId"])
                if {row["Id"] for row in rows.values()} != {
                    row["containerId"] for row in capture["sourceComponents"]
                }:
                    raise ValueError("Source controllers changed during handover")
                self.runtime.run(
                    [
                        "docker",
                        "update",
                        "--restart=no",
                        *[row["Id"] for row in rows.values()],
                    ]
                )
                self.runtime.compose(root, "stop", "--timeout", "30")
                stopped = containers(self.runtime, binding["runtimeId"])
                if any(
                    row["State"].get("Running") or row["State"].get("Restarting")
                    for row in stopped.values()
                ):
                    raise ValueError("Source controllers did not stop")
                # Private state is a fixed captured capsule, never a live rsync.
                state = Path(capture["root"]) / "state"
                now = {
                    "state/" + name: encoded(raw)
                    for name, raw in tree_files(state).items()
                }
                if now != {
                    name: raw
                    for name, raw in capture["files"].items()
                    if name.startswith("state/")
                }:
                    raise ValueError(
                        "Source private state changed while draining; retain source and reconcile"
                    )
                self.write(marker, {"migrationId": identity, "state": "fenced"})
                return {
                    "migrationId": identity,
                    "state": "fenced",
                    "proofHash": binding["proofHash"],
                    "components": sorted(row["Id"] for row in stopped.values()),
                }

    def retire_source(self, identity, authorization):
        directory, capture = self.peer(identity, authorization)
        binding = capture["binding"]
        root = self.runtime.root / "instances" / binding["runtimeId"]
        with (
            self.journal(binding),
            self.runtime.instance(
                binding["runtimeId"], capture["sourceFence"], observe=True
            ),
        ):
            marker = json.loads(private_file(root / "platform-handover.json"))
            if marker.get("migrationId") != identity or marker.get("state") not in (
                "fenced",
                "retired",
            ):
                raise ValueError("Source handover fence is missing")
            rows = containers(self.runtime, binding["runtimeId"])
            if {row["Id"] for row in rows.values()} != {
                row["containerId"] for row in capture["sourceComponents"]
            }:
                raise ValueError("Source runtime identity changed")
            if any(
                row["State"].get("Running")
                or row["State"].get("Restarting")
                or row["HostConfig"].get("RestartPolicy", {}).get("Name") != "no"
                for row in rows.values()
            ):
                raise ValueError("Source controllers are not persistently fenced")
            proof = {
                "migrationId": identity,
                "state": "retired",
                "targetVpsId": binding["targetVpsId"],
                "targetAgentId": binding["targetAgentId"],
                "proofHash": binding["proofHash"],
            }
            self.write(root / "platform-handover.json", proof)
            return proof

    def release_target(self, binding):
        root = self.runtime.root / "instances" / binding["runtimeId"]
        marker = root / "platform-handover.json"
        if marker.exists():
            value = json.loads(private_file(marker))
            if value != {"migrationId": binding["migrationId"], "state": "target"}:
                raise ValueError("Destination ownership marker changed")
            marker.unlink()
            descriptor = os.open(root, os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    def confirm(self, identity):
        directory = self.root / identity
        binding = json.loads(private_file(directory / "binding.json"))
        with self.journal(binding):
            state = json.loads(private_file(directory / "state.json"))
            if state["state"] == "committed":
                self.release_target(binding)
                return self.status(identity)
            if state["state"] != "private-ready":
                raise ValueError("Target is not ready for public cutover confirmation")
            capture = json.loads(private_file(directory / "target.json", 100 * 1024**2))
            rows = containers(self.runtime, binding["runtimeId"])
            require_runtime_configuration(
                self.runtime, rebase(capture["compose"], binding), rows
            )
            expected = set(capture["compose"]["services"])
            if (
                set(rows) != expected
                or not all(row["State"].get("Running") for row in rows.values())
                or not private_ready(self.runtime, rows, binding)
            ):
                raise ValueError("Target lost private readiness")
            proof = self.peer_request(capture, "retire")
            if (
                proof.get("state") != "retired"
                or proof.get("proofHash") != binding["proofHash"]
            ):
                raise ValueError("Source retirement was not acknowledged")
            self.write(directory / "source-retired.json", proof)
            state.update(
                state="committed", publicCutoverVerified=True, sourceRetired=True
            )
            self.write(directory / "state.json", state)
            self.release_target(binding)
            return self.status(identity)

    def submit(self, binding, envelope):
        self.checked(binding, target=True)
        with self.journal(binding) as directory:
            key = X25519PrivateKey.from_private_bytes(
                decoded(
                    json.loads(private_file(directory / "target-key.json"))["private"]
                )
            )
            outer = json.loads(envelope)
            raw = AESGCM(key_material(key, outer["publicKey"], binding)).decrypt(
                decoded(outer["nonce"]),
                decoded(outer["ciphertext"]),
                json.dumps(binding, sort_keys=True).encode(),
            )
            capture = json.loads(raw)
            if capture["binding"] != binding:
                raise ValueError("Sealed source binding differs")
            path = directory / "target.json"
            if path.exists() and private_file(path, 100 * 1024**2) != raw:
                raise ValueError("Source capsule changed after target preparation")
            if not path.exists():
                self.runtime.write(path, raw.decode())
                self.write(directory / "state.json", {"state": "prepared"})
        self.schedule(binding)
        return self.status(binding["migrationId"])

    def schedule(self, binding):
        identity = binding["migrationId"]
        with self.lock:
            if identity not in self.threads or not self.threads[identity].is_alive():
                thread = threading.Thread(target=self.run, args=(binding,), daemon=True)
                self.threads[identity] = thread
                thread.start()

    def status(self, identity):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,90}", identity):
            raise ValueError("Invalid handover identity")
        directory = self.root / identity
        state = json.loads(private_file(directory / "state.json"))
        capture_path = directory / "target.json"
        if capture_path.exists():
            capture = json.loads(private_file(capture_path, 100 * 1024**2))
            state["grantExpiresAt"] = (
                self.grant(capture)["expiresAt"]
                if "grant" in capture and "binding" in capture
                else 0
            )
        binding = json.loads(private_file(directory / "binding.json"))
        return {
            "migrationId": identity,
            "runtimeId": binding["runtimeId"],
            "sourceVpsId": binding["sourceVpsId"],
            "targetVpsId": binding["targetVpsId"],
            "proofHash": binding["proofHash"],
            **state,
        }

    def peer_request(self, capture, action, *, destination=None):
        binding = capture["binding"]
        url = "http://" + binding["sourceMesh"] + ":" + str(self.runtime.settings.port)
        url += "/v1/platform/handover-peer/" + binding["migrationId"] + "/" + action
        request = urllib.request.Request(
            url,
            method="GET" if destination else "POST",
            headers={"Authorization": "Bearer " + self.grant(capture)["grant"]},
        )
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        with opener.open(request, timeout=60) as response:
            if destination:
                total, checksum = 0, hashlib.sha256()
                deadline = time.monotonic() + min(
                    7200, max(0, self.grant(capture)["expiresAt"] - time.time())
                )
                with destination.open("xb") as output:
                    os.chmod(destination, 0o600)
                    while block := response.read(1024 * 1024):
                        if time.monotonic() >= deadline:
                            raise ValueError(
                                "Peer artifact transfer exceeded its grant lifetime"
                            )
                        total += len(block)
                        if total > capture["imageSize"]:
                            raise ValueError("Peer image archive exceeds approved size")
                        checksum.update(block)
                        output.write(block)
                    output.flush()
                    os.fsync(output.fileno())
                if (
                    total != capture["imageSize"]
                    or checksum.hexdigest() != capture["imageHash"]
                ):
                    raise ValueError("Peer image archive differs")
                return None
            raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError("Oversized peer receipt")
            return json.loads(raw)

    def readmit(self, capture, binding):
        """Credit only approved, actually running components, never files.

        Bounded running components consume their reserved limits. Unbounded
        components receive no partial credit; their remaining demand is unknown.
        Full disk staging headroom stays required because replay loads images.
        """
        compose = rebase(capture["compose"], binding)
        rows = containers(self.runtime, binding["runtimeId"])
        if not set(rows).issubset(compose["services"]):
            raise ValueError("Foreign target components cannot receive capacity credit")
        if rows:
            require_runtime_configuration(
                self.runtime,
                {"services": {role: compose["services"][role] for role in rows}},
                rows,
            )
        running = {
            role: row
            for role, row in rows.items()
            if row.get("State", {}).get("Running") is True
            and row.get("State", {}).get("Restarting") is not True
            and row.get("Image") == compose["services"][role]["image"]
        }
        capacity = capture["capacity"]
        all_running = set(running) == set(compose["services"])
        memory_credit = sum(
            max(0, row.get("HostConfig", {}).get("Memory", 0))
            for row in running.values()
        )
        cpu_credit = sum(
            max(0, row.get("HostConfig", {}).get("NanoCpus", 0)) / 1000000000
            for row in running.values()
        )
        memory = 0 if all_running else max(0, capacity["memory"] - memory_credit)
        cpu = 0 if all_running else max(0, capacity["cpu"] - cpu_credit)
        if psutil.virtual_memory().available < memory or (os.cpu_count() or 1) < cpu:
            raise ValueError("Target lacks current remaining CPU and memory capacity")
        if shutil.disk_usage(self.runtime.root).free < capacity["disk"]:
            raise ValueError("Target lacks current replay staging and recovery space")
        return {"cpu": cpu, "memory": memory, "disk": capacity["disk"]}

    def run(self, binding):
        try:
            with self.journal(binding) as directory:
                state = json.loads(private_file(directory / "state.json"))
                if state["state"] in ("private-ready", "committed"):
                    return
                capture = json.loads(
                    private_file(directory / "target.json", 100 * 1024**2)
                )
                if self.grant(capture)["expiresAt"] < time.time():
                    raise ValueError("Source grant expired")
                base = Path(capture["root"])
                if not INSTALL_ROOT.fullmatch(str(base)) or base.resolve() != base:
                    raise ValueError("Unsupported target installation root")
                root = self.runtime.root / "instances" / binding["runtimeId"]
                intent_path = directory / "publication-intent.json"
                intent = {
                    "bindingHash": hashlib.sha256(
                        json.dumps(binding, sort_keys=True).encode()
                    ).hexdigest(),
                    "captureHash": self.capsule_hash(capture),
                }
                if intent_path.exists():
                    if json.loads(private_file(intent_path)) != intent:
                        raise ValueError("Target publication intent changed")
                    for file in base.rglob("*") if base.exists() else ():
                        if file.is_symlink() or not (file.is_file() or file.is_dir()):
                            raise ValueError("Unowned target publication entry")
                        if file.is_file():
                            name = str(file.relative_to(base))
                            if name not in capture[
                                "files"
                            ] or file.read_bytes() != decoded(capture["files"][name]):
                                raise ValueError("Target private publication changed")
                    if (root / "compose.json").exists() and json.loads(
                        private_file(root / "compose.json")
                    ) != rebase(capture["compose"], binding):
                        raise ValueError("Target runtime publication changed")
                else:
                    if (root / "compose.json").exists() or (
                        base.exists() and any(base.iterdir())
                    ):
                        raise ValueError(
                            "Target installation already exists without ownership intent"
                        )
                    self.write(intent_path, intent)
                self.readmit(capture, binding)
                archive = directory / "images.tar"
                self.write(directory / "state.json", {"state": "preparing-images"})
                if not archive.exists():
                    self.peer_request(capture, "images", destination=archive)
                with archive.open("rb") as stream:
                    if (
                        hashlib.file_digest(stream, "sha256").hexdigest()
                        != capture["imageHash"]
                    ):
                        raise ValueError("Saved image archive differs")
                self.runtime.run(
                    ["docker", "image", "load", "--input", str(archive)], timeout=1800
                )
                for image in capture["images"]:
                    (row,) = json.loads(
                        self.runtime.run(["docker", "image", "inspect", image])
                    )
                    if row["Id"] != image:
                        raise ValueError("Target image identity differs")
                self.write(directory / "state.json", {"state": "fencing-source"})
                # Admission is rechecked at the irreversible boundary after
                # image staging; preparation cannot consume stale free memory.
                self.readmit(capture, binding)
                proof = (
                    json.loads(private_file(directory / "source-proof.json"))
                    if (directory / "source-proof.json").exists()
                    else self.peer_request(capture, "fence")
                )
                if (
                    proof.get("state") != "fenced"
                    or proof.get("proofHash") != binding["proofHash"]
                ):
                    raise ValueError("Source fence was not durably proved")
                self.write(directory / "source-proof.json", proof)
                self.write(directory / "state.json", {"state": "starting-target"})
                base.mkdir(mode=0o700, parents=True, exist_ok=True)
                for name, raw in capture["files"].items():
                    relative = PurePosixPath(name)
                    if (
                        relative.is_absolute()
                        or ".." in relative.parts
                        or relative.parts[0]
                        not in ("state", "registry-client", "config.env")
                    ):
                        raise ValueError("Unsafe private capsule path")
                    file = base / relative
                    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    if not file.exists():
                        write_binary(self.runtime, file, decoded(raw))
                compose = rebase(capture["compose"], binding)
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not (root / "compose.json").exists():
                    self.write(root / "compose.json", compose)
                self.runtime.write(root / "fence", str(capture["sourceFence"] + 1))
                self.write(
                    root / "platform-handover.json",
                    {"migrationId": binding["migrationId"], "state": "target"},
                )
                self.runtime.compose(root, "config", "--quiet")
                existing = containers(self.runtime, binding["runtimeId"])
                if existing:
                    if not set(existing).issubset(compose["services"]):
                        raise ValueError("Foreign target control components appeared")
                    require_runtime_configuration(
                        self.runtime,
                        {
                            "services": {
                                role: compose["services"][role] for role in existing
                            }
                        },
                        existing,
                    )
                self.readmit(capture, binding)
                self.runtime.compose(
                    root, "up", "--detach", "--no-build", "--pull", "never"
                )
                deadline = time.monotonic() + 120
                stable_since = None
                while time.monotonic() < deadline:
                    rows = containers(self.runtime, binding["runtimeId"])
                    if set(rows) == set(compose["services"]) and all(
                        row["State"].get("Running")
                        and row["Image"] == compose["services"][role]["image"]
                        for role, row in rows.items()
                    ):
                        if private_ready(self.runtime, rows, binding):
                            stable_since = stable_since or time.monotonic()
                            if time.monotonic() - stable_since < 15:
                                time.sleep(2)
                                continue
                            self.write(
                                directory / "state.json",
                                {
                                    "state": "private-ready",
                                    "sourceRetained": True,
                                    "sourceFenced": True,
                                    "publicCutoverVerified": False,
                                    "roles": sorted(rows),
                                    "images": capture["images"],
                                },
                            )
                            return
                    stable_since = None
                    time.sleep(2)
                raise ValueError("Target private readiness did not converge")
        except Exception:
            # Never include subprocess, SQL, capsule or peer response bodies.
            self.write(
                self.directory(binding) / "state.json",
                {
                    "state": "needs_attention",
                    "errorCode": "PLATFORM_HANDOVER_REQUIRES_RECOVERY",
                    "sourceRetained": True,
                },
            )

    def recover(self):
        for path in self.root.glob("*/target.json"):
            try:
                binding = json.loads(private_file(path.parent / "binding.json"))
                self.schedule(binding)
            except (OSError, ValueError):
                continue


def rebase(compose, binding):
    result = deepcopy(compose)
    if set(result) != {"services"} or not set(result["services"]).issubset(ROLES):
        raise ValueError("Unsupported control capsule")
    for spec in result["services"].values():
        env = spec.get("environment", {})
        for key in (
            "PLATFORM_VPS_ID",
            "PLATFORM_HOST_ID",
            "PLATFORM_NODE_ID",
            "PLATFORM_REPLICA_ID",
        ):
            if key in env:
                if env[key] != binding["sourceVpsId"]:
                    raise ValueError("Unexpected source control identity")
                env[key] = binding["targetVpsId"]
        if "OTEL_RESOURCE_ATTRIBUTES" in env:
            changed = []
            for attribute in env["OTEL_RESOURCE_ATTRIBUTES"].split(","):
                key, separator, value = attribute.partition("=")
                if not separator:
                    raise ValueError("Ambiguous control telemetry identity")
                if key in ("platform.vps.id", "host.id", "service.instance.id"):
                    if value not in (binding["sourceVpsId"], binding["sourceMesh"]):
                        raise ValueError("Unexpected source telemetry identity")
                    value = (
                        binding["targetVpsId"]
                        if value == binding["sourceVpsId"]
                        else binding["targetMesh"]
                    )
                changed.append(key + "=" + value)
            env["OTEL_RESOURCE_ATTRIBUTES"] = ",".join(changed)
        if "PLATFORM_API_UPSTREAM" in env:
            if env["PLATFORM_API_UPSTREAM"] != binding["sourceMesh"] + ":8000":
                raise ValueError("Unexpected API upstream")
            env["PLATFORM_API_UPSTREAM"] = binding["targetMesh"] + ":8000"
        if "ports" in spec:
            changed = []
            for value in spec["ports"]:
                if not isinstance(value, str) or not value.startswith(
                    binding["sourceMesh"] + ":"
                ):
                    raise ValueError("Unsupported target control port")
                changed.append(
                    binding["targetMesh"] + value[len(binding["sourceMesh"]) :]
                )
            spec["ports"] = changed
    return result


def private_ready(runtime, rows, binding):
    # Worker-only layouts need durable running-process evidence. API/UI layouts
    # additionally prove private health before parent ingress/DNS publication.
    ui_port = None
    if "ui" in rows:
        mappings = (
            rows["ui"].get("HostConfig", {}).get("PortBindings", {}).get("80/tcp", [])
        )
        if len(mappings) != 1 or mappings[0]["HostIp"] != binding["targetMesh"]:
            return False
        ui_port = mappings[0]["HostPort"]
    for role, url in (
        ("api", "http://" + binding["targetMesh"] + ":8000/readyz"),
        ("ui", "http://" + binding["targetMesh"] + ":" + str(ui_port) + "/"),
    ):
        if role not in rows:
            continue
        try:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), NoRedirect()
            )
            with opener.open(url, timeout=3) as response:
                if response.status != 200:
                    return False
        except (OSError, ValueError):
            return False
    return True


def install_routes(app, auth, runtime, identity):
    guardian = Guardian(runtime, identity)
    app.state.platform_guardian = guardian

    def guarded(call):
        try:
            return call()
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(
                409, "Platform handover requires inspection; private details withheld"
            ) from None

    @app.post("/v1/platform/handovers/key", dependencies=[Depends(auth)])
    def key(body: Binding):
        return guarded(lambda: guardian.key(body.model_dump()))

    @app.post("/v1/platform/handovers/export", dependencies=[Depends(auth)])
    def export(body: Export):
        return guarded(
            lambda: guardian.source_export(
                body.model_dump(exclude={"targetPublicKey"}), body.targetPublicKey
            )
        )

    @app.post("/v1/platform/handovers/renew", dependencies=[Depends(auth)])
    def renew(body: Export):
        return guarded(
            lambda: guardian.renew_source(
                body.model_dump(exclude={"targetPublicKey"}), body.targetPublicKey
            )
        )

    @app.post("/v1/platform/handovers/{identity}/grant", dependencies=[Depends(auth)])
    def grant(identity: str, body: Start):
        if identity != body.migrationId:
            raise HTTPException(409, "Renewal migration identity differs")
        return guarded(
            lambda: guardian.accept_grant(
                body.model_dump(exclude={"envelope"}), body.envelope.get_secret_value()
            )
        )

    @app.post("/v1/platform/handovers", dependencies=[Depends(auth)], status_code=202)
    def start(body: Start):
        return guarded(
            lambda: guardian.submit(
                body.model_dump(exclude={"envelope"}), body.envelope.get_secret_value()
            )
        )

    @app.post(
        "/v1/platform/handovers/{identity}/recover",
        dependencies=[Depends(auth)],
        status_code=202,
    )
    def recover(identity: str):
        def resume():
            status = guardian.status(identity)
            binding = json.loads(
                private_file(guardian.root / identity / "binding.json")
            )
            guardian.schedule(binding)
            return status

        return guarded(resume)

    @app.get("/v1/platform/handovers/{identity}", dependencies=[Depends(auth)])
    def status(identity: str):
        return guarded(lambda: guardian.status(identity))

    @app.post("/v1/platform/handovers/{identity}/confirm", dependencies=[Depends(auth)])
    def confirm(identity: str):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,90}", identity):
            raise HTTPException(422, "Invalid handover identity")
        return guarded(lambda: guardian.confirm(identity))

    @app.post("/v1/platform/handover-peer/{identity}/retire")
    def retire(identity: str, authorization: str | None = Header(default=None)):
        return guarded(lambda: guardian.retire_source(identity, authorization))

    @app.get("/v1/platform/handover-peer/{identity}/images")
    def images(identity: str, authorization: str | None = Header(default=None)):
        directory, _ = guarded(lambda: guardian.peer(identity, authorization))
        return FileResponse(
            directory / "images.tar", media_type="application/octet-stream"
        )

    @app.post("/v1/platform/handover-peer/{identity}/fence")
    def fence(identity: str, authorization: str | None = Header(default=None)):
        return guarded(lambda: guardian.fence_source(identity, authorization))
