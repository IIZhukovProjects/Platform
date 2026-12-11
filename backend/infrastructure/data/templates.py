"""Supported engine bundles. Secrets are files; no credentials in process arguments."""

import base64
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def certificate_bundle(addresses):
    ca = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Platform data cluster")]
    )
    timestamp = datetime.now(timezone.utc)
    root = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(ca.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(timestamp - timedelta(minutes=5))
        .not_valid_after(timestamp + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key()), critical=False)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
            key_encipherment=False, data_encipherment=False, key_agreement=False,
            key_cert_sign=True, crl_sign=True, encipher_only=None, decipher_only=None), critical=True)
        .sign(ca, hashes.SHA256())
    )
    result = {"ca": root.public_bytes(serialization.Encoding.PEM).decode(), "nodes": {}}
    for address in addresses:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, address)]))
            .issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(timestamp - timedelta(minutes=5))
            .not_valid_after(timestamp + timedelta(days=825))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key()), critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                key_encipherment=True, data_encipherment=False, key_agreement=False,
                key_cert_sign=False, crl_sign=False, encipher_only=None, decipher_only=None), critical=True)
            .add_extension(
                x509.SubjectAlternativeName(
                    [
                        x509.IPAddress(ipaddress.ip_address(address)),
                        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                    ]
                ),
                critical=False,
            )
            .add_extension(
                x509.ExtendedKeyUsage(
                    [
                        x509.oid.ExtendedKeyUsageOID.SERVER_AUTH,
                        x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH,
                    ]
                ),
                critical=False,
            )
            .sign(ca, hashes.SHA256())
        )
        result["nodes"][address] = {
            "cert": cert.public_bytes(serialization.Encoding.PEM).decode(),
            "key": key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode(),
        }
    return result


