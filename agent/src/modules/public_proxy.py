"""Dedicated Docker nginx, validated activation, rollback and ACME webroot.

The private ingress configuration and process are never read or modified here.
"""

import hashlib
import json
import os
import time
from html import escape
from pathlib import Path

from ..tasks.proxy.models import Configuration, Route

NGINX_IMAGE = "nginx:1.30.4-alpine"
CERTBOT_IMAGE = "certbot/certbot:v5.8.0"


class PublicProxyError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def certificate_name(hostname):
    return "edge-" + hashlib.sha256(hostname.encode()).hexdigest()[:32]


def unavailable_page(spec):
    title = escape(spec.unavailablePage.title)
    message = escape(spec.unavailablePage.message)
    return f"""<!doctype html>
<html lang="ru">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{title}</title>
<style>
:root {{ color-scheme: light dark; font-family: system-ui, sans-serif; color: #172535; background: #f4f7fb; }}
body {{ margin: 0; padding: 28px; min-height: 100dvh; box-sizing: border-box; display: grid; place-items: center; }}
main {{ max-width: 40rem; }}
h1 {{ font-size: clamp(2rem, 6vw, 3.6rem); line-height: 1.08; margin: .3em 0; }}
p {{ line-height: 1.6; color: #47566b; white-space: pre-wrap; overflow-wrap: anywhere; }}
strong {{ color: #345bbb; font-size: .9rem; }}
a {{ display: inline-block; color: #244caa; margin-top: 1em; }}
@media (prefers-color-scheme: dark) {{
  :root {{ color: #eef4ff; background: #171e2a; }}
  p {{ color: #b7c4d7; }}
  strong, a {{ color: #a6baff; }}
}}
</style>
<main>
<strong>HTTP 502</strong>
<h1>{title}</h1>
<p>{message}</p>
<a href="/">Попробовать снова</a>
</main>
</html>
"""


def page_filename(html):
    return "platform-unavailable-" + hashlib.sha256(html.encode()).hexdigest() + ".html"


