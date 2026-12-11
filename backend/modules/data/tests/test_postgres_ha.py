"""Retained HA adoption is metadata-only, atomic and bound to frozen state."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest
from sqlalchemy import select

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.secrets.repository import SecretRepository, secrets, versions, audit as secret_audit
from platform_backend.modules.secrets.service import SecretService
from platform_backend.modules.data import postgres_ha as ha
from platform_backend.modules.data.repository import Records, audit
from platform_backend.api.data.infrastructure import create_infrastructure_router
from .test_postgres_relocation import prepared, setup, store, snapshot, ADMIN

VERIFY_TARGET = ha._verify_target
VERIFY_RECEIPT_TARGET = ha._verify_receipt_target


@pytest.fixture
def retained(prepared, monkeypatch):
    service, data, store, old_plan = prepared
    vault = SecretService(SecretRepository(store.engine), ProjectRepository(store.engine), EncryptedSecretStorage(store.config, store.cipher))
    original = {'user': 'postgres', 'password': 'qa-pg-password', 'postgresPassword': 'qa-pg-password',
        'replicationPassword': 'qa-replication', 'patroniPassword': 'qa-patroni', 'redisPassword': 'preserve-extra-password'}
    secret = vault.create(ADMIN, 'Existing PostgreSQL', '', [], json.dumps(original))
    current = {**original, 'certificates': {'ca': 'qa-ca', 'nodes': {f'10.77.0.{i}': {'cert': 'qa-cert', 'key': 'qa-key'} for i in (1, 2, 3)}}}
    secret = vault.update(ADMIN, secret.id, secret.revision, {}, json.dumps(current))
    with service.repository.transaction() as records:
        cluster = records.catalog.one('clusters', old_plan.clusterId)
        node = records.one('nodes', old_plan.nodeId)
        connection = records.catalog.one('connections', cluster.adminConnectionId)
        records.catalog.save('connections', connection.model_copy(update={'credentialRef': secret.id}))
    with service.repository.transaction() as records:
        connections = [c for c in records.catalog.all('connections') if c.clusterId == cluster.id]
        resources = [r for r in records.catalog.all('resources') if r.clusterId == cluster.id]
    common = {'state': 'reserved', 'healthy': None, 'observedRole': None, 'observedAt': None}
    primary = node.model_copy(update={**common, 'vpsId': 'vps_2', 'address': '10.77.0.2', 'zone': 'zone-2', 'port': 28000})
    standby = primary.model_copy(update={'id': 'dn_' + uuid4().hex, 'vpsId': 'vps_3', 'address': '10.77.0.3', 'zone': 'zone-3', 'instanceId': cluster.id + '-1'})
    witness = primary.model_copy(update={'id': 'dn_' + uuid4().hex, 'vpsId': 'vps_one', 'address': '10.77.0.1', 'zone': 'zone-1',
        'instanceId': cluster.id + '-witness', 'port': 28640, 'memberRole': 'witness', 'cpu': 0.25, 'memoryBytes': 256 * 1024**2, 'diskBytes': 1024**3})
    plan = ha.RetainedPostgresHA(operationId='dij_' + uuid4().hex, clusterId=cluster.id,
        clusterRevision=cluster.revision, clusterGeneration=cluster.generation, nodeId=node.id, instanceId=node.instanceId,
        nodeHash=ha.digest(node), connectionHashes={c.id: ha.digest(c) for c in connections}, resourceHashes={r.id: ha.digest(r) for r in resources},
        assignments=[n.model_dump() for n in (primary, standby, witness)], credentialRef=secret.id, sourceCredentialVersion=1, credentialVersion=2,
        systemIdentifier=old_plan.systemIdentifier, sourceTimeline=1, promotedTimeline=2, frozenProofHash='f' * 64)
    monkeypatch.setattr(ha, '_verify_target', lambda connection, plan: 'control')
    monkeypatch.setattr(ha, '_verify_receipt_target', lambda connection, plan: 'control')
    return service, data, store, plan, vault, current


def secret_snapshot(store):
    with store.engine.connect() as c:
        return [list(c.execute(select(table)).all()) for table in (secrets, versions, secret_audit)]


def test_adopt_is_atomic_preserves_resources_bindings_passwords_and_never_queues_apply(retained):
    service, data, store, plan, _, _ = retained
    before, private_before = snapshot(service), secret_snapshot(store)
    result = ha.adopt(service, ADMIN, plan, 'adopt-ha')
    assert result['current'] and not result['alreadyApplied'] and result['operation'].status == 'succeeded'
    with service.repository.transaction() as r:
        cluster = r.catalog.one('clusters', plan.clusterId)
        assert cluster.profile == 'ha' and cluster.generation == plan.clusterGeneration + 1 and cluster.phase == 'degraded'
        members = r.all('nodes', cluster_id=cluster.id)
        assert sorted(n.memberRole for n in members) == ['data', 'data', 'witness']
        assert all(n.healthy is None and n.observedAt is None for n in members)
        for connection in [c for c in r.catalog.all('connections') if c.clusterId == cluster.id]:
            assert connection.host == '10.77.0.2' and connection.fallbackHosts == ['10.77.0.3'] and connection.port == 28010
            assert '10.77.0.1' not in connection.fallbackHosts
        events = r.connection.execute(select(audit.c.payload)).scalars().all()
        assert sum('infra.retained-postgres-ha-adopted' in event for event in events) == 1
    after = snapshot(service)
    assert before['resources'] == after['resources'] and before['policies'] == after['policies']
    assert before['clusterScopes'] == after['clusterScopes'] and private_before == secret_snapshot(store)
    assert service.repository.claim('worker') is None
    assert ha.adopt(service, ADMIN, plan, 'adopt-ha')['alreadyApplied']
    assert snapshot(service) == after and private_before == secret_snapshot(store)


@pytest.mark.parametrize('damage', ['node', 'connections', 'resources', 'generation', 'target', 'capacity', 'port', 'witness-root', 'credential-version'])
def test_stale_or_conflicting_proofs_never_partially_rewrite(retained, damage):
    service, _, store, plan, vault, current = retained
    with service.repository.transaction() as r:
        if damage == 'node':
            node = r.one('nodes', plan.nodeId); r.save('nodes', node.model_copy(update={'memoryBytes': node.memoryBytes * 2}))
        elif damage == 'connections':
            c = r.catalog.one('connections', next(iter(plan.connectionHashes))); r.catalog.save('connections', c.model_copy(update={'credentialRef': 'other-secret'}))
        elif damage == 'resources':
            resource = r.catalog.one('resources', next(iter(plan.resourceHashes))); r.catalog.save('resources', resource.model_copy(update={'name': 'changed-resource'}))
        elif damage == 'generation':
            c = r.catalog.one('clusters', plan.clusterId); r.catalog.save('clusters', c.model_copy(update={'generation': c.generation + 1}))
        elif damage == 'port':
            node = r.one('nodes', plan.nodeId)
            other = next(c for c in r.catalog.all('clusters') if c.id != plan.clusterId)
            r.save('nodes', node.model_copy(update={'id': 'dn_' + uuid4().hex, 'clusterId': other.id, 'vpsId': 'vps_2', 'address': '10.77.0.2', 'port': 28016}), new=True)
    if damage == 'target': store.save_host('vps_2', status='detached')
    if damage == 'capacity': store.save_host('vps_3', observation='{}')
    if damage == 'witness-root':
        values = plan.model_dump(); values['assignments'][2]['instanceId'] = plan.instanceId
        with pytest.raises(ValidationError): ha.RetainedPostgresHA.model_validate(values)
        return
    if damage == 'credential-version':
        secret = vault.get(ADMIN, plan.credentialRef); vault.update(ADMIN, secret.id, secret.revision, {}, json.dumps(current))
    before, private_before = snapshot(service), secret_snapshot(store)
    with pytest.raises(DomainError): ha.adopt(service, ADMIN, plan, 'adopt-ha')
    assert snapshot(service) == before and secret_snapshot(store) == private_before


@pytest.mark.parametrize('key', ['password', 'postgresPassword', 'replicationPassword', 'patroniPassword', 'user', 'redisPassword'])
def test_new_secret_version_cannot_change_existing_credentials(retained, key):
    service, _, store, plan, vault, current = retained
    secret = vault.get(ADMIN, plan.credentialRef)
    current = {**current, key: 'changed-by-mistake'}
    vault.update(ADMIN, secret.id, secret.revision, {}, json.dumps(current))
    plan = plan.model_copy(update={'credentialVersion': 3})
    before = snapshot(service)
    with pytest.raises(DomainError, match='preserved'): ha.adopt(service, ADMIN, plan, 'adopt-ha')
    assert snapshot(service) == before


def test_injected_partial_failure_rolls_back_all_metadata_and_leaves_secrets(retained, monkeypatch):
    service, _, store, plan, _, _ = retained
    before, private_before = snapshot(service), secret_snapshot(store)
    save = Records.save
    def failed(self, kind, value, new=False):
        result = save(self, kind, value, new=new)
        if kind == 'connections': raise RuntimeError('QA injected failure')
        return result
    monkeypatch.setattr(Records, 'save', failed)
    with pytest.raises(RuntimeError): ha.adopt(service, ADMIN, plan, 'adopt-ha')
    assert snapshot(service) == before and secret_snapshot(store) == private_before


def test_duplicate_concurrent_requests_have_one_completed_receipt(retained):
    service, _, _, plan, _, _ = retained
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: ha.adopt(service, ADMIN, plan, 'adopt-ha'), range(2)))
    assert sorted(result['alreadyApplied'] for result in results) == [False, True]
    with service.repository.transaction() as r:
        assert len([j for j in r.jobs() if j['id'] == plan.operationId]) == 1


@pytest.mark.parametrize('damage', ['key', 'actor', 'plan'])
def test_idempotency_cannot_be_reused_for_another_actor_or_plan(retained, damage):
    service, _, _, plan, _, _ = retained
    ha.adopt(service, ADMIN, plan, 'adopt-ha')
    before = snapshot(service)
    actor = Principal('another-admin', True) if damage == 'actor' else ADMIN
    key = 'another-key' if damage == 'key' else 'adopt-ha'
    if damage == 'plan': plan = plan.model_copy(update={'frozenProofHash': 'e' * 64})
    with pytest.raises(DomainError): ha.adopt(service, actor, plan, key)
    assert snapshot(service) == before


@pytest.mark.parametrize('action', ['observe', 'start'])
def test_only_old_observations_can_be_cancelled(retained, action):
    service, _, _, plan, _, _ = retained
    job = service.request(ADMIN, plan.clusterId, 'observe', {}, 'old-job')
    claim = service.repository.claim('old-worker')
    with service.repository.transaction() as r:
        generation = r.catalog.one('clusters', plan.clusterId).generation
        if action == 'start':
            old = r.job(job.id); old['action'] = action; r.save_job(old)
    plan = plan.model_copy(update={'clusterGeneration': generation})
    if action == 'start':
        before = snapshot(service)
        with pytest.raises(DomainError): ha.adopt(service, ADMIN, plan, 'adopt-ha')
        assert snapshot(service) == before
    else:
        ha.adopt(service, ADMIN, plan, 'adopt-ha')
        assert service.job(ADMIN, job.id).status == 'cancelled'
        assert not service.repository.heartbeat(claim) and not service.repository.finish(claim, 'succeeded')


def test_unauthorized_cannot_probe_or_mutate(retained, monkeypatch):
    service, _, _, plan, _, _ = retained
    calls = []
    monkeypatch.setattr(ha, '_verify_target', lambda *args: calls.append(1))
    for actor in (Principal('user', False), Principal('limited', False, (('platform', None, ('data.placement.approve',)),))):
        with pytest.raises(DomainError): ha.adopt(service, actor, plan, 'adopt-ha')
    assert not calls


def test_same_checkout_is_shared_by_proof_credentials_and_host_reads(retained, monkeypatch):
    service, _, store, plan, _, _ = retained
    connections = []
    credentials, host = ha._credentials, store.host
    monkeypatch.setattr(ha, '_verify_target', lambda c, p: connections.append(c) or 'control')
    def capture_credentials(service, connection, plan):
        connections.append(connection); return credentials(service, connection, plan)
    def capture_host(identifier, *, connection=None):
        connections.append(connection); return host(identifier, connection=connection)
    monkeypatch.setattr(ha, '_credentials', capture_credentials)
    monkeypatch.setattr(store, 'host', capture_host)
    ha.adopt(service, ADMIN, plan, 'adopt-ha')
    assert len(connections) == 5 and all(c is connections[0] for c in connections)


def test_http_route_has_one_prefix_and_revision_key_and_path_validation(retained):
    service, _, _, plan, _, _ = retained
    app = FastAPI()
    @app.middleware('http')
    async def principal(request, call_next):
        request.state.principal = ADMIN; return await call_next(request)
    app.include_router(create_infrastructure_router(service))
    with TestClient(app) as client:
        path = '/api/v1/data-clusters/' + plan.clusterId + '/adopt-retained-postgres-ha'
        assert '/api/v1/data-clusters/{id}/adopt-retained-postgres-ha' in app.openapi()['paths']
        assert client.post(path, json=plan.model_dump(mode='json')).status_code == 422
        headers = {'If-Match': str(plan.clusterRevision), 'Idempotency-Key': 'adopt-ha'}
        assert client.post(path, json=plan.model_dump(mode='json'), headers={**headers, 'If-Match': '999'}).status_code == 422
        response = client.post(path, json=plan.model_dump(mode='json'), headers=headers)
        assert response.status_code == 200 and response.json()['operation']['status'] == 'succeeded'


@pytest.mark.parametrize('damage', ['bool-cpu', 'duplicate-vps', 'witness-data', 'wrong-port', 'wrong-timeline', 'runtime-path'])
def test_model_copy_cannot_bypass_plan_validation(retained, damage):
    service, _, _, plan, _, _ = retained
    raw = plan.model_dump()
    if damage == 'bool-cpu': raw['assignments'][0]['cpu'] = True
    elif damage == 'duplicate-vps': raw['assignments'][2]['vpsId'] = raw['assignments'][0]['vpsId']
    elif damage == 'witness-data': raw['assignments'][2]['memberRole'] = 'data'
    elif damage == 'wrong-port': raw['assignments'][1]['port'] += 32
    elif damage == 'wrong-timeline': raw['promotedTimeline'] = raw['sourceTimeline']
    else: raw['assignments'][2]['instanceId'] = '../../old-postgres'
    with pytest.raises(ValidationError): ha.adopt(service, ADMIN, raw, 'adopt-ha')


def test_actual_primary_probe_checks_address_port_system_timeline_without_another_engine():
    # This unit verifies the SQL observer's interpretation. Live PG/DCS and
    # cold-copy proofs remain required from the offline coordinator.
    connection = SimpleNamespace(dialect=SimpleNamespace(name='postgresql'))
    primary = SimpleNamespace(address='10.77.0.2', port=28000)
    plan = SimpleNamespace(assignments=[primary], systemIdentifier='1234', promotedTimeline=2)
    observer = VERIFY_TARGET
    for row in ((False, '1234', 2, 'control', '10.77.0.2', 28000),
                (True, '1234', 2, 'control', '10.77.0.2', 28000),
                (False, 'other', 2, 'control', '10.77.0.2', 28000),
                (False, '1234', 1, 'control', '10.77.0.2', 28000),
                (False, '1234', 2, 'control', '10.77.0.1', 28000)):
        connection.exec_driver_sql = lambda sql: SimpleNamespace(one=lambda: row)
        if row == (False, '1234', 2, 'control', '10.77.0.2', 28000): assert observer(connection, plan) == 'control'
        else:
            with pytest.raises(DomainError): observer(connection, plan)


@pytest.mark.parametrize('bad', [None, 'system', 'timeline', 'witness', 'recovery'])
def test_matching_receipt_after_election_keeps_success_without_reapplying_metadata(retained, monkeypatch, bad):
    service, _, store, plan, _, _ = retained
    result = ha.adopt(service, ADMIN, plan, 'adopt-ha')
    before, private_before = snapshot(service), secret_snapshot(store)
    standby = plan.assignments[1]
    row = [False, plan.systemIdentifier, plan.promotedTimeline + 1, 'control', standby.address, standby.port]
    if bad == 'system': row[1] = '999999999'
    elif bad == 'timeline': row[2] = plan.promotedTimeline - 1
    elif bad == 'witness': row[4] = plan.assignments[2].address
    elif bad == 'recovery': row[0] = True
    monkeypatch.setattr(ha, '_target_row', lambda connection: tuple(row))
    monkeypatch.setattr(ha, '_verify_receipt_target', VERIFY_RECEIPT_TARGET)
    monkeypatch.setattr(ha, '_verify_target', lambda *args: pytest.fail('A matching completed receipt must not repeat strict initial-adoption proof'))
    monkeypatch.setattr(ha, '_credentials', lambda *args: pytest.fail('A matching completed receipt must not re-adopt credentials'))
    if bad is None:
        retried = ha.adopt(service, ADMIN, plan, 'adopt-ha')
        assert retried['alreadyApplied'] and retried['current'] and retried['operation'].id == result['operation'].id
    else:
        with pytest.raises(DomainError): ha.adopt(service, ADMIN, plan, 'adopt-ha')
    assert snapshot(service) == before and secret_snapshot(store) == private_before


def test_fresh_adoption_still_requires_exact_planned_primary_and_promotion(retained, monkeypatch):
    service, _, _, plan, _, _ = retained
    standby = plan.assignments[1]
    monkeypatch.setattr(ha, '_target_row', lambda connection: (False, plan.systemIdentifier, plan.promotedTimeline + 1, 'control', standby.address, standby.port))
    monkeypatch.setattr(ha, '_verify_target', VERIFY_TARGET)
    before = snapshot(service)
    with pytest.raises(DomainError, match='planned'): ha.adopt(service, ADMIN, plan, 'adopt-ha')
    assert snapshot(service) == before


def test_real_qa_postgres_proof_normalizes_inet_address_with_host_function():
    import os
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    raw = os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not raw:
        pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for the isolated PostgreSQL observer test')
    url = make_url(raw)
    assert url.host in ('127.0.0.1', 'localhost') and url.port == 54346, 'Only the assigned isolated QA PostgreSQL is allowed'
    engine = create_engine(url, pool_size=1, max_overflow=0, pool_timeout=.05)
    try:
        with engine.connect() as connection:
            assert connection.dialect.server_version_info[0] == 17
            connection.exec_driver_sql('SET TRANSACTION READ ONLY')
            row = connection.exec_driver_sql('SELECT inet_server_addr()::text,host(inet_server_addr()),inet_server_port(),system_identifier::text,timeline_id,current_database() FROM pg_control_system(),pg_control_checkpoint()').one()
            assert row[0] != row[1] and '/' in row[0]
            # This tests only the SQL proof. The public plan's placement port
            # constraints intentionally do not describe an isolated Docker PG.
            member = SimpleNamespace(address=row[1], port=row[2], memberRole='data')
            plan = SimpleNamespace(assignments=[member], systemIdentifier=row[3], promotedTimeline=row[4])
            assert VERIFY_TARGET(connection, plan) == row[5]
            assert VERIFY_RECEIPT_TARGET(connection, plan) == row[5]
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()
