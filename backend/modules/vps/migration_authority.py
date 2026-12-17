"""Fail-closed ownership barriers for domain migration child operations."""

import json
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import select
from platform_backend.common.errors import DomainError
from . import migration_state as state

_active = ContextVar("vps_migration_authority", default=None)


def current_migration():
    return _active.get()


@contextmanager
def migration_scope(identity):
    token = _active.set(identity)
    try:
        yield
    finally:
        _active.reset(token)


def require_scheduling_authority(host):
    marker = json.loads(host["public"]).get("migrationId")
    if marker and marker != current_migration():
        raise DomainError("conflict", "VPS capacity is reserved by migration " + marker)


def require_parent(connection, identity, source, target):
    row = (
        connection.execute(
            select(state.operations).where(state.operations.c.id == identity)
        )
        .mappings()
        .first()
    )
    if (
        row is None
        or row["status"] != "running"
        or row["source"] != source
        or row["target"] != target
    ):
        raise DomainError(
            "conflict", "Migration no longer owns its source and destination"
        )
    owned = set(
        connection.scalars(
            select(state.locks.c.host).where(state.locks.c.operation == identity)
        )
    )
    if owned != {source, target}:
        raise DomainError("conflict", "Migration host reservations are incomplete")
    _, plan = state.load(connection, state.plans, json.loads(row["payload"])["planId"])
    from .repository import hosts
    from .migrations import identity_proof

    for host_id, proof_key in ((source, "sourceIdentity"), (target, "targetIdentity")):
        host = (
            connection.execute(select(hosts).where(hosts.c.id == host_id))
            .mappings()
            .first()
        )
        if (
            host is None
            or host["status"] != "ready"
            or identity_proof(host) != plan[proof_key]
            or json.loads(host["public"]).get("migrationId") != identity
        ):
            raise DomainError(
                "conflict", "Migration host identity or reservation changed"
            )
    return plan


def require_data_migration(
    connection, migration_id, source_vps_id, target_vps_id, node_id, node_hash
):
    plan = require_parent(connection, migration_id, source_vps_id, target_vps_id)
    if plan["pipeline"] != "workloads" or not any(
        item["kind"] == "data"
        and item["payload"]["node"]["id"] == node_id
        and item["payload"]["nodeHash"] == node_hash
        for item in plan["items"]
    ):
        raise DomainError("conflict", "Data node is not in the approved migration plan")


def require_delivery_child(connection, identity, application, environment):
    row = (
        connection.execute(
            select(state.operations).where(state.operations.c.id == identity)
        )
        .mappings()
        .first()
    )
    if row is None:
        raise DomainError("conflict", "Migration parent no longer exists")
    plan = require_parent(connection, identity, row["source"], row["target"])
    if not any(
        item["kind"] in ("application", "refresh")
        and item["payload"]["applicationId"] == application
        and item["payload"]["environmentId"] == environment
        for item in plan["items"]
    ):
        raise DomainError("forbidden", "Application is outside the approved migration")


def require_environment_authority(connection, environment):
    involved = set((environment.get("configuration") or {}).get("hosts", []))
    active = environment.get("active") or (environment.get("suspended") or {}).get(
        "active"
    )
    if active:
        if (active.get("gateway") or {}).get("vpsId"):
            involved.add(active["gateway"]["vpsId"])
        involved.update(
            endpoint["vpsId"]
            for endpoint in active.get("instances", [])
            if endpoint.get("vpsId")
        )
    resource_owner = connection.scalar(
        select(state.resources.c.operation).where(
            state.resources.c.resource == "environment:" + environment["id"]
        )
    )
    if resource_owner and resource_owner != current_migration():
        raise DomainError(
            "conflict", "Environment bindings are reserved by a VPS migration"
        )
    if involved:
        owners = set(
            connection.scalars(
                select(state.locks.c.operation).where(state.locks.c.host.in_(involved))
            )
        )
        if owners - {current_migration()}:
            raise DomainError("conflict", "Environment is reserved by a VPS migration")


def require_zone_authority(connection, zone_id):
    query = select(state.resources.c.operation)
    query = (
        query.where(state.resources.c.resource == "zone:" + zone_id)
        if zone_id
        else query.where(state.resources.c.resource.like("zone:%"))
    )
    if set(connection.scalars(query)) - {current_migration()}:
        raise DomainError(
            "conflict", "Observability zone is reserved by a VPS migration"
        )


def cluster_reserved(connection, cluster_id):
    owner = connection.scalar(
        select(state.resources.c.operation).where(
            state.resources.c.resource == "cluster:" + cluster_id
        )
    )
    return bool(owner and owner != current_migration())


def require_cluster_authority(connection, cluster_id):
    if cluster_reserved(connection, cluster_id):
        raise DomainError(
            "conflict", "Data cluster is being moved; retry after migration"
        )


def readonly_control_job(kind, payload):
    if kind in ("vps.observe", "internet.reconcile", "internet.wg-sessions.read"):
        return True
    probe = payload.get("probeId")
    prefix = {
        "internet.transport.dispatch": "tprobe_",
        "internet.relay.dispatch": "rprobe_",
    }.get(kind)
    return bool(
        prefix
        and isinstance(probe, str)
        and len(probe) == 39
        and probe.startswith(prefix)
    )


def require_control_authority(connection, host_id, kind, payload):
    """Share admission's transaction with host reservations and control enqueue."""
    if readonly_control_job(kind, payload):
        return
    identity = payload.get("_migrationId")
    from .repository import settings

    pending = connection.execute(
        select(settings.c.value).where(
            settings.c.key == "observability-dns-migration:" + host_id
        )
    ).first()
    if pending:
        try:
            marker = json.loads(pending[0])
        except (ValueError, TypeError):
            marker = None
        if (
            kind != "observability.migration-dns"
            or not identity
            or not isinstance(marker, dict)
            or marker.get("parent") != identity
        ):
            raise DomainError(
                "conflict", "VPS control is held by a pending DNS migration"
            )
    owner = connection.scalar(
        select(state.locks.c.operation).where(state.locks.c.host == host_id)
    )
    if owner and owner != identity:
        raise DomainError(
            "conflict", "VPS control mutations are reserved by a migration"
        )
    if identity:
        row = (
            connection.execute(
                select(state.operations).where(state.operations.c.id == identity)
            )
            .mappings()
            .first()
        )
        if row is None:
            raise DomainError("forbidden", "Migration control parent is missing")
        require_parent(connection, identity, row["source"], row["target"])


def require_host_metadata_authority(connection, host_id):
    """Ordinary host configuration cannot replace a migration's pending spec."""
    from .repository import hosts, settings

    connection.execute(
        select(hosts.c.id).where(hosts.c.id == host_id).with_for_update()
    ).first()
    if connection.scalar(
        select(state.locks.c.operation).where(state.locks.c.host == host_id)
    ):
        raise DomainError(
            "conflict", "VPS identity and configuration are reserved by a migration"
        )
    if connection.execute(
        select(settings.c.key).where(
            settings.c.key == "observability-dns-migration:" + host_id
        )
    ).first():
        raise DomainError(
            "conflict", "VPS configuration is held by a pending DNS migration"
        )
