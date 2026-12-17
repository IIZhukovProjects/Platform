import json
import time
from types import SimpleNamespace
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.observability.site_migration_runtime import SiteTransferRuntime
from platform_backend.modules.observability.site_migration_capacity import check_capacity


def host():
    return {'id': 'target', 'status': 'ready', 'mesh_ip': '10.77.0.2',
        'public': json.dumps({'labels': {'datacenter': 'dc-b'}}),
        'observation': json.dumps({'architecture': 'amd64', 'observedAt': time.time(),
            'runtime': {'dockerVersion': 'fixture'}, 'cpu': {'cores': 4, 'usageRatio': .25},
            'memory': {'availableBytes': 8 * 1024**3, 'totalBytes': 16 * 1024**3},
            'disk': {'freeBytes': 32 * 1024**3, 'totalBytes': 64 * 1024**3}})}


def test_fresh_capacity_is_required_before_effect():
    value = host()
    store = SimpleNamespace(host=lambda _: value)
    planned = {'cpu': 2, 'memory': 1024**3, 'disk': 4 * 1024**3}
    check_capacity(store, 'target', planned)
    with pytest.raises(DomainError):
        check_capacity(store, 'target', {**planned, 'cpu': 4})
    observed = json.loads(value['observation'])
    observed['observedAt'] = time.time() - 181
    value['observation'] = json.dumps(observed)
    with pytest.raises(DomainError):
        check_capacity(store, 'target', planned)


def test_missing_or_growing_source_reservation_fails_closed():
    runtime = object.__new__(SiteTransferRuntime)
    runtime.store = SimpleNamespace(host=lambda _: host())
    planned = {'cpu': 1, 'memory': 1024**3, 'disk': 4 * 1024**3, 'dataBytes': 100}
    runtime.reservation = lambda *args: {**planned, 'dataBytes': 4 * 1024**3}
    with pytest.raises(DomainError):
        runtime.capacity({}, {'sourceVpsId': 'source', 'targetVpsId': 'target'}, planned)
    with pytest.raises(DomainError):
        runtime.capacity({}, {'sourceVpsId': 'source', 'targetVpsId': 'target'}, None)
