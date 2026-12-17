"""Optional rollout boundary for observability host mutations, never read ACLs."""

from functools import wraps


def allows_host(store, host_id):
    allowed = getattr(getattr(store, "config", None), "observability_reconcile_vps_ids", None)
    return allowed is None or host_id in allowed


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