def render(spec, digest):
    fallback = "/" + page_filename(unavailable_page(spec))
    lines = [
        "user nginx;",
        "worker_processes auto;",
        "pid /tmp/nginx.pid;",
        "error_log /dev/stderr warn;",
        "events { worker_connections 2048; }",
        "http {",
        "server_names_hash_bucket_size 512;",
        "server_names_hash_max_size 4096;",
        "client_body_temp_path /tmp/client_temp; proxy_temp_path /tmp/proxy_temp; fastcgi_temp_path /tmp/fastcgi_temp; uwsgi_temp_path /tmp/uwsgi_temp; scgi_temp_path /tmp/scgi_temp;",
        "log_format edge '$remote_addr $host $request_method $uri $status $request_time $upstream_addr';",
        "access_log /dev/stdout edge;",
        "server_tokens off;",
        "map $http_upgrade $connection_upgrade { default upgrade; '' ''; }",
        f'server {{ listen 127.0.0.1:18081; access_log off; location = /status {{ stub_status; }} location / {{ return 200 "{digest}"; }} }}',
        "server { listen 80 default_server; server_name _; return 444; }",
        "server { listen 443 ssl default_server; ssl_reject_handshake on; }",
    ]
    lines.append(
        "server { listen 18880; server_name _; location ^~ /.well-known/acme-challenge/ { root /acme; } location / { return 404; } }"
    )
    for backend in spec.backends:
        if not backend.endpoints:
            continue
        lines.append("upstream u_" + backend.id + " {")
        if backend.algorithm == "least_conn":
            lines.append("least_conn;")
        for endpoint in backend.endpoints:
            lines.append(
                f"server {endpoint.ip}:{endpoint.port} weight={endpoint.weight} max_fails=2 fail_timeout=10s{' backup' if endpoint.backup else ''};"
            )
        lines.extend(["keepalive 32;", "}"])
    by_domain = {}
    backends = {b.id: b for b in spec.backends}
    for route in spec.routes:
        by_domain.setdefault(route.hostname, []).append(route)
    for hostname, routes in sorted(by_domain.items()):
        tls = routes[0].tls == "automatic"
        available = hostname in spec.certificates
        lines.append(f"server {{ listen 80; server_name {hostname};")
        if spec.meshAddress == spec.challengeLeader:
            lines.append("location ^~ /.well-known/acme-challenge/ { root /acme; }")
        else:
            lines.append(
                f"location ^~ /.well-known/acme-challenge/ {{ proxy_pass http://{spec.challengeLeader}:18880; proxy_set_header Host $host; }}"
            )
        if tls:
            lines.append(
                "location / { return 308 https://$host$request_uri; }"
                if available
                else "location / { return 503; }"
            )
            lines.append("}")
            if not available:
                continue
            name = certificate_name(hostname)
            lines.extend(
                [
                    f"server {{ listen 443 ssl; server_name {hostname};",
                    f"ssl_certificate /certs/{digest}/{name}.crt; ssl_certificate_key /certs/{digest}/{name}.key;",
                    "ssl_protocols TLSv1.2 TLSv1.3;",
                ]
            )
        for route in sorted(routes, key=lambda r: r.pathPrefix, reverse=True):
            if not backends[route.backendPoolId].endpoints:
                directives = ["return 503;"]
            else:
                directives = [
                    f"proxy_pass http://u_{route.backendPoolId}{'/' if route.stripPrefix else ''};",
                    "proxy_http_version 1.1; proxy_set_header Host $host;",
                    "proxy_set_header X-Forwarded-For $remote_addr; proxy_set_header X-Forwarded-Proto $scheme;",
                    "proxy_set_header Forwarded ''; proxy_set_header X-Real-IP $remote_addr; proxy_set_header X-Forwarded-Host $host; proxy_set_header X-Forwarded-Port $server_port;",
                    "proxy_set_header Upgrade $http_upgrade; proxy_set_header Connection $connection_upgrade;",
                    f"proxy_connect_timeout {min(3, route.upstreamTimeoutSeconds or 3)}s; proxy_read_timeout {route.upstreamTimeoutSeconds or 60}s; proxy_next_upstream error timeout http_502 http_503 http_504"
                    + (" non_idempotent" if route.retryNonIdempotent else "")
                    + ";",
                    "proxy_next_upstream_tries 2;",
                ]
                if route.allowedMethods is not None:
                    directives.insert(
                        0,
                        "limit_except "
                        + " ".join(route.allowedMethods)
                        + " { deny all; }",
                    )
                if route.maxBodyBytes is not None:
                    directives.insert(
                        0, "client_max_body_size " + str(route.maxBodyBytes) + ";"
                    )
                if route.upstreamTimeoutSeconds is not None:
                    directives.insert(
                        0, f"proxy_send_timeout {route.upstreamTimeoutSeconds}s;"
                    )
                if route.pathPrefix == "/":
                    lines.extend(
                        [
                            "location = / {",
                            "proxy_intercept_errors on;",
                            f"error_page 502 =502 {fallback};",
                            *directives,
                            "}",
                            f"location = {fallback} {{",
                            "internal;",
                            "root /etc/nginx;",
                            "default_type text/html; charset utf-8;",
                            "add_header Cache-Control 'no-store' always;",
                            "add_header Content-Security-Policy \"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'\" always;",
                            "}",
                        ]
                    )
            lines.extend([f"location ^~ {route.pathPrefix} {{", *directives, "}"])
        lines.append("}")
    lines.append("}")
    return "\n".join(lines) + "\n"


