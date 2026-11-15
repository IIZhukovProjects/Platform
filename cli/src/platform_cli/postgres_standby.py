"""Build a physical PostgreSQL standby for an existing single-node installation DB."""

import json
import re
from ipaddress import IPv4Address

from .client import ClientError

ROLE = "platform_standby"
SLOT = "platform_standby"


def standby_bundle(*, primary, port, address, image, password):
    upstream, target = IPv4Address(primary), IPv4Address(address)
    if (
        not upstream.is_private or not target.is_private or upstream == target
        or any(ip.is_loopback or ip.is_link_local or ip.is_unspecified for ip in (upstream, target))
        or not 1024 <= port <= 65535
        or not re.fullmatch(r"postgres:17(?:[a-zA-Z0-9_.-]*)", image)
        or not re.fullmatch(r"[0-9a-f]{64}", password)
    ):
        raise ClientError("Invalid PostgreSQL standby placement")
    script = r"""#!/bin/sh
set -eu
export PGPASSFILE=/config/replication.pgpass
if [ ! -s "$PGDATA/PG_VERSION" ]; then
    test -z "$(ls -A "$PGDATA")"
    pg_basebackup -D "$PGDATA" -d "$REPLICATION_CONNECTION" -R \
        --wal-method=stream --slot=platform_standby --checkpoint=spread --no-password
fi
test -f "$PGDATA/standby.signal"
exec postgres -c listen_addresses='*' -c port=5432 -c shared_buffers=32MB
"""
    compose = {
        "services": {
            "standby": {
                "image": image,
                "user": "999:999",
                "restart": "unless-stopped",
                "entrypoint": ["/bin/sh", "/config/standby.sh"],
                "environment": {
                    "PGDATA": "/var/lib/postgresql/data",
                    "REPLICATION_CONNECTION": (
                        f"host={upstream} port={port} user={ROLE} "
                        "application_name=platform_standby passfile=/config/replication.pgpass"
                    ),
                },
                "ports": [f"{target}:{port}:5432"],
                "volumes": [
                    "@ROOT@/data:/var/lib/postgresql/data",
                    "@ROOT@/standby.sh:/config/standby.sh:ro",
                    "@ROOT@/replication.pgpass:/config/replication.pgpass:ro",
                ],
                "mem_limit": "256m",
                "cpus": 0.35,
                "security_opt": ["no-new-privileges:true"],
                "healthcheck": {
                    "test": ["CMD", "pg_isready", "-U", "postgres"],
                    "interval": "5s",
                    "timeout": "3s",
                    "retries": 24,
                },
            }
        }
    }
    return {
        "compose.json": json.dumps(compose),
        "standby.sh": script,
        "replication.pgpass": f"{upstream}:{port}:replication:{ROLE}:{password}\n",
    }


def attach(installation, api, state, target):
    """Add and verify one asynchronous standby without changing the primary endpoint."""
    import secrets
    import time

    from .instance import poll

    topology = installation.topology
    if topology.database != [topology.hub] or target not in topology.hosts or target == topology.hub:
        raise ClientError("Select a different VPS for the standby of a single primary")
    registered = state.get("databaseStandby")
    if registered and registered["standby"] != target:
        raise ClientError("This installation already has a different standby")
    cluster = next(
        (row for row in api.request("GET", "/data-clusters")
         if row["name"] == "Platform PostgreSQL" and row["kind"] == "postgresql"),
        None,
    )
    if cluster is None or cluster["profile"] != "single":
        raise ClientError("The installation must have one managed Platform PostgreSQL")
    primary, = api.request("GET", "/data-clusters/" + cluster["id"] + "/nodes")
    primary_host = installation.hub
    target_host = installation.nodes[target]
    address = str(IPv4Address(state["hostsState"][target]["mesh"]))
    instance = installation.id + "-postgres-standby"
    port = primary["port"]
    containers = primary_host.command(
        "docker", "ps", "--filter", "name=pd-" + primary["instanceId"] + "-postgres",
        "--format", "{{.Names}} {{.Image}}",
    ).splitlines()
    if len(containers) != 1:
        raise ClientError("Could not identify the current Platform PostgreSQL container")
    container, image = containers[0].split()

    def postgres(statement):
        return primary_host.command(
            "docker", "exec", "-i", container, "psql", "-U", "postgres", "-d", "postgres",
            "-Atq", "-v", "ON_ERROR_STOP=1", stdin=statement.encode(), timeout=45,
        ).strip()

    pattern = "name=pd-" + instance + "-standby"
    if not target_host.command("docker", "ps", "-a", "--filter", pattern, "--format", "{{.Names}}").strip():
        if target_host.command("ss", "-H", "-ltn", f"sport = :{port}").strip():
            raise ClientError("The standby PostgreSQL port is already in use")
        if postgres("SELECT pg_is_in_recovery()") != "f":
            raise ClientError("The current database is not a writable primary")
        password = secrets.token_hex(32)
        bundle = standby_bundle(
            primary=primary["address"], port=port, address=address, image=image, password=password,
        )
        postgres(f"""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='{ROLE}') THEN
            CREATE ROLE {ROLE} REPLICATION LOGIN;
          END IF;
        END $$;
        ALTER ROLE {ROLE} WITH REPLICATION LOGIN PASSWORD '{password}';
        ALTER SYSTEM SET max_slot_wal_keep_size = '1GB';
        SELECT 1 FROM pg_create_physical_replication_slot('{SLOT}')
          WHERE NOT EXISTS (SELECT FROM pg_replication_slots WHERE slot_name='{SLOT}');
        """)
        hba = "host replication " + ROLE + " " + address + "/32 scram-sha-256"
        patch = r"""
        config="$PGDATA/pg_hba.conf"
        if ! grep -Fxq "$1" "$config"; then
            temporary="$config.platform.new"
            cp -p "$config" "$temporary"
            printf '\n%s\n' "$1" >> "$temporary"
            mv -f "$temporary" "$config"
        fi
        """
        primary_host.command("docker", "exec", "-u", "postgres", container, "sh", "-eu", "-c", patch, "scope", hba)
        if postgres("SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL") != "0":
            raise ClientError("Replication rule did not validate")
        if postgres("SELECT pg_reload_conf()") != "t":
            raise ClientError("PostgreSQL configuration did not reload")
        installation.runtime("apply", {
            "host": state["hostsState"][target]["id"], "instance": instance,
            "fence": time.time_ns() // 10**9, "files": bundle,
        })
    poll(
        "physical PostgreSQL replication",
        lambda: postgres(f"SELECT state,sync_state,client_addr FROM pg_stat_replication WHERE application_name='{ROLE}'"),
        lambda value: value == f"streaming|async|{address}", timeout=420, delay=8,
    )
    peer, = target_host.command("docker", "ps", "--filter", pattern, "--format", "{{.Names}}").splitlines()
    proof = target_host.command(
        "docker", "exec", "-i", peer, "psql", "-U", "postgres", "-d", "platform", "-Atq",
        "-v", "ON_ERROR_STOP=1",
        stdin=b"SELECT pg_is_in_recovery() AND pg_last_wal_replay_lsn() IS NOT NULL;",
        timeout=30,
    ).strip()
    if proof != "t":
        raise ClientError("The standby did not confirm WAL replay")
    return {"primary": topology.hub, "standby": target, "port": port, "mode": "async", "slot": SLOT}
