import fcntl
import ipaddress
import json
import os
import re
import sqlite3
import subprocess
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


class IngressError(ValueError):
    pass


def _run(argv):
    try:
        subprocess.run(argv, check=True, capture_output=True, timeout=20)
    except (subprocess.SubprocessError, OSError) as exc:
        raise IngressError("nginx configuration validation or reload failed") from exc


def managed_container_subnets():
    """Only local Compose networks in the platform-owned namespace are internal clients."""
    try:
        listed = subprocess.run(
            [
                "docker",
                "network",
                "ls",
                "--no-trunc",
                "--filter",
                "label=com.docker.compose.project",
                "--format",
                "{{.ID}}",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if len(listed.stdout) > 32768:
            raise ValueError()
        identities = listed.stdout.split()
        if len(identities) > 256 or any(
            not re.fullmatch(r"[0-9a-f]{12,64}", value) for value in identities
        ):
            raise ValueError()
        if not identities:
            return []
        inspected = subprocess.run(
            ["docker", "network", "inspect", *identities],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if len(inspected.stdout) > 1048576:
            raise ValueError()
        subnets = set()
        for network in json.loads(inspected.stdout):
            project = (network.get("Labels") or {}).get(
                "com.docker.compose.project", ""
            )
            if network.get("Driver") != "bridge" or not re.fullmatch(
                r"platform-[a-z][a-z0-9-]{0,48}", project
            ):
                continue
            for item in (network.get("IPAM") or {}).get("Config", []):
                if not item.get("Subnet"):
                    continue
                subnet = ipaddress.ip_network(item["Subnet"], strict=False)
                if (
                    subnet.version == 4
                    and subnet.is_private
                    and not subnet.is_loopback
                    and subnet.prefixlen >= 16
                ):
                    subnets.add(str(subnet))
        return sorted(subnets)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        raise IngressError("Managed container network discovery failed") from None


class IngressManager:
    def __init__(
        self,
        state_dir,
        private_ip,
        *,
        config_path=None,
        runner=None,
        network_resolver=None,
    ):
        address = ipaddress.ip_address(private_ip)
        if (
            address.version != 4
            or not address.is_private
            or address.is_unspecified
            or address.is_loopback
        ):
            raise IngressError("Ingress requires an allocated private IPv4")
        self.private_ip = str(address)
        self.root = Path(state_dir) / "ingress"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.config_path = Path(config_path or str(self.root / "nginx.conf"))
        self.config_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.root / "ingress.sqlite3"
        self.runner = runner or _run
        self.network_resolver = network_resolver or managed_container_subnets
        with self.connect() as db:
            db.executescript("""CREATE TABLE IF NOT EXISTS routes(id TEXT PRIMARY KEY,project TEXT NOT NULL,hostname TEXT NOT NULL,port INTEGER NOT NULL,spec TEXT NOT NULL,UNIQUE(hostname,port));
            CREATE TABLE IF NOT EXISTS generation(id INTEGER PRIMARY KEY CHECK(id=1),value INTEGER NOT NULL);
            INSERT OR IGNORE INTO generation(id,value) VALUES(1,0);""")
        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def locked(self):
        fd = os.open(self.root / "activate.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def state(self):
        with self.connect() as db:
            return {
                "generation": db.execute(
                    "SELECT value FROM generation WHERE id=1"
                ).fetchone()[0],
                "routes": [
                    json.loads(row["spec"])
                    for row in db.execute(
                        "SELECT spec FROM routes ORDER BY hostname,port"
                    )
                ],
            }

    def render(self, routes, container_cidrs=()):
        trusted = []
        for value in container_cidrs:
            subnet = ipaddress.ip_network(value)
            if subnet.version != 4 or not subnet.is_private or subnet.prefixlen < 16:
                raise IngressError("Invalid managed container subnet")
            trusted.append(str(subnet))
        public = any(route["visibility"] == "public" for route in routes)
        listens = (
            ["0.0.0.0:80"] if public else [self.private_ip + ":80", "127.0.0.1:80"]
        )
        listen = " ".join("listen " + address + ";" for address in listens)
        # Paths supplied by operators, quoted only after refusing nginx syntax/control characters.
        for path in (self.root / "nginx.pid", self.root / "error.log"):
            if not re.fullmatch(r"[a-zA-Z0-9_./-]+", str(path)):
                raise IngressError("Unsafe ingress state path")
        blocks = [
            f"pid {self.root}/nginx.pid;",
            "error_log " + str(self.root / "error.log") + " warn;",
            "events { worker_connections 256; }",
            "http {",
            # Up to 253-byte validated FQDNs must also work on nginx builds whose
            # default server-name hash bucket is only 32 bytes (Ubuntu 22.04).
            "server_names_hash_bucket_size 512;",
            "server_names_hash_max_size 4096;",
            "access_log off;",
            "server_tokens off;",
            f"server {{ {listen.replace(';', ' default_server;', 1)} server_name _; return 444; }}",
        ]
        for route in sorted(
            routes, key=lambda row: (row["hostname"], row["listenPort"])
        ):
            acl = ""
            if route["visibility"] == "private":
                network = ipaddress.ip_network(self.private_ip + "/24", strict=False)
                acl = (
                    f"allow 127.0.0.1; allow {network}; "
                    + "".join(f"allow {subnet}; " for subnet in trusted)
                    + "deny all;"
                )
            blocks.append(f"""server {{ {listen} server_name {route["hostname"]};
{acl}
location / {{ proxy_pass http://127.0.0.1:{route["upstreamPort"]};
proxy_http_version 1.1; proxy_set_header Host $host;
proxy_set_header X-Forwarded-For $remote_addr;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_connect_timeout 5s; proxy_read_timeout 60s;
}} }}""")
        blocks.append("}")
        return "\n".join(blocks) + "\n"

    def remove_project_routes(self, projectId):
        with self.locked():
            if not re.fullmatch(r"[a-z][a-z0-9-]{0,48}", projectId):
                raise IngressError("Invalid project ID")
            current = self.state()
            candidate = [
                route for route in current["routes"] if route["projectId"] != projectId
            ]
            text = self.render(candidate, self.network_resolver())
            temporary = self.config_path.with_name("candidate-" + uuid4().hex + ".conf")
            temporary.write_text(text)
            os.chmod(temporary, 0o600)
            previous = (
                self.config_path.read_bytes() if self.config_path.exists() else None
            )
            activated = False
            try:
                self.runner(["nginx", "-t", "-c", str(temporary)])
                os.replace(temporary, self.config_path)
                activated = True
                self.runner(["systemctl", "reload", "platform-ingress"])
                with self.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if (
                        db.execute(
                            "SELECT value FROM generation WHERE id=1"
                        ).fetchone()[0]
                        != current["generation"]
                    ):
                        raise IngressError("Ingress state changed concurrently")
                    db.execute("DELETE FROM routes WHERE project=?", (projectId,))
                    db.execute("UPDATE generation SET value=value+1 WHERE id=1")
            except Exception:
                if activated:
                    if previous is not None:
                        restore = self.config_path.with_suffix(".rollback")
                        restore.write_bytes(previous)
                        os.replace(restore, self.config_path)
                        self.runner(["systemctl", "reload", "platform-ingress"])
                    else:
                        self.config_path.unlink(missing_ok=True)
                raise
            finally:
                temporary.unlink(missing_ok=True)
            return self.state()
