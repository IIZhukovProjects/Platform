"""Per-app ephemeral dataset and request-driven synthetic operation progression."""

import base64
from copy import deepcopy
from datetime import datetime, timezone
from dataclasses import replace
import hashlib
import json
import math
from pathlib import Path
import secrets
import tempfile
import threading
import time
from uuid import uuid4
from cryptography.fernet import Fernet
import paramiko
from sqlalchemy import insert
from platform_backend.modules.observability.dns import RECORDS_KEY, site_dns_name
from platform_backend.modules.observability.repository import BUNDLE_VERSION
from platform_backend.settings import Settings
from platform_backend.modules.vps import repository, service
from platform_backend.modules.vps.repository import Store, hosts
from platform_backend.modules.identity.repository import IdentityRepository
from platform_backend.modules.identity.passwords import password_hash
from platform_backend.modules.identity.service import IdentityService, Principal
from .agent import SimulatedAgent

PASSWORD = "PlatformDemo2026!"


class Mailbox:
    def __init__(self):
        self.messages = []

    def send(self, email, url):
        self.messages.append({"email": email, "url": url})


class Runtime:
    def __init__(self, delay=0.35):
        self.directory = tempfile.TemporaryDirectory(prefix="platform-mock-")
        self.settings = replace(
            Settings.load({}),
            state_dir=Path(self.directory.name),
            secure_cookies=False,
            vpn_endpoint="vpn.example.test:51821",
            smtp_host="mock.invalid",
            smtp_sender="platform@example.test",
            origins=frozenset(
                f"http://{host}:{port}"
                for host in ("localhost", "127.0.0.1", "testserver")
                for port in (5173, 8000, 8080)
            ),
        )
        self.store = Store(
            "sqlite:///" + self.directory.name + "/mock.db",
            Fernet.generate_key(),
            self.directory.name,
            config=self.settings,
        )
        self.mailbox = Mailbox()
        self.delay = delay
        self.lock = threading.RLock()
        self.started = {}
        self.receipts = {}
        self.receipt_hosts = {}
        self.outputs = {}
        self.projects = {}
        self.routes = {}
        self.boots = {}
        key = paramiko.RSAKey.generate(2048)
        self.host_key = {
            "type": key.get_name(),
            "data": key.get_base64(),
            "fingerprint": "SHA256:"
            + base64.b64encode(hashlib.sha256(key.asbytes()).digest())
            .decode()
            .rstrip("="),
        }
        self.handlers = {
            "observability.deploy": self.deploy_observability,
            "observability.collector": lambda job: {
                "enabled": json.loads(job["input"])["enabled"], "synthetic": True,
            },
            "vps.onboard": self.onboard,
            "vps.configure": self.configure,
            "vps.observe": self.observe,
            "vps.connection-check": self.connection_check,
            "vps.detach": self.detach,
            "network.dns": self.publish_dns,
            "vps.command": self.command,
            "vps.service-action": self.command,
            "vps.project-down": self.command,
            **{
                "agent." + a: self.agent_action
                for a in (
                    "check",
                    "restart",
                    "upgrade",
                    "re-enroll",
                    "rotate-credential",
                    "revoke",
                )
            },
        }
        self.seed()

    def close(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def connection(self, url, token):
        return SimulatedAgent(self, url, token)

    def inspect_host_key(self, host, port):
        return deepcopy(self.host_key)

    def identity(self, host_id):
        row = service.ensure_agent(self.store, host_id)
        return {
            "identity": row["remote_identity"] or "mock_agent_" + host_id,
            "version": service.AGENT_VERSION,
            "bootId": self.boots.setdefault(host_id, uuid4().hex),
            "credentialGeneration": row["credential_generation"],
            "configGeneration": row["applied_generation"],
            "status": "revoked" if row["status"] == "revoked" else "ready",
        }

    def inventory(self, host_id):
        now = time.time()
        phase = sum(map(ord, host_id))
        return {
            "observedAt": now,
            "os": "Ubuntu",
            "osVersion": "24.04",
            "architecture": "x86_64",
            "distribution": {"name": "Ubuntu", "versionId": "24.04"},
            "hostname": self.store.host(host_id)["name"],
            "cpu": {
                "cores": 4,
                "usageRatio": round(0.2 + 0.08 * math.sin(now / 20 + phase), 3),
            },
            "memory": {
                "totalBytes": 8 * 1024**3,
                "usedBytes": 3 * 1024**3,
                "availableBytes": 5 * 1024**3,
            },
            "disk": {
                "totalBytes": 80 * 1024**3,
                "usedBytes": 22 * 1024**3,
                "freeBytes": 58 * 1024**3,
            },
            "runtime": {"dockerVersion": "27.5.1", "composeVersion": "2.32.4"},
            "docker": {
                "runningCount": len(self.projects.get(host_id, [])),
                "containers": [],
            },
            "bootedAt": now - 172800,
            "agent": self.identity(host_id),
        }

    def configuration_status(self, host_id):
        agent = service.ensure_agent(self.store, host_id)
        return {
            "hostId": host_id,
            "phase": "applied",
            "desiredGeneration": agent["desired_generation"],
            "appliedGeneration": agent["applied_generation"],
            "drift": "in_sync",
            "implementationVersion": 3,
            "digest": "mock-configuration-digest",
            "updatedAt": time.time(),
            "requiresRestart": False,
            "reenrolledGeneration": None,
            "packageFlags": {
                "docker": True,
                "compose": True,
                "wireguard": True,
                "dns": True,
                "nginx": True,
            },
            "stages": {
                key: {"status": "succeeded"}
                for key in (
                    "preflight",
                    "packages",
                    "network",
                    "dns",
                    "ingress",
                    "agent",
                )
            },
        }

    def configure_host(self, host_id, payload=None):
        host = self.store.host(host_id)
        old = repository.latest_config(self.store, host_id)
        spec = (
            self.store.decrypt(old["encrypted_spec"])
            if old
            else {
                "schemaVersion": 1,
                "hostId": host_id,
                "generation": 0,
                "profile": "debian-docker",
                "packages": {
                    "docker": True,
                    "compose": True,
                    "wireguard": True,
                    "dns": True,
                    "nginx": True,
                },
                "network": {
                    "address": host["mesh_ip"] + "/24",
                    "privateKey": base64.b64encode(b"m" * 32).decode(),
                    "hub": host_id == "vps_hub",
                    "cidr": "10.77.0.0/24",
                    "peers": [],
                },
                "dns": {
                    "hubIp": "10.77.0.1",
                    "domain": "platform.internal",
                    "records": {},
                    "serve": host_id == "vps_hub",
                    "split": True,
                },
                "agent": {
                    "token": self.store.decrypt(host["credential"])["agent_token"],
                    "bind": host["mesh_ip"],
                    "port": 1111,
                    "terminalEnabled": True,
                    "reenroll": False,
                },
                "ingress": {
                    "enabled": True,
                    "visibility": "private",
                    "listenPorts": [80],
                },
            }
        )
        if payload:
            spec.update(packages=payload["packages"], ingress=payload["ingress"])
            spec["agent"]["terminalEnabled"] = payload["terminalEnabled"]
        spec["generation"] += 1
        applied = service.persist_spec(self.store, host_id, spec)
        service.mark_applied(self.store, host_id, applied["generation"])
        service.observe_agent(self.store, host_id, self.identity(host_id))
        return {
            "phase": "applied",
            "appliedGeneration": applied["generation"],
            "stages": self.configuration_status(host_id)["stages"],
        }

    def seed(self):
        now = time.time()
        identity = IdentityService(
            IdentityRepository(self.store.engine), self.settings, self.mailbox
        )
        encoded = password_hash(PASSWORD)
        with identity.repository.transaction() as records:
            for user_id, login, status, admin in [
                ("user_admin", "admin", "active", True),
                ("user_viewer", "viewer", "active", False),
                ("user_pending", "pending", "invited", False),
                ("user_disabled", "disabled", "disabled", False),
            ]:
                records.add(
                    "users",
                    id=user_id,
                    email=login + "@example.test",
                    login=login if status != "invited" else None,
                    name={
                        "admin": "Администратор",
                        "viewer": "Наблюдатель Lectify",
                        "pending": "Новый пользователь",
                        "disabled": "Отключённый пользователь",
                    }[login],
                    password_hash=encoded if status != "invited" else None,
                    status=status,
                    is_admin=admin,
                    email_verified=True,
                    created_at=now - 86400,
                    last_seen_at=now,
                    revision=1,
                )
        actor = Principal("user_admin", True)
        for permission in ("config.read", "documentation.read", "vps.read", "vps.metrics.read", "project.read", "secret.read", "data.cluster.read", "data.resource.read", "data.content.read", "data.sql.read"):
            identity.accounts.grant(
                actor,
                "user_viewer",
                {
                    "roleId": "role_" + permission.replace(".", "_"),
                    "scope": {"type": "project", "projectId": "lectify"},
                },
            )
        for host_id, name, ip, status in [
            ("vps_hub", "platform-hub", "10.77.0.1", "ready"),
            ("vps_lectify", "lectify-apps", "10.77.0.3", "ready"),
            ("vps_offline", "standby", "10.77.0.4", "failed"),
        ]:
            with self.store.engine.begin() as c:
                c.execute(
                    insert(hosts).values(
                        id=host_id,
                        name=name,
                        mesh_ip=ip,
                        status=status,
                        public=json.dumps(
                            {
                                "sshHost": "192.0.2." + ip.split(".")[-1],
                                "sshPort": 22,
                                "sshUser": "root",
                                "agentUrl": "http://" + ip + ":1111",
                                "labels": {
                                    "environment": "production"
                                    if status == "ready"
                                    else "staging"
                                },
                                "region": {
                                    "code": "ru-msk",
                                    "name": "Москва",
                                    "countryCode": "RU",
                                },
                                "hostKeyFingerprint": self.host_key["fingerprint"],
                                "createdAt": __import__("datetime")
                                .datetime.fromtimestamp(now - 86400, timezone.utc)
                                .isoformat(),
                            }
                        ),
                        credential=self.store.encrypt(
                            {
                                "agent_token": secrets.token_urlsafe(48),
                                "ssh_host": "192.0.2." + ip.split(".")[-1],
                                "ssh_port": 22,
                                "ssh_user": "root",
                                "password": "synthetic-not-an-ssh-credential",
                            }
                        ),
                        observation="{}",
                        updated_at=now,
                    )
                )
            self.configure_host(host_id)
            inventory = self.inventory(host_id)
            if status == "failed":
                inventory["observedAt"] = now - 600
            self.store.save_host(host_id, observation=json.dumps(inventory))
            if status == "failed":
                repository.update_agent(
                    self.store, host_id, last_seen=now - 600, status="ready"
                )
            for n in range(20):
                sample = deepcopy(inventory)
                sample["cpu"]["usageRatio"] = round(0.2 + 0.08 * math.sin(n), 3)
                from platform_backend.modules.vps import state_repository

                with self.store.engine.begin() as c:
                    c.execute(
                        insert(state_repository.observations).values(
                            id=uuid4().hex,
                            host_id=host_id,
                            received_at=now - (20 - n) * 15,
                            payload=json.dumps(sample),
                        )
                    )
        repository.set_host_projects(self.store, "vps_lectify", ["lectify"])
        self.projects["vps_lectify"] = [
            {
                "projectId": "lectify",
                "digest": "mock-lectify-compose",
                "containers": [
                    {
                        "ID": "mock_gateway",
                        "Name": "platform-lectify-gateway-1",
                        "Service": "gateway",
                        "State": "running",
                        "Status": "Up 2 days",
                        "Publishers": [],
                    }
                ],
            }
        ]
        self.routes["vps_lectify"] = [
            {
                "projectId": "lectify",
                "service": "gateway",
                "hostname": "gateway.lectify.apps.platform.internal",
                "listenPort": 80,
                "upstreamPort": 8080,
                "visibility": "private",
            }
        ]
        self.store.save_network(
            {
                "mesh_hub_ip": "10.77.0.1",
                "hub_host": {"id": "vps_hub"},
                "dns_records": {
                    "platform-hub.vps.platform.internal": "10.77.0.1",
                    "lectify-apps.vps.platform.internal": "10.77.0.3",
                    "gateway.lectify.apps.platform.internal": "10.77.0.3",
                },
            }
        )
        service.audit(
            self.store,
            "vps_lectify",
            "vps.mock.seeded",
            actor="worker",
            details={"synthetic": True},
        )

    def advance(self):
        with self.lock:
            for job in reversed(self.store.list_jobs()):
                if (
                    job["status"] == "running"
                    and job["id"] in self.started
                    and time.monotonic() - self.started[job["id"]] >= self.delay
                ):
                    try:
                        service.authorize_queued_command(self.store, job)
                        result = self.handlers[job["kind"]](job)
                        status = (
                            result.get("status", "succeeded")
                            if job["kind"]
                            in ("vps.command", "vps.service-action", "vps.project-down")
                            else "succeeded"
                        )
                        error = "MOCK_COMMAND_FAILED" if status == "failed" else None
                    except Exception as exc:
                        result = {}
                        status = "needs_attention"
                        error = type(exc).__name__
                    self.store.finish(job, status, result, error)
                    service.step(
                        self.store,
                        job["id"],
                        job["kind"],
                        "succeeded" if status == "succeeded" else "failed",
                        attempt=job["fence"],
                    )
                    service.audit(
                        self.store,
                        job["host_id"],
                        job["kind"] + ".finished",
                        actor="worker",
                        operation_id=job["id"],
                        details={"status": status, "synthetic": True},
                    )
                    self.started.pop(job["id"], None)
            for lane in ("control", "observe", "obs-backup"):
                job = self.store.claim("mock-runtime", lane=lane)
                if job:
                    self.started[job["id"]] = time.monotonic()
                    service.step(
                        self.store,
                        job["id"],
                        job["kind"],
                        "running",
                        attempt=job["fence"],
                    )
                    if job["kind"] in (
                        "vps.command",
                        "vps.service-action",
                        "vps.project-down",
                    ):
                        self.receipt_hosts[job["id"]] = job["host_id"]
                        self.receipts[job["id"]] = {
                            "commandId": job["id"],
                            "status": "running",
                            "createdAt": job["created_at"],
                            "startedAt": time.time(),
                            "finishedAt": None,
                            "exitCode": None,
                            "error": None,
                            "outputBytes": 0,
                            "truncated": False,
                        }

    def onboard(self, job):
        host = self.store.host(job["host_id"])
        public = json.loads(host["public"])
        public.update(
            agentUrl="http://" + host["mesh_ip"] + ":1111",
            hostKeyFingerprint=self.host_key["fingerprint"],
        )
        self.store.save_host(host["id"], public=json.dumps(public), status="ready")
        config = self.configure_host(host["id"])
        self.store.save_host(
            host["id"], observation=json.dumps(self.inventory(host["id"]))
        )
        network = self.store.network()
        network.setdefault("dns_records", {})[
            public.get("dnsName", host["name"] + ".vps.platform.internal")
        ] = host["mesh_ip"]
        self.store.save_network(network)
        return {
            "agent_url": public["agentUrl"],
            "mesh_ip": host["mesh_ip"],
            "host_key_fingerprint": self.host_key["fingerprint"],
            "configuration": config,
        }

    def configure(self, job):
        return self.configure_host(job["host_id"], json.loads(job["input"]))

    def observe(self, job):
        result = self.inventory(job["host_id"])
        repository.persist_observation_receipt(
            self.store, self.store.host(job["host_id"]), job, result
        )
        return result

    def connection_check(self, job):
        public = json.loads(self.store.host(job["host_id"])["public"])
        identity = "ssh_check_" + uuid4().hex
        repository.create_secret_setting(
            self.store,
            "hostkey:" + identity,
            {
                "hostId": job["host_id"],
                "host": public["sshHost"],
                "port": public["sshPort"],
                "key": self.host_key,
                "expiresAt": time.time() + 120,
            },
        )
        return {
            "presentedFingerprint": self.host_key["fingerprint"],
            "knownFingerprint": public.get("hostKeyFingerprint"),
            "hostKeyState": "verified"
            if public.get("hostKeyFingerprint") == self.host_key["fingerprint"]
            else "unverified",
            "challengeId": identity,
            "expiresAt": time.time() + 120,
        }

    def command(self, job):
        receipt = self.receipts[job["id"]]
        if receipt["status"] == "cancelled":
            return deepcopy(receipt)
        payload = json.loads(job["input"])
        failed = payload.get("argv", [""])[0] == "mock-fail"
        output = "[mock] Операция смоделирована. Команды на ОС не выполнялись.\n"
        self.outputs[job["id"]] = output
        receipt.update(
            status="failed" if failed else "succeeded",
            finishedAt=time.time(),
            exitCode=1 if failed else 0,
            error="Synthetic failure" if failed else None,
            outputBytes=len(output.encode()),
        )
        if job["kind"] == "vps.project-down" and not failed:
            self.projects[job["host_id"]] = [
                p
                for p in self.projects.get(job["host_id"], [])
                if p["projectId"] != payload["projectId"]
            ]
            self.routes[job["host_id"]] = [
                r
                for r in self.routes.get(job["host_id"], [])
                if r["projectId"] != payload["projectId"]
            ]
            return {**receipt, "privateEndpoints": []}
        return deepcopy(receipt)

    def deploy_observability(self, job):
        payload = json.loads(job["input"])
        config = self.store.network()
        address = self.store.host(job["host_id"])["mesh_ip"]
        name = site_dns_name(payload["zoneId"], payload["site"], config)
        config.setdefault(RECORDS_KEY, {})[name] = address
        config.setdefault("dns_records", {})[name] = address
        self.store.save_network(config)
        return {"storage": "local", "synthetic": True, "bundleVersion": BUNDLE_VERSION}

    def publish_dns(self, job):
        payload = json.loads(job["input"])
        network = self.store.network()
        network.setdefault("dns_records", {})[payload["name"]] = payload["ip"]
        self.store.save_network(network)
        return {"record": payload["name"], "ip": payload["ip"], "published": True}

    def detach(self, job):
        payload = json.loads(job["input"])
        host = self.store.host(job["host_id"])
        public = json.loads(host["public"])
        if payload["plan"]["expiresAt"] < time.time() or payload["plan"][
            "revision"
        ] != public.get("revision", 1):
            raise ValueError("Detach plan expired or VPS changed")
        if (
            service.project_fingerprint(self.projects.get(host["id"], []))
            != payload["plan"]["fingerprint"]
        ):
            raise ValueError("Consumers changed")
        if payload["instanceDisposition"] == "stop-owned":
            self.projects[host["id"]] = []
            self.routes[host["id"]] = []
        repository.update_agent(
            self.store, host["id"], status="revoked", desired_status="revoked"
        )
        public.update(
            agentUrl=None,
            schedulingEnabled=False,
            revision=public.get("revision", 1) + 1,
        )
        self.store.save_host(host["id"], status="detached", public=json.dumps(public))
        return {
            "vpsId": host["id"],
            "detached": True,
            "managementStopped": True,
            "agentStopScheduled": True,
            "agentCredentialRevoked": True,
            "networkRetained": True,
            "containersRetained": payload["instanceDisposition"] == "retain",
        }

    def agent_action(self, job):
        action = job["kind"].removeprefix("agent.")
        host_id = job["host_id"]
        if action == "revoke":
            repository.update_agent(
                self.store, host_id, status="revoked", desired_status="revoked"
            )
            return {
                "agentId": service.ensure_agent(self.store, host_id)["id"],
                "revoked": True,
                "recovery": "ssh-re-enrollment",
            }
        if action == "re-enroll":
            repository.update_agent(
                self.store,
                host_id,
                remote_identity="mock_agent_" + uuid4().hex,
                status="unknown",
                desired_status="active",
            )
            self.onboard(job)
        if action == "restart":
            self.boots[host_id] = uuid4().hex
        if action == "rotate-credential":
            row = self.store.host(host_id)
            credentials = self.store.decrypt(row["credential"])
            credentials["agent_token"] = secrets.token_urlsafe(48)
            self.store.save_host(host_id, credential=self.store.encrypt(credentials))
            agent = service.ensure_agent(self.store, host_id)
            repository.update_agent(
                self.store,
                host_id,
                credential_generation=agent["credential_generation"] + 1,
            )
        service.observe_agent(self.store, host_id, self.identity(host_id))
        return service.public_agent(service.ensure_agent(self.store, host_id))
