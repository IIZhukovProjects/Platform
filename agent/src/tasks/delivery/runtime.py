"""Docker operations for owned application replicas and private HTTP routing."""

import json
import re
from ipaddress import IPv4Address, ip_network
from pathlib import Path

from ...infrastructure.registry import registry_session
from ..validation import safe
from .ports import port_conflict, recover_publication, run_published

IMAGE = re.compile(r"[A-Za-z0-9.:/_-]+@sha256:[0-9a-f]{64}")
ENV = re.compile(r"[A-Z][A-Z0-9_]{0,127}")
ROUTE = re.compile(r"[a-z][a-z0-9_-]{0,62}")
LABEL = "platform.delivery.instance"


class DeploymentRuntime:
    def __init__(self, runtime, root):
        self.runtime, self.root = runtime, root
        self.name = "platform-" + safe(root.name)
        self.ip = str(IPv4Address(runtime.settings.private_ip))

    def inspect(self):
        try:
            info = json.loads(
                self.runtime.run(["docker", "inspect", self.name], timeout=8)
            )[0]
        except RuntimeError:
            return None
        if (info["Config"].get("Labels") or {}).get(LABEL) != self.root.name:
            raise ValueError("Container name is already owned")
        return info

    def relocation_reference(self, payload):
        expected, image = (
            payload.get("expectedContainerId"),
            payload.get("expectedImageId"),
        )
        if not (
            isinstance(expected, str)
            and re.fullmatch(r"[0-9a-f]{64}", expected)
            and isinstance(image, str)
            and re.fullmatch(r"sha256:[0-9a-f]{64}", image)
        ):
            raise ValueError("Exact relocation source identity required")
        info = self.inspect()
        if not info or (info["Id"], info["Image"]) != (expected, image):
            raise ValueError("Relocation source identity changed")
        if not self.relocation_proof(info, require_running=False)["safe"]:
            raise ValueError("Relocation source is no longer safe")
        return expected

    def remove(self, payload=None):
        if payload and (
            "expectedContainerId" in payload or "expectedImageId" in payload
        ):
            identity = self.relocation_reference(payload)
            self.runtime.run(["docker", "rm", "-f", identity], timeout=35)
            if self.inspect() is not None:
                raise ValueError("Relocation source name was replaced during removal")
        elif self.inspect():
            self.runtime.run(["docker", "rm", "-f", self.name], timeout=35)
        return {}

    def stop(self, payload=None):
        if payload and (
            "expectedContainerId" in payload or "expectedImageId" in payload
        ):
            identity = self.relocation_reference(payload)
            self.runtime.run(["docker", "stop", "-t", "15", identity], timeout=35)
            self.relocation_reference(payload)
            return {}
        info = self.inspect()
        if info and info["State"]["Running"]:
            self.runtime.run(["docker", "stop", "-t", "15", self.name], timeout=35)
        return {}

    def restore(self, port, payload=None):
        if payload and (
            "expectedContainerId" in payload or "expectedImageId" in payload
        ):
            identity = self.relocation_reference(payload)
            self.runtime.run(["docker", "start", identity], timeout=35)
            self.relocation_reference(payload)
            return self.state(port, expected_id=identity)
        info = self.inspect()
        if not info:
            raise ValueError("Retired container is missing")
        return self.repair(port, info["Id"])

    def docker_environment(self, values, directory):
        if len(values) > 256 or any(
            not ENV.fullmatch(key)
            or len(value) > 65536
            or any(c in value for c in "\r\n\0")
            for key, value in values.items()
        ):
            raise ValueError("Invalid workload environment")
        path = Path(directory) / "runtime.env"
        self.runtime.write(
            path, "".join(f"{key}={value}\n" for key, value in sorted(values.items()))
        )
        return ["--env-file", str(path)]

    def start(self, payload, *, one_shot=False):
        image = payload["image"]
        if not IMAGE.fullmatch(image):
            raise ValueError("Expected a digest-pinned image")
        credentials = payload.get("registry")
        with registry_session(self.root, [image], credentials or None) as (
            docker,
            directory,
        ):
            self.runtime.run([*docker, "pull", image], timeout=900)
            existing = self.inspect()
            if existing:
                if existing["Config"]["Image"] != image or one_shot:
                    raise ValueError(
                        "Existing container differs from requested workload"
                    )
                if not existing["State"]["Running"]:
                    return self.repair(payload["port"], existing["Id"])
                return self.state(payload["port"])
            argv = [
                *docker,
                "run",
                "--detach",
                "--name",
                self.name,
                "--label",
                f"{LABEL}={self.root.name}",
                "--init",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--pids-limit",
                "128",
                "--cpus",
                str(float(payload["cpu"])),
                "--memory",
                str(int(payload["memory"])),
                "--log-opt",
                "max-size=10m",
                "--log-opt",
                "max-file=3",
            ]
            argv.extend(self.docker_environment(payload["env"], directory))
            dns = payload.get("dns")
            if dns:
                argv.extend(["--dns", str(IPv4Address(dns)), "--dns", "1.1.1.1"])
            if not one_shot:
                port = int(payload["port"])
                if not 1 <= port <= 65535:
                    raise ValueError("Invalid application port")
                argv.extend(["--restart", "unless-stopped"])
            command = [image, *payload.get("command", [])]
            if one_shot:
                self.runtime.run([*argv, *command], timeout=35)
            else:
                run_published(self, argv, port, command)
            if one_shot:
                try:
                    try:
                        code = self.runtime.run(
                            ["docker", "wait", self.name], timeout=300
                        ).strip()
                    except RuntimeError:
                        if payload.get("captureLogs") is not True:
                            raise
                        code = b"-1"
                    if payload.get("captureLogs") is True:
                        from .logs import capture

                        try:
                            diagnostics = capture(
                                self.name, tuple(payload["env"].values())
                            )
                        except (OSError, RuntimeError):
                            diagnostics = dict(
                                available=False,
                                text="",
                                truncated=False,
                                redacted=True,
                                unavailableReason="capture_failed",
                            )
                        if code == b"-1":
                            diagnostics["waitFailed"] = True
                        return {"exitCode": int(code), "diagnostics": diagnostics}
                    if code != b"0":
                        raise RuntimeError("Workload command failed")
                    return {"exitCode": 0}
                finally:
                    self.remove()
        return self.state(port)

    def repair(self, port, container_id):
        info = self.inspect()
        if not info or info["Id"] != container_id:
            raise ValueError("Workload changed before port recovery")
        if info["State"]["Running"]:
            return self.state(port)
        try:
            self.runtime.run(["docker", "start", self.name], timeout=35)
        except RuntimeError:
            failed = self.inspect()
            if not failed or failed["Id"] != container_id or not port_conflict(failed):
                raise
            return recover_publication(self, failed, port)
        return self.state(port)

    def observation(self, *, relocation=False, paused=False):
        info = self.inspect()
        if not info:
            return {"id": self.root.name, "running": False, "ports": []}
        ports = []
        for key, bindings in (info["NetworkSettings"].get("Ports") or {}).items():
            target, protocol = key.split("/")
            if (
                protocol == "tcp"
                and bindings
                and len(bindings) == 1
                and bindings[0]["HostIp"] == self.ip
            ):
                ports.append(
                    {"containerPort": int(target), "port": int(bindings[0]["HostPort"])}
                )
        result = {
            "id": self.root.name,
            "containerId": info["Id"],
            "running": info["State"]["Running"],
            "ip": self.ip,
            "portConflict": port_conflict(info),
            "ports": ports,
        }
        if paused:
            from .paused import stopped
            try:
                stopped(self, {"expectedContainerId": info["Id"], "expectedImageId": info["Image"]})
                from .paused_durable import footprint
                result["pausedFootprint"] = footprint(self, info)
                result["pausedTransferSafe"] = True
            except ValueError:
                result["pausedTransferSafe"] = False
        if relocation:
            result["relocation"] = self.relocation_proof(info)
        return result

    def relocation_proof(self, info, *, require_running=True):
        """Return only finite safety facts; inspect bodies never leave this host."""
        image_id = info["Image"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            raise ValueError("Invalid immutable workload image")
        image = json.loads(
            self.runtime.run(["docker", "image", "inspect", image_id], timeout=8)
        )[0]
        if image.get("Id") != image_id:
            raise ValueError("Workload image changed during inspection")
        config, host = info["Config"], info["HostConfig"]
        reasons = []
        checks = {
            "volumes": bool(
                info.get("Mounts")
                or host.get("Mounts")
                or host.get("Binds")
                or host.get("Tmpfs")
                or host.get("VolumesFrom")
                or config.get("Volumes")
                or (image.get("Config") or {}).get("Volumes")
            ),
            "privileged": bool(host.get("Privileged") or host.get("CapAdd")),
            "devices": bool(
                host.get("Devices")
                or host.get("DeviceRequests")
                or host.get("DeviceCgroupRules")
            ),
            "host_network": host.get("NetworkMode") not in ("default", "bridge"),
            "host_namespaces": bool(
                host.get("PidMode")
                or host.get("IpcMode") not in (None, "", "private")
                or host.get("UTSMode")
                or host.get("UsernsMode")
            ),
        }
        reasons.extend(key for key, unsafe in checks.items() if unsafe)
        current = self.inspect()
        if (
            not current
            or (current["Id"], current["Image"]) != (info["Id"], image_id)
            or require_running
            and not current["State"]["Running"]
        ):
            reasons.append("runtime_changed")
        return dict(
            safe=not reasons,
            reasons=reasons,
            imageId=image_id,
            imageReference=config["Image"],
        )

    def state(self, port, *, expected_id=None):
        info = self.inspect()
        if not info or not info["State"]["Running"]:
            raise RuntimeError("Container is not running")
        if expected_id is not None and info["Id"] != expected_id:
            raise ValueError("Relocation source identity changed")
        bindings = info["NetworkSettings"]["Ports"].get(f"{int(port)}/tcp") or []
        if len(bindings) != 1 or bindings[0]["HostIp"] != self.ip:
            raise RuntimeError("Missing private port mapping")
        return {
            "ip": self.ip,
            "port": int(bindings[0]["HostPort"]),
            "containerId": info["Id"],
        }

    def gateway(self, payload):
        """One stable gateway per environment; atomically replace config and verify reload."""
        publication = payload.get("publicationPort")
        if publication is not None and (
            type(publication) is not int
            or not 1024 <= publication <= 65535
            or publication in {1111, 18880}
        ):
            raise ValueError("Invalid fixed gateway publication")
        current = self.inspect()
        if current and publication is not None:
            bindings = current["HostConfig"].get("PortBindings", {}).get("8080/tcp")
            if bindings != [{"HostIp": self.ip, "HostPort": str(publication)}]:
                raise ValueError("Existing gateway publication differs from migration plan")
            if not current["State"]["Running"]:
                raise ValueError("Fixed gateway must be reconciled before migration")
        generation = payload["generation"]
        if not re.fullmatch(r"[a-f0-9]{16}", generation):
            raise ValueError("Invalid gateway revision")
        routes = payload["routes"]
        if len(routes) > 128:
            raise ValueError("Too many internal routes")
        mesh = ip_network(payload["mesh"])
        if IPv4Address(self.ip) not in mesh or not mesh.is_private:
            raise ValueError("Invalid mesh")
        blocks = [
            "user nginx; worker_processes 1; pid /tmp/nginx.pid;",
            "events { worker_connections 512; }",
            "http { access_log off; client_max_body_size 32m;",
        ]
        for name, endpoints in sorted(routes.items()):
            if not ROUTE.fullmatch(name) or not endpoints or len(endpoints) > 256:
                raise ValueError("Invalid internal route")
            blocks.append(f"upstream s_{name} {{")
            for endpoint in endpoints:
                ip, port = IPv4Address(endpoint["ip"]), int(endpoint["port"])
                if ip not in mesh or not 1024 <= port <= 65535 or port in {1111, 18880}:
                    raise ValueError("Invalid internal upstream")
                blocks.append(f"server {ip}:{port} max_fails=1 fail_timeout=3s;")
            blocks.append("}")
        blocks.append("server { listen 8080;")
        blocks.append(
            f'location = /__delivery_revision {{ return 200 "{generation}"; }}'
        )
        for name in sorted(routes):
            blocks.append(
                f"location /{name}/ {{ proxy_pass http://s_{name}/; proxy_http_version 1.1; proxy_set_header Host $host; proxy_read_timeout 120s; }}"
            )
        blocks.append("} }")
        conf = self.root / "nginx.conf"
        candidate = self.root / "candidate.conf"
        previous = conf.read_text() if conf.exists() else None
        content = "\n".join(blocks) + "\n"
        self.runtime.write(candidate, content)
        image = "nginx:1.30.4-alpine"
        mount = f"type=bind,src={self.root},dst=/platform,readonly"
        self.runtime.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--mount",
                mount,
                image,
                "nginx",
                "-t",
                "-c",
                "/platform/candidate.conf",
            ],
            timeout=120,
        )
        existing = self.inspect()
        self.runtime.write(conf, content)
        try:
            if existing:
                if not existing["State"]["Running"]:
                    self.repair(8080, existing["Id"])
                self.runtime.run(
                    [
                        "docker",
                        "exec",
                        self.name,
                        "nginx",
                        "-s",
                        "reload",
                        "-c",
                        "/platform/nginx.conf",
                    ],
                    timeout=15,
                )
            else:
                run_published(
                    self,
                    [
                        "docker",
                        "run",
                        "-d",
                        *(["--cpus", "0.25", "--memory", str(128 * 1024**2)] if publication is not None else []),
                        "--name",
                        self.name,
                        "--restart",
                        "unless-stopped",
                        "--label",
                        f"{LABEL}={self.root.name}",
                        "--mount",
                        mount,
                    ],
                    8080,
                    [
                        image,
                        "nginx",
                        "-g",
                        "daemon off;",
                        "-c",
                        "/platform/nginx.conf",
                    ],
                    publication=publication,
                )
            return self.state(8080)
        except Exception:
            if previous is not None:
                self.runtime.write(conf, previous)
                if existing:
                    self.runtime.run(
                        [
                            "docker",
                            "exec",
                            self.name,
                            "nginx",
                            "-s",
                            "reload",
                            "-c",
                            "/platform/nginx.conf",
                        ],
                        timeout=15,
                    )
            elif not existing:
                self.remove()
            raise

    def perform(self, action, payload):
        if action.startswith("delivery-paused-reconfigure"):
            from .paused_reconfigure import reconfigure
            return reconfigure(self, action, payload)
        if action.startswith("delivery-paused-"):
            from .paused import perform
            return perform(self, action, payload)
        if action == "delivery-start":
            return self.start(payload)
        if action == "delivery-command":
            return self.start(payload, one_shot=True)
        if action == "delivery-stop":
            return (
                self.stop(payload)
                if payload.get("retain") is True
                else self.remove(payload)
            )
        if action == "delivery-restore":
            return self.restore(payload["port"], payload)
        if action == "delivery-repair":
            return self.repair(payload["port"], payload["containerId"])
        if action == "delivery-gateway":
            return self.gateway(payload)
        raise ValueError("Unknown deployment task")


def install_observation_routes(app, auth, runtime):
    import sqlite3

    from fastapi import Depends, HTTPException, Query

    from .inventory import inventory

    @app.get("/v1/delivery/inventory", dependencies=[Depends(auth)])
    def host_inventory():
        try:
            return inventory(runtime)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            raise HTTPException(503, "Delivery inventory unavailable") from None

    @app.get("/v1/delivery/instances", dependencies=[Depends(auth)])
    def observations(
        ids: list[str] = Query(min_length=1, max_length=64), relocation: bool = False, paused: bool = False
    ):
        if len(set(ids)) != len(ids) or any(
            not re.fullmatch(r"(?:di_|delivery_)[a-f0-9]{32}", value) for value in ids
        ):
            raise HTTPException(422, "Invalid workload identities")
        result = []
        for identity in ids:
            root = runtime.root / "instances" / identity
            if not root.is_dir():
                result.append({"id": identity, "running": False, "ports": []})
            else:
                result.append(
                    DeploymentRuntime(runtime, root).observation(relocation=relocation, paused=paused)
                )
        return {"instances": result}
