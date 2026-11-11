"""Validate all supported profiles without starting or touching a VPS."""

import json
import tomllib
from datetime import UTC, datetime

import pytest
import yaml
from platform_backend.infrastructure.data.templates import (
    EngineBundles,
    certificate_bundle,
)
from platform_backend.modules.data.models import Cluster, NodeAssignment


@pytest.mark.parametrize(
    "kind,engine,profile",
    [
        ("postgresql", "postgresql", "single"),
        ("postgresql", "postgresql", "ha"),
        ("kv", "valkey", "single"),
        ("kv", "valkey", "ha"),
        ("s3", "garage", "single"),
        ("s3", "garage", "replicated"),
    ],
)
def test_engine_recipe_paths_secrets_and_topology(kind, engine, profile):
    stamp = datetime.now(UTC)
    cluster = Cluster(
        id="cluster",
        revision=1,
        createdAt=stamp,
        updatedAt=stamp,
        name="Cluster",
        kind=kind,
        engine=engine,
        profile=profile,
        management="managed",
        phase="draft",
    )
    count = 1 if profile == "single" else 3
    nodes = [
        NodeAssignment(
            id="node" + str(i),
            revision=1,
            createdAt=stamp,
            updatedAt=stamp,
            clusterId=cluster.id,
            vpsId="vps" + str(i),
            address="10.77.0." + str(i + 2),
            instanceId="cluster-" + str(i),
            zone="zone" + str(i),
            port=28000,
            cpu=2,
            memoryBytes=2 * 1024**3,
            diskBytes=10 * 1024**3,
        )
        for i in range(count)
    ]
    secret = {
        k: "a" * 64
        for k in (
            "postgresPassword",
            "replicationPassword",
            "patroniPassword",
            "redisPassword",
            "sentinelPassword",
            "discoveryPassword",
            "rpcSecret",
            "adminToken",
        )
    }
    if kind == "postgresql" and profile == "ha":
        secret["certificates"] = certificate_bundle([n.address for n in nodes])
    for node in nodes:
        files = EngineBundles().render(cluster, node, nodes, secret)["files"]
        compose = json.loads(files["compose.json"])
        assert secret["postgresPassword"] not in files["compose.json"]
        assert all(
            service["restart"] == "unless-stopped"
            for service in compose["services"].values()
        )
        assert all(
            "docker.sock" not in volume
            for service in compose["services"].values()
            for volume in service.get("volumes", [])
        )
        if kind == "postgresql" and profile == "ha":
            config = yaml.safe_load(files["postgres.yaml"])
            assert config["etcd3"]["protocol"] == "https"
            assert len(config["etcd3"]["hosts"]) == 3
            assert "0.0.0.0" not in files["postgres.yaml"]
            assert (
                "host replication postgres 10.77.0.0/16 scram-sha-256"
                in config["postgresql"]["pg_hba"]
            )
        if kind == "kv":
            assert (
                "appendfsync everysec" in files["valkey.conf"]
                and "noeviction" in files["valkey.conf"]
            )
            assert "aclfile /data/users.acl" in files["valkey.conf"]
            if profile == "ha":
                assert "sentinel" in compose["services"]
        if kind == "s3":
            assert tomllib.loads(files["garage.toml"])["replication_factor"] == count


def test_small_postgres_buffers_follow_container_memory():
    stamp = datetime.now(UTC)
    cluster = Cluster(
        id="small",
        revision=1,
        createdAt=stamp,
        updatedAt=stamp,
        name="Small",
        kind="postgresql",
        engine="postgresql",
        profile="single",
        management="managed",
        phase="draft",
    )
    node = NodeAssignment(
        id="node",
        revision=1,
        createdAt=stamp,
        updatedAt=stamp,
        clusterId=cluster.id,
        vpsId="vps",
        address="10.77.0.3",
        instanceId="small-0",
        zone="zone",
        port=28000,
        cpu=0.25,
        memoryBytes=192 * 1024**2,
        diskBytes=1024**3,
    )
    files = EngineBundles().render(
        cluster, node, [node], {"postgresPassword": "a" * 64}
    )["files"]
    service = json.loads(files["compose.json"])["services"]["postgres"]
    assert service["command"][0] == "postgres"
    assert "shared_buffers=48MB" in service["command"]
    assert "listen_addresses=*" in service["command"]
    assert "port=5432" in service["command"]
    assert "unix_socket_directories=/var/run/postgresql" in service["command"]
    assert service["mem_limit"] == 192 * 1024**2


def test_garage_unit_cli_requests_use_json_null():
    from types import SimpleNamespace

    from platform_backend.infrastructure.data.provisioning import ClusterProvisioner

    class Agents:
        def __init__(self):
            self.calls = []

        def call(self, node, action, payload, context, step):
            self.calls.append(payload)
            operation = payload["operation"]
            if operation in ("GetClusterStatus", "GetClusterLayout"):
                # Garage v2.1 rejects {} for these unit request structs.
                assert payload["body"] is None
            if operation == "GetClusterStatus":
                return {"nodes": [{"id": "node-id", "isUp": True}]}
            if operation == "GetClusterLayout":
                return {"version": 0}
            return {}

    provisioner = ClusterProvisioner.__new__(ClusterProvisioner)
    provisioner.agents = Agents()
    node = SimpleNamespace(
        address="10.77.0.3",
        port=28000,
        zone="one",
        diskBytes=1024**3,
        instanceId="single",
    )
    provisioner._garage_layout(None, [node], None)
    assert [c["operation"] for c in provisioner.agents.calls] == [
        "GetClusterStatus",
        "ConnectClusterNodes",
        "GetClusterLayout",
        "UpdateClusterLayout",
        "ApplyClusterLayout",
    ]
