"""Relocation resolves existing data bindings without provisioning or migrations."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
from types import SimpleNamespace

import pytest
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.delivery.resources import Resources
from platform_backend.modules.data.catalog import Connection, Resource, Scope


@pytest.fixture
def existing():
    timestamp = datetime.now(timezone.utc)
    app, env = SimpleNamespace(id='app', projectId='project'), SimpleNamespace(id='env')
    cluster = SimpleNamespace(id='cluster')
    key = 'main/database'
    suffix = hashlib.sha256(f'{env.id}/{key}'.encode()).hexdigest()[:14]
    resource = Resource(id='dr_existing', revision=1, createdAt=timestamp, updatedAt=timestamp,
        clusterId=cluster.id, kind='postgresql-database', name='db_' + suffix,
        readConnectionId='read', writeConnectionId='write',
        bindings=[Scope(projectId=app.projectId, applicationId=app.id, environmentId=env.id, serviceId='service')])
    connections = {identity: Connection(id=identity, revision=1, createdAt=timestamp, updatedAt=timestamp,
        clusterId=cluster.id, name=identity, purpose=purpose, host='10.77.0.4', port=28000,
        database=resource.name, credentialRef='qa-reference-only', status='available')
        for identity, purpose in [('read', 'browsing-read'), ('write', 'browsing-write')]}
    rows = [resource]
    @contextmanager
    def read():
        yield SimpleNamespace(all=lambda kind: rows)
    helper = object.__new__(Resources)
    helper.data = SimpleNamespace(repository=SimpleNamespace(read_transaction=read),
        get=lambda actor, kind, identity: connections[identity])
    helper.provision = lambda *a: pytest.fail('Relocation must never provision data')
    return helper, app, env, cluster, resource, connections, rows, key


def test_existing_generated_binding_is_identical_and_version_fences_connections(existing):
    helper, app, env, cluster, resource, connections, _, key = existing
    result = helper.existing(app, env, 'service', cluster, None, resource.kind, {'name': 'db'}, key)
    assert result.id == resource.id
    before = helper.existing_versions(cluster, result)
    connections['read'] = connections['read'].model_copy(update={'revision': 2, 'port': 28600})
    assert helper.existing_versions(cluster, result) != before


@pytest.mark.parametrize('bad', ['missing', 'archived', 'scope', 'connection-missing', 'connection-failed', 'connection-cluster'])
def test_existing_resource_failures_never_fall_back_to_provisioning(existing, bad):
    helper, app, env, cluster, resource, connections, rows, key = existing
    if bad == 'missing':
        rows.clear()
    elif bad == 'archived':
        resource.status = 'archived'
    elif bad == 'scope':
        resource.bindings = [Scope(projectId='different-project')]
    elif bad == 'connection-missing':
        resource.writeConnectionId = None
    elif bad == 'connection-failed':
        connections['read'].status = 'failed'
    else:
        connections['read'].clusterId = 'different-cluster'
    with pytest.raises(DomainError, match='existing|missing|scope|ready'):
        helper.existing(app, env, 'service', cluster, None, resource.kind, {'name': 'db'}, key)
