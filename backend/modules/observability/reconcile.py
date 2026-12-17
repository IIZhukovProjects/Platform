"""Optional rollout boundary for observability host mutations, never read ACLs."""

from functools import wraps


def allows_host(store, host_id):
    allowed = getattr(getattr(store, "config", None), "observability_reconcile_vps_ids", None)
    if allowed is None or host_id in allowed:
        return True
    # A dynamic migration grant is narrower than changing the configured host
    # scope: only its reserved source/target and approved infrastructure plan.
    from importlib.util import find_spec
    if find_spec('platform_backend.modules.vps.migration_authority') is None:
        return False
    from platform_backend.modules.vps.migration_authority import current_migration, require_parent
    identity = current_migration()
    if identity is None:
        return False
    from platform_backend.modules.vps import migration_state
    from sqlalchemy import select
    with store.engine.connect() as connection:
        row = connection.execute(select(migration_state.operations).where(migration_state.operations.c.id == identity)).mappings().first()
        if row is None:
            return False
        plan = require_parent(connection, identity, row['source'], row['target'])
        approved_peer = any(peer.get('vpsId') == host_id for item in plan['items'] if item['kind'] == 'observability' for peer in [*item['payload'].get('peerProofs', []), *item['payload'].get('collectorProofs', [])])
        if host_id not in (row['source'], row['target']) and not approved_peer:
            return False
        return plan['pipeline'] == 'infrastructure' and any(
            item['kind'] in ('observability', 'monitoring', 'observability-collector', 'observability-host-monitoring')
            for item in plan['items'])


def reconcile_disabled(store):
    return getattr(getattr(store, 'config', None), 'observability_reconcile_vps_ids', None) == frozenset()


def superseded_scope(host_id):
    return {"superseded": True, "reason": "observability-reconcile-scope", "hostId": host_id}


def scoped_job(function):
    @wraps(function)
    def run(store, job, *args, **kwargs):
        if not allows_host(store, job["host_id"]):
            return superseded_scope(job["host_id"])
        from .site_migration_ownership import held
        from .recovery_staging import lock_placement
        from platform_backend.common.errors import DomainError
        with store.engine.begin() as connection:
            lock_placement(connection)
            from .collector_retirement import retiring
            if job.get('kind') in ('observability.collector', 'observability.monitoring-host') and retiring(connection, job['host_id']):
                raise DomainError('conflict', 'Source host collector is retired by a VPS migration')
            if held(connection):
                raise DomainError('conflict', 'Observability work is held by a VPS migration')
        return function(store, job, *args, **kwargs)
    return run
