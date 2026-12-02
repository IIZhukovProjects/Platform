"""Controller diagnostics never become a discovery/credential authority."""
import json
import os
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, insert, select, update

from platform_backend.common.errors import DomainError
from platform_backend.modules.network.egress_repository import configuration, sessions
from platform_backend.modules.network.route_inventory import ControllerRoutes, PATH
from platform_backend.modules.observability.repository import workload_identities
from .test_transport_controller import controller
from .test_transport_credentials import system


def seed(system, index, **changes):
    row = dict(id='route_' + format(index, '032x'), subject='private-provider-subject',
        affinity='private-provider-key-affinity', binding='binding-ai', proxy_id='ru1',
        exit_id='de', valid_until=2000)
    row.update(changes)
    with system.store.engine.begin() as connection:
        connection.execute(insert(sessions).values(**row))
    return row


def configured(system):
    _, _, workload, authorization = controller(system)
    system.service.clock = lambda: 1000
    return ControllerRoutes(system.service), workload, authorization


def test_paginated_pins_are_redacted_bounded_and_do_not_mutate_sessions(system):
    service, workload, _ = configured(system)
    rows = [seed(system, n) for n in range(1, 5)]
    seed(system, 5, valid_until=1000)
    seed(system, 6, binding='unknown-binding')
    with system.store.engine.connect() as connection:
        before = [dict(row) for row in connection.execute(select(sessions)).mappings()]
    first = service.inventory(workload, limit=2)
    second = service.inventory(workload, limit=2, cursor=first['nextCursor'])
    assert [r['id'] for r in first['items'] + second['items']] == [r['id'] for r in rows]
    assert first['nextCursor'] == rows[1]['id'] and second['nextCursor'] is None
    assert first['issuedAt'] == 1000 and first['validUntil'] == 1030
    assert first['items'][0]['sessionValidUntil'] == 2000
    assert first['items'][0]['proxyId'] == 'ru1' and first['items'][0]['exitId'] == 'de'
    assert first['items'][0]['serviceId'] == 'svc-ai'
    public = json.dumps([first, second])
    for private in ('private-provider', 'subject', 'affinity', 'credential', 'token', 'secret', 'healthy', 'connected'):
        assert private not in public
    with system.store.engine.connect() as connection:
        assert [dict(row) for row in connection.execute(select(sessions)).mappings()] == before


@pytest.mark.parametrize('change', ['disabled', 'catalog-missing'])
def test_removed_binding_authority_hides_old_pins(system, monkeypatch, change):
    service, workload, _ = configured(system)
    seed(system, 1)
    assert service.inventory(workload)['items']
    if change == 'disabled':
        with system.store.engine.begin() as connection:
            raw = json.loads(connection.scalar(select(configuration.c.payload)))
            raw['bindings'][0]['enabled'] = False
            connection.execute(update(configuration).values(payload=json.dumps(raw)))
    else:
        original = system.service._catalog_scope
        def missing(scope, connection=None):
            if scope.serviceId == 'svc-ai':
                raise DomainError('not_found', 'Service removed')
            return original(scope, connection)
        monkeypatch.setattr(system.service, '_catalog_scope', missing)
    assert not service.inventory(workload)['items']


@pytest.mark.parametrize('identity', [('source', 'svc-ai', True), ('ru2', 'svc-vpn', True), ('ru1', 'svc-vpn', False)])
def test_only_assigned_live_controller_can_read_pins(system, identity):
    service, _, _ = configured(system)
    seed(system, 1)
    other, _ = system.identity(identity[0], identity[1], bound=identity[2])
    with pytest.raises(DomainError):
        service.inventory(other)


def test_controller_revoke_prevents_followup_page(system):
    service, workload, _ = configured(system)
    seed(system, 1)
    seed(system, 2)
    first = service.inventory(workload, limit=1)
    with system.store.engine.begin() as connection:
        connection.execute(update(workload_identities).where(
            workload_identities.c.id == workload['id']).values(revoked=1))
    with pytest.raises(DomainError):
        service.inventory(workload, cursor=first['nextCursor'])


@pytest.mark.parametrize('options', [dict(limit=0), dict(limit=101), dict(limit=True),
                                    dict(cursor='x'), dict(cursor='route_' + 'f' * 33)])
def test_invalid_pagination_is_rejected(system, options):
    service, workload, _ = configured(system)
    with pytest.raises(DomainError) as failure:
        service.inventory(workload, **options)
    assert failure.value.code == 'invalid_input'


def test_actual_api_requires_runtime_controller_auth_and_uses_typed_redacted_response(system, monkeypatch):
    _, workload, authorization = configured(system)
    seed(system, 1, valid_until=time.time() + 300)
    from platform_backend.app import create_app
    app = create_app(system.store, 'operator-test-token')
    monkeypatch.setattr(app.state.internet_egress, 'catalog', system.service.catalog)
    with TestClient(app, client=('127.0.0.1', 50000)) as http:
        assert http.get(PATH).status_code == 401
        assert http.get(PATH, headers={'Authorization': 'Bearer operator-test-token'}).status_code == 401
        response = http.get(PATH, headers={'Authorization': authorization})
        assert response.status_code == 200, response.text
        assert response.headers['Cache-Control'] == 'no-store'
        assert response.json()['items'][0]['bindingId'] == 'binding-ai'
        assert 'private-provider' not in response.text
        for options in ({'limit': 101}, {'cursor': 'bad'}):
            assert http.get(PATH, headers={'Authorization': authorization}, params=options).status_code == 422
        _, wrong = system.identity('source', 'svc-ai')
        assert http.get(PATH, headers={'Authorization': wrong}).status_code == 403
        spec = http.get('/openapi.json').json()
        assert spec['paths'][PATH]['get']['responses']['200']['content']['application/json']['schema']['$ref'].endswith('/HttpRouteInventory')


@pytest.mark.skipif(not os.environ.get('PLATFORM_TEST_POSTGRES_URL'), reason='Set PLATFORM_TEST_POSTGRES_URL')
def test_real_postgres_route_inventory_uses_one_connection_and_keeps_catalog_reads_bound(tmp_path, monkeypatch):
    import importlib
    from platform_backend.modules.vps.repository import Store
    module = importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    admin = create_engine(os.environ['PLATFORM_TEST_POSTGRES_URL'])
    schema = 'http_routes_' + uuid4().hex
    with admin.begin() as connection:
        connection.exec_driver_sql('CREATE SCHEMA ' + schema)
    url = admin.url.update_query_dict({'options': '-csearch_path=' + schema})
    monkeypatch.setattr(module, 'Store', lambda _url, key, state_dir: Store(url, key, state_dir))
    generator = module.system.__wrapped__(tmp_path)
    try:
        instance = next(generator)
        service, workload, _ = configured(instance)
        seed(instance, 1)
        instance.store.engine.dispose()
        instance.store.engine = create_engine(url, pool_size=1, max_overflow=0, pool_timeout=.2)
        original = instance.service._catalog_scope
        reads = []
        def checked(scope, connection=None):
            assert connection is not None
            reads.append(connection)
            return original(scope, connection)
        monkeypatch.setattr(instance.service, '_catalog_scope', checked)
        assert service.inventory(workload)['items'][0]['exitId'] == 'de'
        assert reads and len({id(connection) for connection in reads}) == 1
        assert instance.store.engine.pool.checkedout() == 0
    finally:
        generator.close()
        with admin.begin() as connection:
            connection.exec_driver_sql('DROP SCHEMA ' + schema + ' CASCADE')
        admin.dispose()
