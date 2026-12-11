"""Orchestration for an installation, through the VPS agent after initial enrollment."""

import hashlib
import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict

import httpx
from cryptography.fernet import Fernet

from .client import ClientError
from .instance import WORKERS, Control, poll

CONTROL_PORT = 8000
UI_PORT = 18101
REGISTRY_PORT = 5443


def environment(values):
    # Values are generated here and sent over SFTP into a private Docker env file.
    if any("\n" in value or "\r" in value for value in values.values()):
        raise ClientError("Invalid environment value")
    return "".join(f"{key}={value}\n" for key, value in values.items()).encode()


def compact(value):
    return json.dumps(value, separators=(",", ":"))


class Installation:
    def __init__(self, topology, nodes, commit):
        self.topology, self.nodes, self.commit = topology, nodes, commit
        self.hub = nodes[topology.hub]
        self.root = topology.root
        self.release_dir = self.root + "/releases/" + commit
        self.image = "platform-install-control:" + commit
        self.frontend = "platform-install-ui:" + commit
        self.bootstrap_env = self.root + "/bootstrap.env"
        self.config = self.root + "/config.env"
        self.data = self.root + "/state"
        self.builder = topology.builder_host or topology.replicas[0]
        self.build_worker = topology.worker_targets[0]
        self.id = "ctl-" + hashlib.sha256(topology.name.encode()).hexdigest()[:16]

    def stage(self, archive, prepare, *, initial):
        targets = dict.fromkeys(
            [
                *self.topology.service_hosts,
                self.topology.hub,
                *([self.topology.edge, *self.topology.hosts] if initial else []),
            ]
        )
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        with ThreadPoolExecutor(max_workers=3) as tasks:
            futures = [
                tasks.submit(
                    self.stage_host, address, archive, prepare, digest, initial
                )
                for address in targets
            ]
            for future in futures:
                future.result()

    def stage_host(self, address, archive, prepare, digest, initial):
        node = self.nodes[address]
        print("Staging " + address, flush=True)
        # Preserve the traversal ACL granted to the rootless builder on existing installs.
        node.command("mkdir", "-p", "-m", "0700", self.root)
        node.command("install", "-d", "-m", "0700", self.release_dir, self.data)
        if initial:
            script = self.root + "/prepare.sh"
            node.put(prepare, script, 0o700)
            node.command("sh", script)
        if address not in (self.topology.hub, *self.topology.service_hosts):
            return
        path = self.release_dir + "/source.tgz"
        node.put(archive, path)
        node.command(
            "sha256sum", "-c", "-", stdin=(digest + "  " + path + "\n").encode()
        )
        node.command("tar", "--no-same-owner", "-xzf", path, "-C", self.release_dir)
        node.command("rm", "-f", path)
        node.command(
            "docker",
            "build",
            "--target",
            "installation",
            "-t",
            self.image,
            "-f",
            self.release_dir + "/backend/Dockerfile",
            self.release_dir,
        )
        if address in self.topology.replicas:
            node.command(
                "docker", "build", "-t", self.frontend, self.release_dir + "/frontend"
            )

    @contextmanager
    def control(self, address, token, port=CONTROL_PORT):
        with (
            self.nodes[address].forward("127.0.0.1", port) as forwarded,
            httpx.Client(
                base_url=f"http://127.0.0.1:{forwarded}",
                headers={"Authorization": "Bearer " + token},
                timeout=45,
                trust_env=False,
            ) as http,
        ):

            def ready():
                try:
                    return http.get("/readyz").is_success
                except httpx.TransportError:
                    return False

            poll("API readiness on " + address, ready, bool, timeout=120)
            yield Control(http, self.topology.name)

    def seed(self, token, passwords):
        labels = {}
        with self.control(self.topology.hub, token, 18200) as api:
            ordered = list(dict.fromkeys([self.topology.hub, *self.topology.hosts]))
            hosts = {}
            for index, address in enumerate(ordered, 1):
                name = f"vps-{index}"
                labels[address] = name
                print("Enrolling agent on " + address, flush=True)
                api.wait(
                    api.request(
                        "POST",
                        "/vps",
                        {
                            "name": name,
                            "ssh": {
                                "host": address,
                                "username": "root",
                                "password": passwords[address],
                                "expectedFingerprint": self.nodes[address].key,
                            },
                            "labels": {"datacenter": name},
                        },
                        key="onboard-" + name,
                    ),
                    "operations",
                )
                entries = api.request("GET", "/vps")["entities"]["vps"].values()
                host = next(
                    value for value in entries if value["ssh"]["host"] == address
                )
                hosts[address] = {
                    "id": host["id"],
                    "mesh": host["addresses"]["privateIpv4"],
                }

            project = next(
                (
                    item
                    for item in api.request("GET", "/projects")
                    if item["slug"] == "platform"
                ),
                None,
            ) or api.request(
                "POST", "/projects", {"name": "Platform", "slug": "platform"}
            )
            existing_targets = {
                item["name"]: item["id"]
                for item in api.request("GET", "/backup-targets")
            }
            targets = [
                existing_targets.get("Platform backup " + labels[address])
                or api.request(
                    "POST",
                    "/backup-targets",
                    {
                        "name": "Platform backup " + labels[address],
                        "vpsId": hosts[address]["id"],
                        "kind": "vps",
                        "directory": "control-database",
                    },
                )["id"]
                for address in self.topology.backups
            ]
            print("Provisioning the Platform PostgreSQL cluster", flush=True)
            cluster = api.cluster(
                "Platform PostgreSQL",
                "postgresql",
                [hosts[h]["id"] for h in self.topology.database],
                profile="ha" if len(self.topology.database) == 3 else "single",
                bindings=[{"projectId": project["id"]}],
                targets=targets,
            )
            if targets:
                api.request(
                    "PUT",
                    f"/data-clusters/{cluster['id']}/backup-policy",
                    {
                        "enabled": True,
                        "hour": 3,
                        "timezone": "UTC",
                        "keepLast": 3,
                        "targetIds": targets,
                    },
                )
        return hosts, project, cluster

    def start_bootstrap(self):
        for name, argv in {
            "api": [
                "uvicorn",
                "platform_backend.app:create_app",
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                "18200",
            ],
            "vps": ["python", "-m", WORKERS["vps"]],
            "data-infra": ["python", "-m", WORKERS["data-infra"]],
        }.items():
            self.hub.command(
                "docker",
                "run",
                "-d",
                "--name",
                f"{self.id}-bootstrap-{name}",
                "--network",
                "host",
                "--env-file",
                self.bootstrap_env,
                "-v",
                self.data + ":/state",
                self.image,
                *argv,
            )

    def stop_bootstrap(self):
        names = {f"{self.id}-bootstrap-{name}" for name in ("api", "vps", "data-infra")}
        existing = self.hub.command(
            "docker", "ps", "-a", "--format", "{{.Names}}"
        ).splitlines()
        selected = sorted(names.intersection(existing))
        if selected:
            self.hub.command("docker", "rm", "-f", *selected)

    def install(self, passwords, wheels):
        try:
            self.hub.read(self.config)
        except FileNotFoundError:
            pass
        else:
            raise ClientError("A control database is already configured on the hub")
        registry_password = secrets.token_hex(24)
        values = {
            "PLATFORM_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "PLATFORM_CONTROL_TOKEN": secrets.token_urlsafe(32),
            "PLATFORM_STATE_DIR": "/state",
            "PLATFORM_AGENT_SOURCE": "/app/agent",
            "PLATFORM_PUBLIC_URL": self.topology.url,
            "PLATFORM_VPN_ENDPOINT": self.builder + ":51821",
            "PLATFORM_SECURE_COOKIES": "false" if self.topology.private else "true",
        }
        if self.topology.grafana_domain:
            values["PLATFORM_GRAFANA_URL"] = "https://" + self.topology.grafana_domain
        if self.topology.s3_domain:
            values["PLATFORM_PUBLIC_S3_HOST"] = self.topology.s3_domain
        try:
            saved = self.hub.read(self.bootstrap_env)
        except FileNotFoundError:
            self.hub.put(environment(values), self.bootstrap_env)
        else:
            values = dict(line.split("=", 1) for line in saved.decode().splitlines())
            self.stop_bootstrap()
        if callback := getattr(self, 'configuration_saved', None):
            callback(dict(values))
        self.start_bootstrap()
        token = values["PLATFORM_CONTROL_TOKEN"]
        hosts, project, cluster = self.seed(token, passwords)
        self.stop_bootstrap()
        database_url = self.data + "/database-url"
        self.runtime(
            "move",
            {
                "cluster": cluster["id"],
                "password": secrets.token_hex(24),
                "output": "/state/database-url",
            },
            env=self.bootstrap_env,
        )
        values["DATABASE_URL"] = self.hub.read(database_url).decode()
        values["PLATFORM_TRACE_PROJECT_ID"] = project["id"]
        values["PLATFORM_DELIVERY_REGISTRY"] = (
            f"{hosts[self.builder]['mesh']}:{REGISTRY_PORT}"
        )
        if wheels:
            values["PLATFORM_CODEGEN_WHEELS"] = "/wheels"
        self.hub.put(environment(values), self.config)
        if callback := getattr(self, 'configuration_saved', None):
            callback(dict(values))
        self.hub.command("rm", "-f", database_url, self.bootstrap_env)
        self.setup_builder(
            values["PLATFORM_DELIVERY_REGISTRY"], registry_password, wheels
        )
        if not self.topology.domain and not self.topology.private:
            self.setup_edge(hosts)
        self.configure_mesh_api(hosts)
        fence = time.time_ns() // 10**9
        for address in self.topology.service_hosts:
            self.apply(address, hosts, values, fence)
            if address in self.topology.replicas:
                with self.control(address, token):
                    pass
        with self.control(self.topology.replicas[0], token) as api:
            grafana = self.register_platform(api, hosts, project, cluster)
            if self.topology.domain:
                self.configure_ingress(api, hosts, project, grafana)
            if not self.topology.private:
                self.public_ready()
            if self.topology.grafana_domain:
                api.request("POST", "/grafana/configure")
            invite = api.request(
                "POST",
                "/invitations",
                {
                    "delivery": "link",
                    "memberships": [
                        {"roleId": "role_administrator", "scope": {"type": "platform"}}
                    ],
                },
            )["url"]
        state = {
            **asdict(self.topology),
            "commit": self.commit,
            "hostsState": hosts,
            "pins": {address: node.key for address, node in self.nodes.items()},
        }
        return state, invite

    def runtime(self, action, values, *, env=None):
        self.hub.command(
            "docker",
            "run",
            "--rm",
            "-i",
            "--network",
            "host",
            "--env-file",
            env or self.config,
            "-v",
            self.data + ":/state",
            self.image,
            "python",
            "/app/platform-installation.py",
            stdin=compact({"action": action, **values}).encode(),
        )

    def register_platform(self, api, hosts, project, cluster):
        # Register the existing DB and provision read-only access for the Data UI.
        binding = [{"projectId": project["id"]}]
        resource = api.request(
            "POST",
            f"/data-clusters/{cluster['id']}/resources",
            {
                "kind": "postgresql-database",
                "name": "platform",
                "bindings": binding,
            },
        )
        self.runtime(
            "read-only",
            {
                "cluster": cluster["id"],
                "project": project["id"],
                "resource": resource["id"],
            },
        )
        zone = api.request(
            "POST",
            "/observability/zones",
            {
                "name": "Platform observability",
                "primary": {
                    "vpsId": hosts[self.topology.observability]["id"],
                    "failureDomain": "primary",
                },
            },
        )
        api.request(
            "PUT",
            f"/projects/{project['id']}/observability-zone",
            {"zoneId": zone["id"]},
        )
        for deployment in api.request(
            "POST", f"/observability/zones/{zone['id']}/deployments"
        ):
            api.wait({"data": {"id": deployment["operationId"]}}, "operations")
        for address in self.topology.hosts:
            if address == self.topology.observability:
                continue
            host = hosts[address]["id"]
            collector = api.request(
                "PUT",
                f"/observability/zones/{zone['id']}/collectors/{host}",
                {"enabled": True, "generation": 0},
            )
            api.wait({"data": {"id": collector["operationId"]}}, "operations")

        return api.request("GET", f"/observability/zones/{zone['id']}/deployments")[0]

    def configure_ingress(self, api, hosts, project, grafana):
        from .installation_ingress import configure_ingress

        return configure_ingress(self, api, hosts, project, grafana)

    def setup_builder(self, registry, password, wheels):
        from .installation_edge import configure_builder

        configure_builder(self, registry, password, wheels)

    def setup_edge(self, hosts):
        from .installation_edge import configure_edge

        configure_edge(self, hosts)

    def configure_mesh_api(self, hosts):
        if self.topology.hub in self.topology.replicas:
            return
        from .installation_edge import configure_mesh_api

        configure_mesh_api(self, hosts)

    def bundle(self, address, hosts, values):
        mesh = hosts[address]["mesh"]
        common = {
            "image": self.image,
            "network_mode": "host",
            "restart": "unless-stopped",
            "init": True,
            "environment": values,
            "volumes": [self.data + ":/state"],
            "security_opt": ["no-new-privileges:true"],
        }
        services = {}
        if address in self.topology.worker_targets:
            services.update(self.worker_services(address, values, common))
        if address == self.builder:
            services["vpn"] = {
                **common,
                "cap_add": ["NET_ADMIN"],
                "devices": ["/dev/net/tun:/dev/net/tun"],
                "command": ["python", "-m", "platform_vpn_gateway.main"],
            }
        if address in self.topology.replicas:
            services["api"] = {
                **common,
                "command": [
                    "uvicorn",
                    "platform_backend.app:create_app",
                    "--factory",
                    "--host",
                    "0.0.0.0",
                    "--port",
                    str(CONTROL_PORT),
                ],
            }
            services["ui"] = {
                "image": self.frontend,
                "restart": "unless-stopped",
                "init": True,
                "ports": [f"{mesh}:{UI_PORT}:80"],
                "environment": {"PLATFORM_API_UPSTREAM": f"{mesh}:{CONTROL_PORT}"},
            }
        return {"services": services}

    def worker_services(self, address, values, common):
        services = {
            role: {**common, "command": ["python", "-m", module]}
            for role, module in WORKERS.items()
        }
        services['vps']['volumes'] = [*common['volumes'], self.root + '/registry-client:/registry-client:ro']
        services['vps']['environment'] = {**values,
            'PLATFORM_DELIVERY_PULL_CREDENTIAL_FILE': '/registry-client/pull.json',
            'PLATFORM_IMAGE_REGISTRY_CA_FILE': '/registry-client/ca.crt'}
        delivery = services["delivery"]
        delivery["volumes"] = [
            *common["volumes"],
            self.root + "/registry-client:/registry-client:ro",
        ]
        delivery["environment"] = {
            **values,
            "PLATFORM_DELIVERY_PULL_CREDENTIAL_FILE": "/registry-client/pull.json",
        }
        if address != self.build_worker:
            delivery["environment"]["PLATFORM_DELIVERY_WORKER_ROLE"] = "rollout"
        else:
            delivery["environment"].update(
                PLATFORM_DELIVERY_DOCKER_HOST="unix:///builder/docker.sock",
                PLATFORM_DELIVERY_PUSH_CONFIG="/registry-client",
            )
            delivery["volumes"].append(self.root + "/builder:/builder")
            if "PLATFORM_CODEGEN_WHEELS" in values:
                delivery["volumes"].append(self.root + "/wheels:/wheels:ro")
        return services

    def running_images(self, address):
        output = self.nodes[address].command(
            "docker", "ps", "--filter", f"label=com.docker.compose.project=pd-{self.id}",
            "--format", '{{.Label "com.docker.compose.service"}} {{.Image}}',
        )
        rows = [line.split() for line in output.splitlines()]
        if any(len(row) != 2 for row in rows) or len({row[0] for row in rows}) != len(rows):
            raise ClientError(f"Unexpected Platform container inventory on {address}")
        return dict(rows)

    def verify_release(self, address, bundle):
        expected = {role: spec["image"] for role, spec in bundle["services"].items()}
        poll(
            f"Platform release on {address} ({', '.join(sorted(expected))})",
            lambda: self.running_images(address),
            lambda running: running == expected,
            timeout=90,
        )

    def apply(self, address, hosts, values, fence, *, previous_images=None):
        from .installation_edge import firewall

        firewall(self, address)
        print("Applying platform through VPS agent on " + address, flush=True)
        bundle = self.bundle(address, hosts, values)
        if previous_images:
            for role, spec in bundle["services"].items():
                if role in previous_images:
                    spec["image"] = previous_images[role]
        self.runtime(
            "apply",
            {
                "host": hosts[address]["id"],
                "instance": self.id,
                "fence": fence,
                "files": {"compose.json": compact(bundle)},
            },
        )
        self.verify_release(address, bundle)

    def public_ready(self):
        def ready():
            try:
                return httpx.get(
                    self.topology.url + "/readyz", timeout=6, trust_env=False
                ).is_success
            except httpx.TransportError:
                return False

        poll("public HTTPS readiness", ready, bool, timeout=90)

    def read_config(self):
        return dict(
            line.split("=", 1)
            for line in self.hub.read(self.config).decode().splitlines()
        )

    def consolidate(self, state, removed):
        from .installation_ingress import retain_platform_replicas

        hosts = state["hostsState"]
        with self.control(self.builder, self.read_config()["PLATFORM_CONTROL_TOKEN"]) as api:
            if self.topology.domain:
                retain_platform_replicas(api, [hosts[address]["id"] for address in self.topology.replicas])
        fence = time.time_ns() // 10**9
        for address in removed:
            if address in self.topology.worker_targets:
                continue
            self.runtime("stop", {"host": hosts[address]["id"], "instance": self.id, "fence": fence})
        if self.topology.hub in removed:
            self.configure_mesh_api(hosts)
            endpoint = hosts[self.topology.hub]["mesh"]
            with self.hub.forward(endpoint, CONTROL_PORT) as port:
                def mesh_ready():
                    try:
                        return httpx.get(f"http://127.0.0.1:{port}/readyz", timeout=5, trust_env=False).is_success
                    except httpx.TransportError:
                        return False

                poll("private Platform relay", mesh_ready, bool, timeout=90)
        if not self.topology.private:
            self.public_ready()

    def redeploy(self, state):
        values = self.read_config()
        if self.topology.grafana_domain:
            values["PLATFORM_GRAFANA_URL"] = "https://" + self.topology.grafana_domain
        if self.topology.s3_domain:
            values["PLATFORM_PUBLIC_S3_HOST"] = self.topology.s3_domain
        token = values["PLATFORM_CONTROL_TOKEN"]
        previous = Installation(self.topology, self.nodes, state["commit"])
        hosts = state["hostsState"]
        fence = time.time_ns() // 10**9
        old_images = {address: self.running_images(address) for address in self.topology.service_hosts}
        attempted = []
        try:
            for address in self.topology.service_hosts:
                attempted.append(address)
                self.apply(address, hosts, values, fence)
                if address in self.topology.replicas:
                    with self.control(address, token):
                        pass
                    if not self.topology.private:
                        self.public_ready()
        except (ClientError, httpx.HTTPError):
            for address in reversed(attempted):
                previous.apply(address, hosts, values, fence + 1, previous_images=old_images[address])
                if address in self.topology.replicas:
                    with previous.control(address, token):
                        pass
            raise