class EngineBundles:
    def __init__(self, images=None):
        self.images = images or {
            "postgresql": "postgres:17-bookworm",
            "valkey": "valkey/valkey:8.1",
            "garage": "dxflrs/garage:v2.1.0",
            "etcd": "quay.io/coreos/etcd:v3.5.21",
            "haproxy": "haproxy:3.0-alpine",
        }

    def render(self, cluster, node, nodes, credential):
        if cluster.kind == "postgresql":
            return self.postgres(cluster, node, nodes, credential)
        if cluster.kind == "kv":
            return self.valkey(cluster, node, nodes, credential)
        return self.garage(cluster, node, nodes, credential)

    def base(self, node, name, image):
        return {
            "image": image,
            "container_name": "pd-" + node.instanceId + "-" + name,
            "restart": "unless-stopped",
            "cpus": node.cpu,
            "mem_limit": node.memoryBytes,
            "labels": {
                "platform.data.instance": node.instanceId,
                "platform.data.cluster": node.clusterId,
            },
            "security_opt": ["no-new-privileges:true"],
            "logging": {
                "driver": "json-file",
                "options": {"max-size": "10m", "max-file": "3"},
            },
        }

    def finish(self, services, files):
        return {"files": {"compose.json": json.dumps({"services": services}), **files}}

    def postgres(self, cluster, node, nodes, secret):
        image = self.images["postgresql"]
        service = self.base(node, "postgres", image)
        service["volumes"] = [
            "@ROOT@/data:/var/lib/postgresql/data",
            "@ROOT@/snapshots:/snapshots",
        ]
        if cluster.profile == "single":
            service["environment"] = {
                "POSTGRES_USER": "postgres",
                "POSTGRES_PASSWORD_FILE": "/config/postgres.pass",
                "POSTGRES_INITDB_ARGS": "--data-checksums",
            }
            service["volumes"].extend(
                [
                    "@ROOT@/postgres.pass:/config/postgres.pass:ro",
                    "@ROOT@/pgpass:/config/pgpass:ro",
                ]
            )
            # Physical HA backups contain the former node's listen/port/socket settings.
            # Explicit container settings keep restored single-node instances isolated and reachable.
            service["command"] = [
                "postgres",
                "-c",
                "listen_addresses=*",
                "-c",
                "port=5432",
                "-c",
                "unix_socket_directories=/var/run/postgresql",
            ]
            if node.memoryBytes < 536870912:
                service["command"] += [
                    "-c",
                    f"shared_buffers={max(16, node.memoryBytes // 4194304)}MB",
                ]
            service["ports"] = [f"{node.address}:{node.port}:5432"]
            service["healthcheck"] = {
                "test": ["CMD-SHELL", "pg_isready -U postgres"],
                "interval": "5s",
                "timeout": "3s",
                "retries": 30,
            }
            return self.finish(
                {"postgres": service},
                {
                    "postgres.pass": secret["postgresPassword"],
                    "pgpass": "*:*:*:postgres:" + secret["postgresPassword"] + "\n",
                },
            )
        data_nodes = [n for n in nodes if n.memberRole == "data"]
        witnesses = [n for n in nodes if n.memberRole == "witness"]
        if not (len(data_nodes) == 3 and not witnesses or len(data_nodes) == 2 and len(witnesses) == 1):
            raise ValueError("PostgreSQL HA requires three data members or two data members and one witness")
        if len({n.vpsId for n in nodes}) != 3 or len({n.address for n in nodes}) != 3:
            raise ValueError("PostgreSQL election members must use distinct VPS and addresses")
        cert = secret["certificates"]
        own = cert["nodes"][node.address]
        cluster_members = ",".join(
            f"n{i}=https://{n.address}:{n.port + 2}" for i, n in enumerate(nodes)
        )
        index = nodes.index(node)
        etcd = self.base(node, "etcd", self.images["etcd"])
        etcd.update(
            network_mode="host",
            cpus=node.cpu if node.memberRole == "witness" else node.cpu * 0.15,
            mem_limit=node.memoryBytes if node.memberRole == "witness" else int(node.memoryBytes * 0.25),
            volumes=[
                "@ROOT@/etcd:/etcd-data",
                "@ROOT@/ca.pem:/config/ca.pem:ro",
                "@ROOT@/node.crt:/config/node.crt:ro",
                "@ROOT@/node.key:/config/node.key:ro",
            ],
            command=[
                "/usr/local/bin/etcd",
                "--name",
                f"n{index}",
                "--data-dir",
                "/etcd-data",
                "--initial-cluster",
                cluster_members,
                "--initial-cluster-token",
                cluster.id,
                "--initial-cluster-state",
                "new",
                "--listen-client-urls",
                f"https://{node.address}:{node.port + 1}",
                "--advertise-client-urls",
                f"https://{node.address}:{node.port + 1}",
                "--listen-peer-urls",
                f"https://{node.address}:{node.port + 2}",
                "--initial-advertise-peer-urls",
                f"https://{node.address}:{node.port + 2}",
                "--client-cert-auth",
                "--trusted-ca-file",
                "/config/ca.pem",
                "--cert-file",
                "/config/node.crt",
                "--key-file",
                "/config/node.key",
                "--peer-client-cert-auth",
                "--peer-trusted-ca-file",
                "/config/ca.pem",
                "--peer-cert-file",
                "/config/node.crt",
                "--peer-key-file",
                "/config/node.key",
            ],
        )
        if node.memberRole == "witness":
            return self.finish({"etcd": etcd}, {
                "ca.pem": cert["ca"], "node.crt": own["cert"], "node.key": own["key"],
            })
        service.update(
            network_mode="host",
            cpus=node.cpu * 0.8,
            mem_limit=int(node.memoryBytes * 0.6875),
            build={"context": "@ROOT@", "dockerfile": "Dockerfile"},
            image="platform-postgres-patroni:17",
            entrypoint=["sh", "/config/entrypoint.sh"],
        )
        service["volumes"] += [
            f"@ROOT@/{name}:/config/{name}:ro"
            for name in (
                "postgres.yaml",
                "ca.pem",
                "node.crt",
                "node.key",
                "entrypoint.sh",
                "pgpass",
            )
        ]
        config = {
            "scope": cluster.id,
            "namespace": "/platform/",
            "name": node.instanceId,
            "restapi": {
                "listen": f"{node.address}:{node.port + 3}",
                "connect_address": f"{node.address}:{node.port + 3}",
                "authentication": {
                    "username": "platform",
                    "password": secret["patroniPassword"],
                },
            },
            "etcd3": {
                "hosts": [f"{n.address}:{n.port + 1}" for n in nodes],
                "protocol": "https",
                "cacert": "/config/ca.pem",
                "cert": "/config/node.crt",
                "key": "/config/node.key",
            },
            "bootstrap": {
                "dcs": {
                    **({"synchronous_mode": True, "synchronous_mode_strict": False,
                        "synchronous_node_count": 1} if witnesses else {}),
                    "ttl": 30,
                    "loop_wait": 10,
                    "retry_timeout": 10,
                    "maximum_lag_on_failover": 16777216,
                    "check_timeline": True,
                    "postgresql": {
                        "use_pg_rewind": True,
                        "parameters": {
                            "wal_level": "replica",
                            "hot_standby": "on",
                            "max_wal_senders": 10,
                            "max_replication_slots": 10,
                            "password_encryption": "scram-sha-256",
                        },
                    },
                },
                "initdb": ["data-checksums", {"encoding": "UTF8"}],
            },
            "postgresql": {
                "listen": f"{node.address}:{node.port}",
                "connect_address": f"{node.address}:{node.port}",
                "data_dir": "/var/lib/postgresql/data",
                "bin_dir": "/usr/lib/postgresql/17/bin",
                "authentication": {
                    "superuser": {
                        "username": "postgres",
                        "password": secret["postgresPassword"],
                    },
                    "replication": {
                        "username": "replicator",
                        "password": secret["replicationPassword"],
                    },
                },
                "pg_hba": [
                    "local all all trust",
                    "host all all 127.0.0.1/32 trust",
                    "host replication all 127.0.0.1/32 trust",
                    "host replication replicator 10.77.0.0/16 scram-sha-256",
                    "host replication postgres 10.77.0.0/16 scram-sha-256",
                    "host all all 10.77.0.0/16 scram-sha-256",
                ],
                "parameters": {
                    "unix_socket_directories": "/tmp",
                    **(
                        {
                            "shared_buffers": f"{max(16, int(node.memoryBytes * 0.6875) // 4194304)}MB"
                        }
                        if node.memoryBytes < 536870912
                        else {}
                    ),
                },
            },
            "watchdog": {"mode": "automatic"},
        }
        auth = base64.b64encode(
            ("platform:" + secret["patroniPassword"]).encode()
        ).decode()
        proxy = self.base(node, "proxy", self.images["haproxy"])
        proxy.update(
            user="999:999",
            network_mode="host",
            cpus=node.cpu * 0.05,
            mem_limit=int(node.memoryBytes * 0.0625),
            volumes=["@ROOT@/haproxy.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro"],
        )
        proxycfg = (
            f"global\n  maxconn 1000\ndefaults\n  mode tcp\n  timeout connect 5s\n  timeout client 1m\n  timeout server 1m\nfrontend pg\n  bind {node.address}:{node.port + 10}\n  default_backend primary\nbackend primary\n  option httpchk\n  http-check send meth GET uri /primary ver HTTP/1.1 hdr Host patroni hdr Authorization Basic\\ {auth}\n  http-check expect status 200\n"
            + "".join(
                f"  server n{i} {n.address}:{n.port} check port {n.port + 3} inter 2s fall 3 rise 2\n"
                for i, n in enumerate(data_nodes)
            )
        )
        dockerfile = f"FROM {image}\nRUN apt-get update && apt-get install -y --no-install-recommends python3-venv && rm -rf /var/lib/apt/lists/* && python3 -m venv /opt/patroni && /opt/patroni/bin/pip install 'patroni[etcd3]==4.0.6' 'psycopg[binary]==3.2.10'\n"
        entrypoint = "#!/bin/sh\nset -e\nmkdir -p /var/lib/postgresql/data /snapshots\nchown postgres:postgres /var/lib/postgresql/data /snapshots\nexec gosu postgres /opt/patroni/bin/patroni /config/postgres.yaml\n"
        return self.finish(
            {"postgres": service, "etcd": etcd, "proxy": proxy},
            {
                "pgpass": "*:*:*:postgres:" + secret["postgresPassword"] + "\n",
                "postgres.yaml": yaml.safe_dump(config),
                "ca.pem": cert["ca"],
                "node.crt": own["cert"],
                "node.key": own["key"],
                "Dockerfile": dockerfile,
                "entrypoint.sh": entrypoint,
                "haproxy.cfg": proxycfg,
            },
        )

    def valkey(self, cluster, node, nodes, secret):
        service = self.base(node, "valkey", self.images["valkey"])
        service.update(
            network_mode="host",
            volumes=[
                "@ROOT@/data:/data",
                "@ROOT@/snapshots:/snapshots",
                "@ROOT@/valkey.conf:/config/valkey.conf:ro",
                "@ROOT@/admin.env:/config/admin.env:ro",
            ],
            command=["valkey-server", "/config/valkey.conf"],
        )
        config = f"bind {node.address} 127.0.0.1\nport {node.port}\nprotected-mode yes\ndir /data\nappendonly yes\nappendfsync everysec\nmaxmemory {int(node.memoryBytes * 0.45)}\nmaxmemory-policy noeviction\naclfile /data/users.acl\nmasterauth {secret['redisPassword']}\nreplica-announce-ip {node.address}\nreplica-announce-port {node.port}\n"
        if nodes.index(node) > 0:
            config += f"replicaof {nodes[0].address} {nodes[0].port}\n"
        files = {
            "users.acl": "user default on >"
            + secret["redisPassword"]
            + " ~* &* +@all\n",
            "valkey.conf": config,
            "admin.env": "REDISCLI_AUTH='" + secret["redisPassword"] + "'\n",
        }
        services = {"valkey": service}
        if cluster.profile == "ha":
            sentinel = self.base(node, "sentinel", self.images["valkey"])
            service["cpus"] = node.cpu * 0.9
            service["mem_limit"] = node.memoryBytes - 67108864
            sentinel.update(
                network_mode="host",
                cpus=node.cpu * 0.1,
                mem_limit=67108864,
                volumes=["@ROOT@/sentinel:/sentinel"],
                command=["valkey-server", "/sentinel/sentinel.conf", "--sentinel"],
            )
            cfg = f"bind {node.address} 127.0.0.1\nport {node.port + 1}\nsentinel announce-ip {node.address}\nsentinel announce-port {node.port + 1}\nsentinel monitor {cluster.id} {nodes[0].address} {nodes[0].port} 2\nsentinel auth-pass {cluster.id} {secret['redisPassword']}\nsentinel down-after-milliseconds {cluster.id} 5000\nsentinel failover-timeout {cluster.id} 60000\nsentinel parallel-syncs {cluster.id} 1\nrequirepass {secret['sentinelPassword']}\nuser discover on >{secret['discoveryPassword']} +ping +sentinel|get-master-addr-by-name +sentinel|masters +sentinel|replicas +client|getname +client|setname\n"
            files["sentinel.conf"] = cfg
            services["sentinel"] = sentinel
        return self.finish(services, files)

    def garage(self, cluster, node, nodes, secret):
        service = self.base(node, "garage", self.images["garage"])
        service.update(
            user="999:999",
            network_mode="host",
            volumes=[
                "@ROOT@/data:/var/lib/garage",
                "@ROOT@/garage.toml:/etc/garage.toml:ro",
            ],
        )
        quote = json.dumps
        cfg = f"metadata_dir = '/var/lib/garage/meta'\ndata_dir = '/var/lib/garage/data'\ndb_engine = 'lmdb'\nreplication_factor = {len(nodes)}\nrpc_bind_addr = '{node.address}:{node.port + 1}'\nrpc_public_addr = '{node.address}:{node.port + 1}'\nrpc_secret = {quote(secret['rpcSecret'])}\n[s3_api]\ns3_region = 'garage'\napi_bind_addr = '{node.address}:{node.port}'\n[admin]\napi_bind_addr = '{node.address}:{node.port + 3}'\nadmin_token = {quote(secret['adminToken'])}\n"
        services = {"garage": service}
        files = {"garage.toml": cfg}
        if len(nodes) > 1:
            proxy = self.base(node, "s3-proxy", self.images["haproxy"])
            service["cpus"] = node.cpu * 0.9
            service["mem_limit"] = node.memoryBytes - 67108864
            proxy.update(
                user="999:999",
                network_mode="host",
                cpus=node.cpu * 0.1,
                mem_limit=67108864,
                volumes=["@ROOT@/s3-proxy.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro"],
            )
            config = (
                f"global\n  maxconn 1000\ndefaults\n  mode http\n  timeout connect 5s\n  timeout client 1h\n  timeout server 1h\nfrontend s3\n  bind {node.address}:{node.port + 10}\n  default_backend garage\nbackend garage\n  balance roundrobin\n  option httpchk GET /health\n  http-check expect status 200\n"
                + "".join(
                    f"  server n{i} {n.address}:{n.port} check port {n.port + 3} inter 2s fall 3 rise 2\n"
                    for i, n in enumerate(nodes)
                )
            )
            files["s3-proxy.cfg"] = config
            services["s3-proxy"] = proxy
        return self.finish(services, files)
