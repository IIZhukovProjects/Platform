"""Docker operations for owned application replicas and private HTTP routing."""

import json
import re
from ipaddress import IPv4Address, ip_network
from pathlib import Path
from tempfile import TemporaryDirectory

from .data_runtime import safe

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

    def remove(self):
        if self.inspect():
            self.runtime.run(["docker", "rm", "-f", self.name], timeout=35)
        return {}

    def stop(self):
        info = self.inspect()
        if info and info["State"]["Running"]:
            self.runtime.run(["docker", "stop", "-t", "15", self.name], timeout=35)
        return {}

    def restore(self, port):
        info = self.inspect()
        if not info:
            raise ValueError("Retired container is missing")
        if not info["State"]["Running"]:
            self.runtime.run(["docker", "start", self.name], timeout=35)
        return self.state(port)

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
        registry = image.split("/", 1)[0]
        credentials = payload.get("registry")
        with TemporaryDirectory(dir=self.root) as directory:
            docker = ["docker", "--config", directory]
            if credentials:
                self.runtime.run(
                    [
                        *docker,
                        "login",
                        registry,
                        "--username",
                        credentials["username"],
                        "--password-stdin",
                    ],
                    input=credentials["password"].encode(),
                    timeout=20,
                )
            self.runtime.run([*docker, "pull", image], timeout=900)
            existing = self.inspect()
            if existing:
                if existing["Config"]["Image"] != image or one_shot:
                    raise ValueError(
                        "Existing container differs from requested workload"
                    )
                if not existing["State"]["Running"]:
                    self.runtime.run(["docker", "start", self.name], timeout=30)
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
                argv.extend(
                    ["--restart", "unless-stopped", "-p", f"{self.ip}::{port}/tcp"]
                )
            argv.extend([image, *payload.get("command", [])])
            self.runtime.run(argv, timeout=35)
            if one_shot:
                try:
                    code = self.runtime.run(
                        ["docker", "wait", self.name], timeout=300
                    ).strip()
                    if code != b"0":
                        raise RuntimeError("Workload command failed")
                    return {"exitCode": 0}
                finally:
                    self.remove()
        return self.state(port)

    def state(self, port):
        info = self.inspect()
        if not info or not info["State"]["Running"]:
            raise RuntimeError("Container is not running")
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
                self.runtime.run(
                    [
                        "docker",
                        "run",
                        "-d",
                        "--name",
                        self.name,
                        "--restart",
                        "unless-stopped",
                        "--label",
                        f"{LABEL}={self.root.name}",
                        "-p",
                        f"{self.ip}::8080",
                        "--mount",
                        mount,
                        image,
                        "nginx",
                        "-g",
                        "daemon off;",
                        "-c",
                        "/platform/nginx.conf",
                    ],
                    timeout=120,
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
        if action == "delivery-start":
            return self.start(payload)
        if action == "delivery-command":
            return self.start(payload, one_shot=True)
        if action == "delivery-stop":
            return self.stop() if payload.get("retain") is True else self.remove()
        if action == "delivery-restore":
            return self.restore(payload["port"])
        if action == "delivery-gateway":
            return self.gateway(payload)
        raise ValueError("Unknown deployment task")
