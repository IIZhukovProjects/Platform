"""Public TLS edge and the private registry/build engine for a Platform installation."""

import base64
import json

from .client import ClientError
from .installation import CONTROL_PORT, UI_PORT

CERTBOT = "certbot/certbot:v5.8.0"
NGINX = "nginx:stable-alpine"


def firewall(installation, address):
    node = installation.nodes[address]
    name = installation.id
    script = f"""#!/bin/sh
set -eu
iptables -w -C INPUT -d {address} -p tcp --dport {CONTROL_PORT} -j DROP 2>/dev/null ||
  iptables -w -I INPUT 1 -d {address} -p tcp --dport {CONTROL_PORT} -j DROP
ip6tables -w -C INPUT -p tcp --dport {CONTROL_PORT} -j DROP 2>/dev/null ||
  ip6tables -w -I INPUT 1 -p tcp --dport {CONTROL_PORT} -j DROP
"""
    path = installation.root + "/firewall"
    unit = name + "-firewall.service"
    node.put(script.encode(), path, 0o700)
    node.put(
        f"""[Unit]
Description=Platform control API firewall
Before=docker.service
After=network-pre.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={path}

[Install]
WantedBy=multi-user.target
""".encode(),
        "/etc/systemd/system/" + unit,
        0o644,
    )
    node.command("systemctl", "daemon-reload")
    try:
        node.command("systemctl", "is-active", "--quiet", unit)
    except ClientError:
        node.command("systemctl", "enable", "--now", unit)


def configure_builder(installation, registry, password, wheels):
    topology, root = installation.topology, installation.root
    node = installation.nodes[installation.builder]
    builder_node = installation.nodes[installation.build_worker]
    address, port = registry.split(":")
    print("Configuring the private build engine and registry", flush=True)
    certs, client, socket = (
        root + "/" + item for item in ("registry", "registry-client", "builder")
    )
    node.command("install", "-d", "-m", "0700", certs, client, socket, root + "/wheels")
    node.command(
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "3650",
        "-subj",
        "/CN=" + address,
        "-addext",
        "subjectAltName=IP:" + address,
        "-keyout",
        certs + "/tls.key",
        "-out",
        certs + "/tls.crt",
    )
    credential = "platform"
    node.put(
        node.command(
            "htpasswd", "-niB", credential, stdin=(password + "\n").encode()
        ).encode(),
        certs + "/htpasswd",
    )
    public = node.read(certs + "/tls.crt")
    for host in topology.hosts:
        remote = installation.nodes[host]
        docker_certs = "/etc/docker/certs.d/" + registry
        remote.command("install", "-d", "-m", "0755", docker_certs)
        remote.put(public, docker_certs + "/ca.crt", 0o644)
    for host in topology.worker_targets:
        remote = installation.nodes[host]
        remote.command("install", "-d", "-m", "0700", client)
        remote.put(
            json.dumps({"username": credential, "password": password}).encode(),
            client + "/pull.json",
        )
    builder_node.command("install", "-d", "-m", "0700", certs, root + "/wheels")
    if builder_node is not node:
        builder_node.put(public, certs + "/tls.crt", 0o644)
    builder_node.put(
        json.dumps(
            {
                "auths": {
                    registry: {
                        "auth": base64.b64encode(
                            f"{credential}:{password}".encode()
                        ).decode()
                    }
                }
            }
        ).encode(),
        client + "/config.json",
    )
    if wheels:
        if not (wheels / "SHA256SUMS").is_file() or not list(
            wheels.glob("platform_codegen-*.whl")
        ):
            raise ClientError("Provide release wheels and their SHA256SUMS")
        for path in [wheels / "SHA256SUMS", *wheels.glob("platform_codegen-*.whl")]:
            builder_node.put(path, root + "/wheels/" + path.name, 0o644)
    node.command(
        "docker",
        "run",
        "-d",
        "--restart",
        "unless-stopped",
        "--name",
        installation.id + "-registry",
        "--network",
        "host",
        "-v",
        certs + ":/registry:ro",
        "-v",
        installation.id + "-blobs:/var/lib/registry",
        "-e",
        f"REGISTRY_HTTP_ADDR={address}:{port}",
        "-e",
        "REGISTRY_HTTP_TLS_CERTIFICATE=/registry/tls.crt",
        "-e",
        "REGISTRY_HTTP_TLS_KEY=/registry/tls.key",
        "-e",
        "REGISTRY_AUTH=htpasswd",
        "-e",
        "REGISTRY_AUTH_HTPASSWD_REALM=Platform",
        "-e",
        "REGISTRY_AUTH_HTPASSWD_PATH=/registry/htpasswd",
        "-e",
        "REGISTRY_HTTP_DEBUG_ADDR=127.0.0.1:5001",
        "-e",
        "OTEL_TRACES_EXPORTER=none",
        "registry:3",
    )
    builder = installation.release_dir + "/deploy/installation/builder.sh"
    builder_node.command("sh", builder, root, registry)


