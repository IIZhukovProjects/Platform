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
        return function(store, job, *args, **kwargs)
    return run
