import importlib.machinery
import json
import sys
from types import ModuleType
import pytest
from sqlalchemy import Column, MetaData, String, Table, insert, update
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.vps.repository import hosts
from platform_backend.modules.observability.migration_job_authority import require_vps_migration_job


@pytest.fixture
def grant(store, monkeypatch):
    import platform_backend.modules.vps as package
    try:
        from platform_backend.modules.vps.migration_authority import require_control_authority as control_guard
    except ImportError:
        control_guard = None
    metadata = MetaData()
    parents = Table('fixture_observability_parents', metadata, Column('id', String, primary_key=True), Column('source', String), Column('target', String), Column('actor', String))
    metadata.create_all(store.engine)
    identity = 'vm_' + '1' * 32
    with store.engine.begin() as c:
        c.execute(insert(parents).values(id=identity, source='vps_one', target='target', actor='actor'))
        c.execute(insert(hosts).values({**store.host('vps_one'), 'id': 'peer', 'name': 'Peer', 'mesh_ip': '10.77.0.3'}))
    plan = {'pipeline': 'infrastructure', 'items': [{'kind': 'observability', 'payload': {'zone': {'id': 'zone'}, 'peerProofs': [{'site': 'recovery', 'vpsId': 'peer', 'meshIp': '10.77.0.3'}]}}]}
    state, authority = ModuleType(package.__name__ + '.migration_state'), ModuleType(package.__name__ + '.migration_authority')
    state.operations = parents
    authority.current_migration = lambda: None
    if control_guard is not None:
        # Preserve the integrated enqueue barrier; only parent/zone proof hooks
        # are synthetic in this isolated authority fixture.
        authority.require_control_authority = control_guard
    else:
        def fixture_control_guard(connection, host_id, kind, payload):
            if payload.get('_migrationId') != authority.current_migration():
                raise DomainError('forbidden', 'Fixture control authority mismatch')
        authority.require_control_authority = fixture_control_guard
    authority.require_parent = lambda *args: plan
    authority.require_zone_authority = lambda *args: None
    for module in (state, authority):
        module.__spec__ = importlib.machinery.ModuleSpec(module.__name__, loader=None)
        monkeypatch.setitem(sys.modules, module.__name__, module)
        monkeypatch.setattr(package, module.__name__.rsplit('.', 1)[1], module, raising=False)
    job = {'kind': 'observability.deploy', 'host_id': 'peer', 'actor_user_id': 'actor',
        'input': json.dumps({'_migrationId': identity, 'zoneId': 'zone', 'site': 'recovery'})}
    return identity, authority, job


def test_exact_approved_peer_and_zone_pass_but_foreign_zone_actor_and_host_fail(store, grant):
    identity, _, job = grant
    with store.engine.connect() as c:
        assert require_vps_migration_job(c, job) == identity
        for change in ({'host_id': 'foreign'}, {'actor_user_id': 'other'}, {'input': json.dumps({'_migrationId': identity, 'zoneId': 'foreign', 'site': 'recovery'})}):
            with pytest.raises(DomainError):
                require_vps_migration_job(c, {**job, **change})


def test_peer_reserved_by_another_parent_and_generic_dns_are_never_granted(store, grant):
    _, _, job = grant
    with store.engine.begin() as c:
        c.execute(update(hosts).where(hosts.c.id == 'peer').values(public=json.dumps({'migrationId': 'other'})))
        with pytest.raises(DomainError):
            require_vps_migration_job(c, job)
        with pytest.raises(DomainError):
            require_vps_migration_job(c, {**job, 'kind': 'observability.dns'})


def test_conflicting_context_and_missing_parent_binding_are_rejected(store, grant):
    identity, authority, job = grant
    authority.current_migration = lambda: 'other'
    with store.engine.connect() as c, pytest.raises(DomainError):
        require_vps_migration_job(c, job)
    authority.current_migration = lambda: identity
    with store.engine.connect() as c, pytest.raises(DomainError):
        require_vps_migration_job(c, {**job, 'input': json.dumps({'zoneId': 'zone'})})


def test_consumer_grant_is_exact_host_kind_and_zone(store, grant):
    identity, authority, job = grant
    plan = authority.require_parent()
    plan['items'][0]['payload']['collectorProofs'] = [{'kind': 'observability.collector', 'vpsId': 'peer', 'meshIp': '10.77.0.3'}]
    plan['items'][0]['payload']['peerProofs'] = []
    with store.engine.connect() as c:
        assert require_vps_migration_job(c, {**job, 'kind': 'observability.collector'}) == identity
        with pytest.raises(DomainError):
            require_vps_migration_job(c, {**job, 'kind': 'observability.monitoring-host'})