def edge_config(topology, upstreams, tls=False):
    challenge = "location ^~ /.well-known/acme-challenge/ { root /acme; }"
    content = f"""
worker_processes 1;
events {{ worker_connections 1024; }}
http {{
    server_tokens off;
    log_format request_without_query '$remote_addr $request_method $uri $status';
    access_log /dev/stdout request_without_query;
    map $http_upgrade $connection_upgrade {{ default upgrade; '' close; }}
    upstream platform {{
        least_conn;
        {" ".join(f"server {value}:{UI_PORT} max_fails=1 fail_timeout=5s;" for value in upstreams)}
    }}
    server {{
        listen {topology.edge}:80 default_server;
        {challenge}
        location / {{ return 308 {topology.url}$request_uri; }}
    }}
"""
    if tls:
        content += f"""
    server {{
        listen {topology.edge}:443 ssl default_server;
        server_name {topology.domain or topology.edge};
        ssl_certificate /certs/live/platform/fullchain.pem;
        ssl_certificate_key /certs/live/platform/privkey.pem;
        ssl_protocols TLSv1.2 TLSv1.3;
        location / {{
            proxy_pass http://platform;
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $connection_upgrade;
            proxy_connect_timeout 2s;
            proxy_read_timeout 3600s;
            proxy_next_upstream error timeout http_502 http_503 http_504;
            proxy_buffering off;
        }}
    }}
"""
    return content + "}\n"


def configure_edge(installation, hosts):
    topology = installation.topology
    remote = installation.nodes[topology.edge]
    root = installation.root + "/ingress"
    name = installation.id + "-edge"
    remote.command("install", "-d", "-m", "0700", root, root + "/certs")
    remote.command("install", "-d", "-m", "0755", root + "/acme")
    config = root + "/nginx.conf"
    upstreams = [hosts[address]["mesh"] for address in topology.replicas]
    remote.put(edge_config(topology, upstreams).encode(), config, 0o644)
    remote.command(
        "docker",
        "run",
        "-d",
        "--restart",
        "unless-stopped",
        "--name",
        name,
        "--network",
        "host",
        "-v",
        root + ":/edge:ro",
        "-v",
        root + "/certs:/certs:ro",
        "-v",
        root + "/acme:/acme:ro",
        NGINX,
        "nginx",
        "-c",
        "/edge/nginx.conf",
        "-g",
        "daemon off;",
    )
    certbot = [
        "docker",
        "run",
        "--rm",
        "--network",
        "host",
        "-v",
        root + "/certs:/etc/letsencrypt",
        "-v",
        root + "/acme:/acme",
        CERTBOT,
    ]
    requested = (
        ["-d", topology.domain]
        if topology.domain
        else ["--preferred-profile", "shortlived", "--ip-address", topology.edge]
    )
    print("Requesting HTTPS certificate for " + topology.url, flush=True)
    remote.command(
        *certbot,
        "certonly",
        "--non-interactive",
        "--agree-tos",
        "--register-unsafely-without-email",
        "--cert-name",
        "platform",
        "--webroot",
        "-w",
        "/acme",
        *requested,
    )
    remote.put(edge_config(topology, upstreams, tls=True).encode(), config, 0o644)
    remote.command("docker", "exec", name, "nginx", "-c", "/edge/nginx.conf", "-t")
    remote.command("docker", "kill", "-s", "HUP", name)
    import shlex

    renewal = shlex.join([*certbot, "renew", "--quiet"])
    unit = name + "-renew"
    remote.put(
        f"""[Unit]
Description=Renew Platform public HTTPS

[Service]
Type=oneshot
ExecStart={renewal}
ExecStartPost=/usr/bin/docker kill -s HUP {name}
""".encode(),
        "/etc/systemd/system/" + unit + ".service",
        0o644,
    )
    remote.put(
        b"""[Unit]
Description=Renew Platform public HTTPS twice daily

[Timer]
OnCalendar=*-*-* 03,15:00:00
RandomizedDelaySec=1800
Persistent=true

[Install]
WantedBy=timers.target
""",
        "/etc/systemd/system/" + unit + ".timer",
        0o644,
    )
    remote.command("systemctl", "daemon-reload")
    remote.command("systemctl", "enable", "--now", unit + ".timer")


def configure_mesh_api(installation, hosts):
    """Expose a stable private endpoint to workload credential refresh clients."""
    hub = installation.hub
    root = installation.root + "/mesh-api"
    address = hosts[installation.topology.hub]["mesh"]
    upstreams = [
        f"server {hosts[value]['mesh']}:{CONTROL_PORT} max_fails=1 fail_timeout=5s;"
        for value in installation.topology.replicas
    ]
    config = f"""
worker_processes 1;
events {{ worker_connections 1024; }}
http {{
    access_log off;
    upstream platform {{ {" ".join(upstreams)} }}
    server {{
        listen {address}:{CONTROL_PORT};
        location / {{
            proxy_pass http://platform;
            proxy_http_version 1.1;
            proxy_next_upstream error timeout http_502 http_503 http_504;
        }}
    }}
}}
"""
    hub.command("install", "-d", "-m", "0700", root)
    hub.put(config.encode(), root + "/nginx.conf", 0o644)
    hub.command(
        "docker",
        "run",
        "-d",
        "--restart",
        "unless-stopped",
        "--name",
        installation.id + "-mesh-api",
        "--network",
        "host",
        "-v",
        root + ":/mesh-api:ro",
        NGINX,
        "nginx",
        "-c",
        "/mesh-api/nginx.conf",
        "-g",
        "daemon off;",
    )