class PublicProxy:
    def __init__(self, runtime, root):
        self.runtime = runtime
        self.root = Path(root) / "public-proxy"
        self.root.mkdir(exist_ok=True, mode=0o700)
        self.config = self.root / "config"
        self.certs = self.root / "certs"
        self.webroot = self.root / "acme"
        for directory in (self.config, self.certs, self.webroot):
            directory.mkdir(exist_ok=True, mode=0o755)
            os.chmod(directory, 0o755)
        self.marker = self.root / "applied.json"

    def run(self, *args, **kw):
        return self.runtime.run(list(args), **kw)

    def name(self, pool_id):
        return "platform-public-" + pool_id

    def mounts(self, certificate_dir=None):
        return [
            "--mount",
            f"type=bind,src={self.config},dst=/etc/nginx,readonly",
            "--mount",
            f"type=bind,src={certificate_dir or self.certs},dst=/certs,readonly",
            "--mount",
            f"type=bind,src={self.webroot},dst=/acme,readonly",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",
        ]

    def current(self):
        return json.loads(self.marker.read_text()) if self.marker.exists() else None

    def apply(self, payload):
        spec = Configuration.model_validate(payload).validate_network(
            self.runtime.settings.wg_network
        )
        if (
            self.runtime.settings.private_ip
            and spec.meshAddress != self.runtime.settings.private_ip
        ):
            raise ValueError("Wrong agent mesh address")
        old = self.current()
        if old and old["revision"] > spec.revision:
            raise ValueError("Stale proxy configuration")
        name = self.name(spec.poolId)
        if not spec.enabled:
            if (
                self.run(
                    "docker",
                    "ps",
                    "-a",
                    "--filter",
                    "name=^" + name + "$",
                    "--format",
                    "{{.Names}}",
                )
                .decode()
                .strip()
            ):
                self.run("docker", "rm", "--force", name)
            self.runtime.write(
                self.marker, json.dumps({"revision": spec.revision, "disabled": True})
            )
            return {"revision": spec.revision, "disabled": True}
        digest = hashlib.sha256(
            ("status-v2:" + json.dumps(spec.model_dump(), sort_keys=True)).encode()
        ).hexdigest()
        html = unavailable_page(spec)
        page = self.config / page_filename(html)
        self.runtime.write(page, html)
        os.chmod(page, 0o644)
        candidate = render(spec, digest)
        previous = (
            (self.config / "nginx.conf").read_text()
            if (self.config / "nginx.conf").exists()
            else None
        )
        version_certs = self.certs / digest
        version_certs.mkdir(exist_ok=True, mode=0o755)
        for hostname, certificate in spec.certificates.items():
            stem = certificate_name(hostname)
            self.runtime.write(version_certs / (stem + ".crt"), certificate.fullchain)
            self.runtime.write(version_certs / (stem + ".key"), certificate.privateKey)
        self.runtime.write(self.config / "candidate.conf", candidate)
        try:
            self.run(
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--read-only",
                *self.mounts(),
                "--entrypoint",
                "nginx",
                NGINX_IMAGE,
                "-t",
                "-c",
                "/etc/nginx/candidate.conf",
            )
        except RuntimeError:
            raise PublicProxyError("PUBLIC_PROXY_CONFIG_INVALID") from None
        self.runtime.write(self.config / "nginx.conf", candidate)
        started = False
        try:
            try:
                inspect = json.loads(self.run("docker", "inspect", name))[0]
            except RuntimeError:
                inspect = None
            binding = {
                "address": spec.bindAddress,
                "httpPort": spec.httpPort,
                "mesh": spec.meshAddress,
                "leader": True,
            }
            if inspect and old and old.get("binding") != binding:
                raise ValueError("Remove the node before changing its listener address")
            if not inspect:
                ports = [
                    "-p",
                    f"{spec.bindAddress}:{spec.httpPort}:80",
                    "-p",
                    f"{spec.bindAddress}:443:443",
                ]
                if binding["leader"]:
                    ports += ["-p", f"{spec.meshAddress}:18880:18880"]
                self.run(
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    name,
                    "--restart",
                    "unless-stopped",
                    "--read-only",
                    "--cap-drop",
                    "ALL",
                    "--cap-add",
                    "NET_BIND_SERVICE",
                    "--cap-add",
                    "SETUID",
                    "--cap-add",
                    "SETGID",
                    "--cap-add",
                    "CHOWN",
                    "--security-opt",
                    "no-new-privileges:true",
                    "--label",
                    "platform.public-proxy=" + spec.poolId,
                    *ports,
                    *self.mounts(),
                    "--entrypoint",
                    "nginx",
                    NGINX_IMAGE,
                    "-c",
                    "/etc/nginx/nginx.conf",
                    "-g",
                    "daemon off;",
                )
                started = True
            else:
                if (
                    inspect.get("Config", {})
                    .get("Labels", {})
                    .get("platform.public-proxy")
                    != spec.poolId
                ):
                    raise ValueError("Container does not belong to this proxy pool")
                if not inspect.get("State", {}).get("Running"):
                    self.run("docker", "start", name)
                self.run(
                    "docker",
                    "exec",
                    name,
                    "nginx",
                    "-s",
                    "reload",
                    "-c",
                    "/etc/nginx/nginx.conf",
                )
            self.wait_version(name, digest)
        except Exception:
            if previous is not None:
                self.runtime.write(self.config / "nginx.conf", previous)
                try:
                    self.run(
                        "docker",
                        "exec",
                        name,
                        "nginx",
                        "-s",
                        "reload",
                        "-c",
                        "/etc/nginx/nginx.conf",
                    )
                except RuntimeError:
                    pass
            elif started:
                self.run("docker", "rm", "--force", name)
            raise
        self.runtime.write(
            self.marker,
            json.dumps(
                {"revision": spec.revision, "digest": digest, "binding": binding}
            ),
        )
        return {
            "revision": spec.revision,
            "digest": digest,
            "ready": True,
            "certificates": [
                {
                    "hostname": h,
                    "status": "ready" if h in spec.certificates else "pending",
                }
                for h in sorted(
                    {r.hostname for r in spec.routes if r.tls == "automatic"}
                )
            ],
        }

    def wait_version(self, name, digest):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                if (
                    self.run(
                        "docker",
                        "exec",
                        name,
                        "wget",
                        "-qO-",
                        "http://127.0.0.1:18081/",
                        timeout=3,
                    )
                    .decode()
                    .strip()
                    == digest
                ):
                    return
            except RuntimeError:
                pass
            time.sleep(0.2)
        raise RuntimeError("Nginx did not activate the requested configuration")

    def counters(self, pool_id):
        sample = (
            self.run(
                "docker",
                "exec",
                self.name(pool_id),
                "wget",
                "-qO-",
                "http://127.0.0.1:18081/status",
                timeout=3,
            )
            .decode()
            .splitlines()
        )
        if len(sample) != 4 or not sample[0].startswith("Active connections:"):
            raise ValueError("Invalid proxy status counters")
        return {
            "activeConnections": int(sample[0].split()[-1]),
            "requests": int(sample[2].split()[2]),
        }

    def certificate(self, payload):
        current = self.current()
        if (
            not current
            or current.get("disabled")
            or current["revision"] != payload["revision"]
        ):
            raise ValueError("Public proxy must be active at the requested revision")
        hostname = Route.hostname_valid(payload["hostname"])
        email = payload["email"]
        if (
            not isinstance(email, str)
            or not email
            or email.startswith("-")
            or len(email) > 254
        ):
            raise ValueError("Invalid ACME contact")
        name = certificate_name(hostname)
        config = self.root / "letsencrypt"
        config.mkdir(exist_ok=True, mode=0o700)
        self.run(
            "docker",
            "run",
            "--rm",
            "--mount",
            f"type=bind,src={self.webroot},dst=/var/www/acme",
            "--mount",
            f"type=bind,src={config},dst=/etc/letsencrypt",
            CERTBOT_IMAGE,
            "certonly",
            "--webroot",
            "--webroot-path",
            "/var/www/acme",
            "--config-dir",
            "/etc/letsencrypt",
            "--work-dir",
            "/tmp/work",
            "--logs-dir",
            "/tmp/logs",
            "--cert-name",
            name,
            "--keep-until-expiring",
            "--non-interactive",
            "--agree-tos",
            "--email",
            email,
            "-d",
            hostname,
            timeout=240,
        )
        base = config / "live" / name
        return {
            "hostname": hostname,
            "fullchain": (base / "fullchain.pem").read_text(),
            "privateKey": (base / "privkey.pem").read_text(),
        }
