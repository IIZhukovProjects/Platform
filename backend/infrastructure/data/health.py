"""Engine-level health and replica roles; failover remains native to each engine."""

import json
from pathlib import Path
import ssl
import tempfile
from platform_backend.infrastructure import traced_http
from .browser import BrowserRegistry


class ClusterHealth:
    def __init__(self, admin, networks):
        self.admin = admin
        self.browser = BrowserRegistry(networks)

    def inspect(self, cluster, nodes, connection, credential, *, measurements=False):
        if cluster.kind == "postgresql":
            data_nodes = [n for n in nodes if n.memberRole == "data"]
            witnessed = any(n.memberRole == "witness" for n in nodes)
            with self.admin.postgres(connection, credential) as conn:
                conn.execute("SELECT 1")
                address = conn.execute("SELECT host(inet_server_addr())").fetchone()[0]
                replicas = (
                    conn.execute(
                        "SELECT application_name,replay_lag" + (",sync_state" if witnessed else "")
                        + " FROM pg_stat_replication WHERE state='streaming'"
                    ).fetchall()
                    if len(data_nodes) > 1
                    else []
                )
                gauges, counters = {}, {}
                if measurements:
                    try:
                        connections, transactions = conn.execute(
                            "SELECT COALESCE(sum(numbackends), 0), COALESCE(sum(xact_commit + xact_rollback), 0) "
                            "FROM pg_stat_database WHERE datname IS NOT NULL"
                        ).fetchone()
                        gauges = {"platform_postgresql_connections": int(connections)}
                        counters = {"platform_postgresql_transactions_total": int(transactions)}
                    except Exception:
                        pass
            result = {
                n.id: {
                    "healthy": True,
                    "observedRole": "primary"
                    if n.address == address or len(data_nodes) == 1
                    else "replica",
                }
                for n in data_nodes
            }
            if len(nodes) > 1:
                secrets = json.loads(credential)
                for node in nodes:
                    try:
                        if node.memberRole == "witness":
                            self._etcd(node, secrets)
                            result[node.id] = {"healthy": True, "observedRole": "witness"}
                            continue
                        ip = self.admin.policy.address(node.address, node.port + 3)
                        with traced_http.Client(timeout=5, trust_env=False) as client:
                            response = client.get(
                                f"http://{ip}:{node.port + 3}/patroni",
                                auth=("platform", secrets["patroniPassword"]),
                            )
                            response.raise_for_status()
                            state = response.json()
                        result[node.id] = {
                            "healthy": state.get("state") == "running",
                            "observedRole": state.get("role", "unknown"),
                        }
                        self._etcd(node, secrets)
                    except Exception:
                        result[node.id] = {"healthy": False, "observedRole": "unknown"}
            return {
                "healthy": len(replicas) >= max(0, len(data_nodes) - 1)
                and (not witnessed or any(row[2] in ("sync", "quorum") for row in replicas))
                and all(v["healthy"] for v in result.values()),
                "nodes": result,
                "gauges": gauges,
                "counters": counters,
            }
        if cluster.kind == "kv":
            client = self.admin.kv.client(connection, credential)
            try:
                client.ping()
                primary = client.info("replication")
                gauges = {}
                if measurements:
                    try:
                        gauges = {
                            "platform_kv_memory_bytes": client.info("memory").get("used_memory"),
                            "platform_kv_operations_per_second": client.info("stats").get("instantaneous_ops_per_sec"),
                        }
                    except Exception:
                        pass
                healthy = (
                    len(nodes) <= 1
                    or primary.get("connected_slaves", 0) >= len(nodes) - 1
                )
            finally:
                client.close()
                client.connection_pool.disconnect()
            result = {}
            for node in nodes:
                try:
                    direct = connection.model_copy(
                        update={
                            "host": node.address,
                            "port": node.port,
                            "fallbackHosts": [],
                            "sentinelHosts": [],
                        }
                    )
                    local = self.admin.kv.client(direct, credential)
                    try:
                        state = local.info("replication")
                    finally:
                        local.close()
                        local.connection_pool.disconnect()
                    role = state.get("role", "unknown")
                    ok = role == "master" or state.get("master_link_status") == "up"
                    result[node.id] = {
                        "healthy": ok,
                        "observedRole": "primary" if role == "master" else "replica",
                    }
                    if len(nodes) > 1:
                        secrets = json.loads(credential)
                        sentinel = direct.model_copy(update={"port": node.port + 1})
                        peer = self.admin.kv.client(
                            sentinel,
                            json.dumps(
                                {
                                    "user": "default",
                                    "password": secrets["sentinelPassword"],
                                }
                            ),
                        )
                        try:
                            peer.execute_command("SENTINEL", "CKQUORUM", cluster.id)
                        finally:
                            peer.close()
                            peer.connection_pool.disconnect()
                except Exception:
                    result[node.id] = {"healthy": False, "observedRole": "unknown"}
            return {
                "healthy": healthy and all(v["healthy"] for v in result.values()),
                "nodes": result,
                "gauges": gauges,
            }
        health = self.admin.garage(connection, credential, "GetClusterHealth")
        status = self.admin.garage(connection, credential, "GetClusterStatus")
        entries = status.get("nodes", [])
        result = {
            n.id: {
                "healthy": any(
                    e.get("isUp") and e.get("addr", "").split(":")[0] == n.address
                    for e in entries
                ),
                "observedRole": "storage",
            }
            for n in nodes
        }
        return {"healthy": health["status"] == "healthy", "nodes": result}

    def _etcd(self, node, secrets):
        certificates = secrets["certificates"]
        own = certificates["nodes"][node.address]
        context = ssl.create_default_context(cadata=certificates["ca"])
        with tempfile.TemporaryDirectory(prefix="platform-etcd-check-") as root:
            cert = Path(root) / "cert"
            key = Path(root) / "key"
            cert.write_text(own["cert"])
            key.write_text(own["key"])
            key.chmod(0o600)
            context.load_cert_chain(cert, key)
        address = self.admin.policy.address(node.address, node.port + 1)
        with traced_http.Client(verify=context, timeout=5, trust_env=False) as client:
            response = client.get(f"https://{address}:{node.port + 1}/health")
            response.raise_for_status()
            if str(response.json().get("health")).lower() != "true":
                raise ValueError("etcd is unhealthy")
