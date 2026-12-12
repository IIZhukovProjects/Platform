"""Scoped holds use read-only native evidence before activating a new replica."""

import hashlib
import json
import time
from dataclasses import dataclass, replace

import httpx
import pytest
from httpx import Client as HTTPClient
from sqlalchemy import insert, select, update

from platform_backend.api.tests.support import api
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.observability import recovery_staging
from platform_backend.modules.vps.repository import hosts, jobs
from platform_backend.modules.vps.state_repository import agents, audit_events, ensure_agent
from platform_backend.modules.vps.tests.support import store
from platform_vps_worker import jobs as worker_jobs, monitoring, observability_backups, observability_dns, recovery_inspect
from platform_vps_worker.recovery_inspect import inspect_recovery_fence

from .test_storage_recovery import LEGACY_HOST, race_store, setup_zone, succeeded


OPERATOR = Principal('service:control', True)
BOOT_ID = 'fixture-boot'
AGENT_ID = 'fixture-identity'


def historical(store, zone, host, generation, *, kind=monitoring.HOST_KIND, attempt=1):
    task = store.enqueue(host, kind, {'zoneId': zone.id, 'generation': generation}, f'history:{generation}')
    with store.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.id == task['id']).values(
            status='needs_attention', fence=attempt,
        ))
    return store.get_job(task['id'])


def prepare_fixture(store):
    repo, zone, recovery, _ = setup_zone(store)
    old1 = historical(store, zone, 'vps_one', 1)
    old2 = historical(store, zone, 'vps_one', 2, attempt=2)
    offsite = historical(store, zone, LEGACY_HOST, 2)
    instance = 'obs-mon-host-' + hashlib.sha256((zone.id + 'vps_one').encode()).hexdigest()[:24]
    witness = store.enqueue('vps_one', monitoring.HOST_KIND,
        {'zoneId': zone.id, 'generation': 3}, 'witness')
    succeeded(store, witness['id'], zoneId=zone.id, generation=3, instanceId=instance)
    native_task = 'dt_' + hashlib.sha256(
        (witness['id'] + 'apply-monitoring' + instance + '1').encode(),
    ).hexdigest()[:48]
    ensure_agent(store, 'vps_one')
    with store.engine.begin() as connection:
        connection.execute(update(agents).where(agents.c.host_id == 'vps_one').values(
            remote_identity=AGENT_ID, status='ready',
        ))
        connection.execute(update(hosts).where(hosts.c.id == 'vps_one').values(
            public=json.dumps({'agentUrl': 'http://10.77.0.1:1111'}),
        ))
    return repo, zone, recovery, [old1, old2], offsite, witness, native_task


def witness_proof(witness, old):
    return {
        'witnessOperationId': witness['id'],
        'blockers': [{'operationId': job['id'], 'lastAttempt': job['fence']} for job in old],
        'nativeFence': 3000001, 'observedAt': time.time(), 'activeComposeProcesses': 0,
        'sameRuntimeRoot': True, 'agentBootId': BOOT_ID, 'evidenceSha256': 'd' * 64,
    }


def fake_receipt_client(monkeypatch, task, *, boot=BOOT_ID):
    requests = []

    def handle(request):
        requests.append((request.method, request.url.host, request.url.path))
        assert request.method == 'GET' and request.url.host == '10.77.0.1'
        if request.url.path == '/v1/identity':
            return httpx.Response(200, json={
                'identity': AGENT_ID, 'bootId': boot, 'credentialGeneration': 1, 'status': 'ready',
            })
        assert request.url.path == '/v1/data/tasks/' + task
        return httpx.Response(200, json={'taskId': task, 'status': 'succeeded', 'result': {'applied': True}})

    def client(**kwargs):
        assert kwargs['trust_env'] is False and kwargs['follow_redirects'] is False
        return HTTPClient(**kwargs, transport=httpx.MockTransport(handle))

    monkeypatch.setattr(httpx, 'Client', client)
    return requests


def test_activation_binds_history_to_a_same_host_native_witness_and_preserves_audit(api, store, monkeypatch):
    repo, zone, recovery, old, offsite, witness, task = prepare_fixture(store)
    calls = fake_receipt_client(monkeypatch, task)
    base = f'/api/v1/observability/zones/{zone.id}'
    plan = {'expectedRevision': 1, 'recovery': recovery.model_dump()}
    desired = {**plan, 'ingestionMode': 'available-site', 'storageRecoveryOnly': True}
    assert api.put(base, json=desired).status_code == 409  # Original one-step admission remains strict.
    held = api.put(base + '/storage-recovery-hold', json=plan)
    assert held.status_code == 200, held.text
    status = held.json()
    assert api.get(base + '/storage-recovery-hold').json() == status
    assert api.put(base + '/storage-recovery-hold', json=plan).json() == status
    assert {row['operationId'] for row in status['blockers']} == {job['id'] for job in old}
    assert repo.one(zone.id).revision == 1 and len(repo.deployment_records(zone.id)) == 1
    assert recovery_staging.is_staged(store, zone.id)
    assert observability_dns.publish_observability_dns(store, {'host_id': 'vps_one'})['superseded']
    assert api.put(base, json=desired).status_code == 409
    desired['recoveryHoldId'] = status['hold']['id']
    assert api.put(base, json=desired).status_code == 409
    proof = witness_proof(witness, old)
    assert api.put(base, json={**desired, 'monitoringHostProofs': [
        {**proof, 'blockers': [{'operationId': offsite['id'], 'lastAttempt': 1}]},
    ]}).status_code == 409
    assert api.put(base, json={**desired, 'monitoringHostProofs': [
        {**proof, 'nativeFence': 2000002},
    ]}).status_code == 409
    assert calls == []
    activated = api.put(base, json={**desired, 'monitoringHostProofs': [proof]})
    assert activated.status_code == 200, activated.text
    assert len(calls) == 3 and all(method == 'GET' for method, _, _ in calls)
    assert repo.one(zone.id).revision == 2 and len(repo.deployment_records(zone.id)) == 2
    assert recovery_staging.is_staged(store, zone.id)
    assert api.get(base + '/storage-recovery-hold').json() is None
    assert all(store.get_job(job['id']) == job for job in [offsite, *old])


def test_exclusion_never_clears_a_full_config_or_central_job_offsite(store):
    repo, zone, recovery, _, _, _, _ = prepare_fixture(store)
    job = historical(store, zone, LEGACY_HOST, 1, kind=observability_dns.KIND)
    with pytest.raises(DomainError, match=job['id']):
        repo.prepare_recovery_hold(zone.id, recovery, 1, OPERATOR)
    assert repo.recovery_hold(zone.id) is None and not recovery_staging.is_staged(store)
    assert store.get_job(job['id']) == job


def test_cancel_is_cas_and_releases_only_the_pending_hold(store):
    repo, zone, recovery, *_ = prepare_fixture(store)
    hold = repo.prepare_recovery_hold(zone.id, recovery, 1, OPERATOR)['hold']
    with pytest.raises(DomainError, match='hold changed'):
        repo.cancel_recovery_hold(zone.id, 'obs_hold_' + '0' * 32, 1, OPERATOR)
    assert repo.recovery_hold(zone.id)['hold'] == hold
    repo.cancel_recovery_hold(zone.id, hold['id'], 1, OPERATOR)
    assert repo.recovery_hold(zone.id) is None and not recovery_staging.is_staged(store)
    assert repo.one(zone.id).revision == 1


def test_boot_change_or_missing_receipt_leaves_the_hold_intact(store, monkeypatch):
    repo, zone, recovery, old, _, witness, task = prepare_fixture(store)
    hold = repo.prepare_recovery_hold(zone.id, recovery, 1, OPERATOR)['hold']
    calls = fake_receipt_client(monkeypatch, task, boot='changed-boot')
    with pytest.raises(DomainError, match='receipt is unavailable'):
        repo.configure_with_recovery_proof(zone.id, recovery, 1,
            {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')}, hold['id'],
            [recovery_staging.MonitoringHostProof(**witness_proof(witness, old))], OPERATOR)
    assert calls == [('GET', '10.77.0.1', '/v1/identity')]
    assert repo.recovery_hold(zone.id)['hold'] == hold and repo.one(zone.id).revision == 1


def test_native_verification_and_activation_recheck_the_exact_claims(race_store, monkeypatch):
    store = race_store
    repo, zone, recovery, old, _, witness, task = prepare_fixture(store)
    hold = repo.prepare_recovery_hold(zone.id, recovery, 1, OPERATOR)['hold']
    proof = recovery_staging.MonitoringHostProof(**witness_proof(witness, old))
    placements = {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')}

    verify = recovery_staging.verify_native_witnesses

    def race_change(store, plan):
        verify(store, plan)
        with store.engine.begin() as connection:
            connection.execute(update(jobs).where(jobs.c.id == old[0]['id']).values(updated_at=time.time()))

    fake_receipt_client(monkeypatch, task)
    monkeypatch.setattr(recovery_staging, 'verify_native_witnesses', race_change)
    with pytest.raises(DomainError, match='witness changed'):
        repo.configure_with_recovery_proof(zone.id, recovery, 1, placements, hold['id'], [proof], OPERATOR)
    assert repo.one(zone.id).revision == 1 and repo.recovery_hold(zone.id)['hold'] == hold
    monkeypatch.setattr(recovery_staging, 'verify_native_witnesses', verify)
    assert repo.configure_with_recovery_proof(
        zone.id, recovery, 1, placements, hold['id'], [proof], OPERATOR,
    ).revision == 2


def test_noncanonical_port_and_live_authority_drift_fail_before_bearer_send(store, monkeypatch):
    repo, zone, recovery, old, _, witness, task = prepare_fixture(store)
    hold = repo.prepare_recovery_hold(zone.id, recovery, 1, OPERATOR)['hold']
    proof = recovery_staging.MonitoringHostProof(**witness_proof(witness, old))
    placements = {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')}
    calls = fake_receipt_client(monkeypatch, task)

    def activate():
        return repo.configure_with_recovery_proof(
            zone.id, recovery, 1, placements, hold['id'], [proof], OPERATOR,
        )

    def endpoint(port):
        with store.engine.begin() as connection:
            connection.execute(update(hosts).where(hosts.c.id == 'vps_one').values(
                public=json.dumps({'agentUrl': f'http://10.77.0.1:{port}'}),
            ))

    endpoint(30002)
    with pytest.raises(DomainError, match='receipt is unavailable'):
        activate()
    assert calls == []
    endpoint(1111)

    authority_reader = recovery_staging.witness_authority

    def enrollment_changes_after_first_get(connection, host_id, *, lock=False):
        authority = authority_reader(connection, host_id, lock=lock)
        if lock and calls:
            return (*authority[:-1], authority[-1] + 1)
        return authority

    monkeypatch.setattr(recovery_staging, 'witness_authority', enrollment_changes_after_first_get)
    with pytest.raises(DomainError, match='enrollment changed before receipt read'):
        activate()
    assert calls == [('GET', '10.77.0.1', '/v1/identity')]
    assert repo.recovery_hold(zone.id)['hold'] == hold and repo.one(zone.id).revision == 1


def successor_intent(repo, zone, recovery):
    hold = repo.prepare_recovery_hold(zone.id, recovery, 1, OPERATOR)['hold']
    request = recovery_staging.RecoveryInspectRequest(
        expectedRevision=1, nativeFence=2000001, observedAt=time.time(),
        activeComposeProcesses=0, sameRuntimeRoot=True, agentBootId=BOOT_ID, evidenceSha256='a' * 64,
    )
    intent = repo.request_recovery_inspect(zone.id, hold['id'], request, OPERATOR)
    return hold, request, intent


def test_held_inspection_is_audited_primary_only_and_timeout_reuses_native_task(store, monkeypatch):
    repo, zone, recovery, old, offsite, _, _ = prepare_fixture(store)
    hold, request, intent = successor_intent(repo, zone, recovery)
    assert repo.request_recovery_inspect(zone.id, hold['id'], request, OPERATOR) == intent
    with pytest.raises(DomainError, match='immutable'):
        repo.request_recovery_inspect(zone.id, hold['id'],
            request.model_copy(update={'nativeFence': 2000002}), OPERATOR)
    assert intent.fence == 2000003
    with store.engine.connect() as connection:
        audit = connection.execute(select(audit_events.c.details).where(
            audit_events.c.operation_id == intent.operationId,
            audit_events.c.action == 'observability.recovery-hold.inspect-requested',
        )).scalar_one()
    assert json.loads(audit)['taskId'] == intent.taskId and json.loads(audit)['nativeFence'] == intent.fence

    requests, native_tasks = [], {}

    def handle(message):
        requests.append((message.method, message.url.host, message.url.path))
        assert message.url.host == '10.77.0.1' and message.url.port == 1111
        if message.url.path == '/v1/identity':
            return httpx.Response(200, json={
                'identity': AGENT_ID, 'bootId': BOOT_ID, 'credentialGeneration': 1, 'status': 'ready',
            })
        if message.method == 'POST':
            assert message.url.path == '/v1/data/tasks'
            payload = json.loads(message.content)
            assert payload == {'taskId': intent.taskId, 'instanceId': intent.instanceId,
                               'fence': intent.fence, 'action': 'inspect', 'payload': '{}'}
            native_tasks[intent.taskId] = {'taskId': intent.taskId, 'status': 'queued', 'result': {}}
            raise httpx.ReadTimeout('Fixture lost the response after acceptance', request=message)
        assert message.url.path == '/v1/data/tasks/' + intent.taskId
        receipt = native_tasks.get(intent.taskId)
        return httpx.Response(200, json=receipt) if receipt else httpx.Response(404)

    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: HTTPClient(**kwargs, transport=httpx.MockTransport(handle)))
    claimed = store.claim('fixture-inspector')
    assert claimed['id'] == intent.operationId and claimed['host_id'] == 'vps_one'
    with pytest.raises(DomainError, match='floor reconciliation'):
        repo.cancel_recovery_hold(zone.id, hold['id'], 1, OPERATOR)
    with pytest.raises(DomainError, match='receipt is unavailable'):
        inspect_recovery_fence(store, claimed)
    assert store.finish(claimed, 'needs_attention', error=recovery_staging.INSPECT_RECEIPT_UNAVAILABLE)
    resume = recovery_staging.RecoveryInspectResume(expectedRevision=1, expectedAttempt=1,
        observedAt=time.time(), evidenceSha256='b' * 64)
    assert repo.resume_recovery_inspect(zone.id, hold['id'], resume, OPERATOR) == intent
    with pytest.raises(DomainError, match='not eligible to resume'):
        repo.resume_recovery_inspect(zone.id, hold['id'], resume, OPERATOR)
    retry = store.claim('fixture-retry-inspector')
    assert retry['id'] == intent.operationId and retry['fence'] == 2

    def finish_native(_):
        native_tasks[intent.taskId] = {'taskId': intent.taskId, 'status': 'succeeded',
            'result': {'services': [{'service': service, 'state': 'running'} for service in ('logs', 'metrics')]}}

    monkeypatch.setattr(recovery_inspect, 'sleep', finish_native)
    result = inspect_recovery_fence(store, retry)
    assert result['receiptStatus'] == 'succeeded' and result['workerScope'] == ['vps_one', 'vps_two']
    assert sum(method == 'POST' for method, _, _ in requests) == 1
    placements = {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')}
    with pytest.raises(DomainError, match='recent successful inspection'):
        repo.configure_with_recovery_proof(zone.id, recovery, 1, placements, hold['id'], [], OPERATOR)
    assert store.finish(retry, 'succeeded', result)
    with store.engine.connect() as connection:
        event = connection.scalar(select(audit_events.c.details).where(
            audit_events.c.operation_id == intent.operationId,
            audit_events.c.action == 'observability.recovery-hold.inspect-resumed',
        ))
    assert json.loads(event)['previousStatus'] == 'needs_attention'
    refreshing = repo.resume_recovery_inspect(zone.id, hold['id'], resume.model_copy(update={
        'expectedAttempt': 2, 'observedAt': time.time(),
    }), OPERATOR)
    assert refreshing.lookupOnly and refreshing.taskId == intent.taskId and refreshing.fence == intent.fence
    refresh = store.claim('fixture-refresh-receipt')
    assert refresh['id'] == retry['id'] and refresh['fence'] == 3
    assert store.finish(refresh, 'succeeded', inspect_recovery_fence(store, refresh))
    assert sum(method == 'POST' for method, _, _ in requests) == 1
    assert repo.configure_with_recovery_proof(zone.id, recovery, 1,
        placements, hold['id'], [], OPERATOR,
    ).revision == 2
    assert all(store.get_job(row['id']) == row for row in [offsite, *old])
    assert recovery_staging.is_staged(store, zone.id)
    from platform_backend.modules.vps.repository import settings
    with store.engine.connect() as connection:
        policy = connection.scalar(select(settings.c.value)
            .where(settings.c.key == 'observability-storage-recovery:' + zone.id))
    assert json.loads(policy)['monitoringHostFenceFloor'] == intent.fence


def test_held_inspection_rejects_rotated_enrollment_before_native_io(store, monkeypatch):
    repo, zone, recovery, *_ = prepare_fixture(store)
    hold, _, intent = successor_intent(repo, zone, recovery)
    with store.engine.begin() as connection:
        connection.execute(update(agents).where(agents.c.host_id == 'vps_one').values(credential_generation=2))
    calls = fake_receipt_client(monkeypatch, intent.taskId)
    claimed = store.claim('fixture-rotated-inspector')
    assert claimed['id'] == intent.operationId
    with pytest.raises(DomainError, match='enrollment changed after inspection intent'):
        inspect_recovery_fence(store, claimed)
    assert calls == [] and repo.recovery_hold(zone.id)['hold']['id'] == hold['id']


def test_unclaimed_inspection_can_be_cancelled_atomically(store):
    repo, zone, recovery, *history = prepare_fixture(store)
    hold, _, intent = successor_intent(repo, zone, recovery)
    repo.cancel_recovery_hold(zone.id, hold['id'], 1, OPERATOR)
    assert repo.recovery_hold(zone.id) is None
    assert store.get_job(intent.operationId)['status'] == 'cancelled'
    assert store.get_job(intent.operationId)['fence'] == 0
    assert store.claim('fixture-after-cancel') is None
    assert all(store.get_job(row['id']) == row for row in [history[1], *history[0]])


@pytest.mark.parametrize('scope', [None, frozenset({'vps_one'}), frozenset({'vps_one', 'vps_two', LEGACY_HOST})])
def test_held_inspection_rejects_nonexact_worker_scope(store, monkeypatch, scope):
    repo, zone, recovery, *_ = prepare_fixture(store)
    _, _, intent = successor_intent(repo, zone, recovery)
    store.config = replace(store.config, observability_reconcile_vps_ids=scope)
    calls = fake_receipt_client(monkeypatch, intent.taskId)
    with pytest.raises(DomainError, match='exact two-site worker scope'):
        inspect_recovery_fence(store, store.claim('fixture-wrong-scope'))
    assert calls == []


def test_inspection_api_records_a_plan_and_can_cancel_before_claim(api, store):
    repo, zone, recovery, *_ = prepare_fixture(store)
    base = f'/api/v1/observability/zones/{zone.id}/storage-recovery-hold'
    held = api.put(base, json={'expectedRevision': 1, 'recovery': recovery.model_dump()})
    assert held.status_code == 200
    path = base + '/' + held.json()['hold']['id']
    requested = api.post(path + '/inspect-witness', json={
        'expectedRevision': 1, 'nativeFence': 2000001, 'observedAt': time.time(),
        'activeComposeProcesses': 0, 'sameRuntimeRoot': True, 'agentBootId': BOOT_ID, 'evidenceSha256': 'a' * 64,
    })
    assert requested.status_code == 202, requested.text
    assert requested.headers['Cache-Control'] == 'no-store'
    assert 'authoritySha256' not in requested.json()
    assert api.get(base).json()['hold']['inspectWitness'] == requested.json()
    assert api.delete(path, params={'expectedRevision': 1}).status_code == 204
    assert store.get_job(requested.json()['operationId'])['status'] == 'cancelled'


def test_stale_inspection_cannot_post_or_activate(store, monkeypatch):
    repo, zone, recovery, *_ = prepare_fixture(store)
    hold, request, intent = successor_intent(repo, zone, recovery)
    monkeypatch.setattr(recovery_staging.time, 'time', lambda: request.observedAt + 301)
    sent = []

    def handle(message):
        sent.append(message.method)
        if message.url.path == '/v1/identity':
            return httpx.Response(200, json={
                'identity': AGENT_ID, 'bootId': BOOT_ID, 'credentialGeneration': 1, 'status': 'ready',
            })
        return httpx.Response(404)

    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: HTTPClient(**kwargs, transport=httpx.MockTransport(handle)))
    claimed = store.claim('fixture-expired-inspector')
    with pytest.raises(DomainError, match='observation is stale'):
        inspect_recovery_fence(store, claimed)
    assert sent == ['GET', 'GET']
    with store.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.id == intent.operationId).values(
            status='succeeded', updated_at=request.observedAt, result=json.dumps({
                'nativeTaskId': intent.taskId, 'plannedFence': intent.fence,
                'receiptStatus': 'succeeded', 'workerScope': ['vps_one', 'vps_two'],
            }),
        ))
    with pytest.raises(DomainError, match='recent successful inspection'):
        repo.configure_with_recovery_proof(zone.id, recovery, 1,
            {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')}, hold['id'], [], OPERATOR,
        )
    assert sent == ['GET', 'GET'] and repo.recovery_hold(zone.id) is not None


def test_held_primary_checks_existing_recovery_receipt_before_any_native_submission(store, monkeypatch):
    repo, zone, recovery, old, offsite, *_ = prepare_fixture(store)
    secondary = historical(store, zone, 'vps_two', 1)
    instance = recovery_staging.monitoring_instance(zone.id, 'vps_two')
    later = store.enqueue('vps_two', monitoring.HOST_KIND, {'zoneId': zone.id, 'generation': 2}, 'prior-secondary')
    succeeded(store, later['id'], zoneId=zone.id, generation=2, instanceId=instance)
    task = 'dt_' + hashlib.sha256((later['id'] + 'apply-monitoring' + instance + '1').encode()).hexdigest()[:48]
    ensure_agent(store, 'vps_two')
    with store.engine.begin() as connection:
        connection.execute(update(agents).where(agents.c.host_id == 'vps_two').values(
            remote_identity='secondary-agent', status='ready',
        ))
        connection.execute(update(hosts).where(hosts.c.id == 'vps_two').values(
            public=json.dumps({'agentUrl': 'http://10.77.0.5:1111'}),
        ))
    hold = repo.prepare_recovery_hold(zone.id, recovery, 1, OPERATOR)['hold']
    request = recovery_staging.RecoveryInspectRequest(
        expectedRevision=1, nativeFence=2000001, observedAt=time.time(),
        activeComposeProcesses=0, sameRuntimeRoot=True, agentBootId=BOOT_ID, evidenceSha256='a' * 64,
    )
    with pytest.raises(DomainError, match=secondary['id']):
        repo.request_recovery_inspect(zone.id, hold['id'], request, OPERATOR)
    secondary_proof = recovery_staging.MonitoringHostProof.model_validate({
        **witness_proof(later, [secondary]), 'nativeFence': 2000001, 'agentBootId': 'secondary-boot',
    })
    request = request.model_copy(update={'recoveryHostProofs': [secondary_proof]})
    intent = repo.request_recovery_inspect(zone.id, hold['id'], request, OPERATOR)
    assert intent.fence == 2000003 and [row[0] for row in intent.recoveryClaims] == [secondary['id']]
    calls = []
    secondary_receipt = None
    primary_receipt = None

    def handle(message):
        nonlocal primary_receipt
        host, path = message.url.host, message.url.path
        calls.append((host, message.method, path))
        assert host in ('10.77.0.1', '10.77.0.5')
        on_secondary = host == '10.77.0.5'
        if path == '/v1/identity':
            return httpx.Response(200, json={
                'identity': 'secondary-agent' if on_secondary else AGENT_ID,
                'bootId': 'secondary-boot' if on_secondary else BOOT_ID,
                'credentialGeneration': 1, 'status': 'ready',
            })
        if message.method == 'POST':
            assert not on_secondary and path == '/v1/data/tasks'
            primary_receipt = {'taskId': intent.taskId, 'status': 'succeeded',
                'result': {'services': [{'service': service, 'state': 'running'} for service in ('logs', 'metrics')]}}
            return httpx.Response(200, json=primary_receipt)
        assert path == '/v1/data/tasks/' + (task if on_secondary else intent.taskId)
        receipt = secondary_receipt if on_secondary else primary_receipt
        return httpx.Response(200, json=receipt) if receipt else httpx.Response(404)

    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: HTTPClient(**kwargs, transport=httpx.MockTransport(handle)))
    claimed = store.claim('fixture-primary-with-missing-recovery-receipt')
    with pytest.raises(DomainError, match='receipt is unavailable'):
        inspect_recovery_fence(store, claimed)
    assert all(method == 'GET' for _, method, _ in calls)
    assert store.retry(claimed, 0, 'INSPECT_RECEIPT_UNAVAILABLE')
    claimed = store.claim('fixture-primary-with-verified-recovery-receipt')
    secondary_receipt = {'taskId': task, 'status': 'succeeded', 'result': {'applied': True}}
    assert store.finish(claimed, 'succeeded', inspect_recovery_fence(store, claimed))
    placements = {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')}
    with pytest.raises(DomainError, match='exact held recovery claims'):
        repo.configure_with_recovery_proof(zone.id, recovery, 1, placements, hold['id'], [], OPERATOR)
    assert repo.configure_with_recovery_proof(zone.id, recovery, 1, placements, hold['id'],
        [secondary_proof], OPERATOR).revision == 2
    assert [(host, method, path) for host, method, path in calls if method == 'POST'] == [
        ('10.77.0.1', 'POST', '/v1/data/tasks'),
    ]
    assert all(store.get_job(row['id']) == row for row in [offsite, secondary, *old])


def test_recovery_hold_blocks_trace_put_only_on_the_recovery_vps(store):
    repo, zone, recovery, _ = setup_zone(store)
    calls = []

    @dataclass
    class Target:
        endpoint: str = 'fixture-endpoint'

    class Client:
        def __init__(self, _address, _token):
            self.closed = False

        def request(self, method, path, body=None):
            calls.append((method, path))
            return {'traceExpiresAt': 0, 'observedAt': 1}

        def close(self):
            self.closed = True

    get = ('GET', '/v1/system/observation')
    put = ('PUT', '/v1/telemetry/traces')

    def observe(host_id, expected):
        calls.clear()
        sample = worker_jobs.read_observation(store, store.host(host_id), Client, lambda: [Target()])
        assert sample['observedAt'] == 1
        assert calls == expected

    observe('vps_two', [get, put])
    hold = repo.prepare_recovery_hold(zone.id, recovery, 1, OPERATOR)['hold']
    observe('vps_one', [get, put])
    observe('vps_two', [get])
    observe(LEGACY_HOST, [get])
    repo.configure_with_recovery_proof(zone.id, recovery, 1,
        {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')}, hold['id'], [], OPERATOR,
    )
    observe('vps_one', [get, put])
    observe('vps_two', [get])


def test_recovery_hold_retains_journal_schedule_and_blocks_native_maintenance(store, monkeypatch):
    from platform_backend.modules.observability.backup_schedule import BackupSchedules, schedules
    from platform_backend.modules.observability.journal_backups import JournalBackups
    from platform_backend.modules.observability.repository import BUNDLE_VERSION

    repo, zone, recovery, _ = setup_zone(store)
    queued = store.enqueue('vps_one', 'observability.journal-backup', {'zoneId': zone.id}, 'before-hold')
    with pytest.raises(DomainError, match=queued['id']):
        repo.prepare_recovery_hold(zone.id, recovery, 1, OPERATOR)
    with store.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.id == queued['id']).values(status='cancelled'))
    with store.engine.begin() as connection:
        connection.execute(insert(schedules).values(zone_id=zone.id, site='primary',
            target=recovery.model_dump_json(), next_at=1))
    hold = repo.prepare_recovery_hold(zone.id, recovery, 1, OPERATOR)['hold']
    backups = JournalBackups(repo)
    with pytest.raises(DomainError, match='Journal maintenance is held'):
        backups.enqueue({'host_id': 'vps_one'}, 'observability.journal-backup', {'zoneId': zone.id}, 'held')

    def unexpected(*args):
        pytest.fail('A held schedule or maintenance operation reached the native path')

    monkeypatch.setattr(BackupSchedules, 'advance', unexpected)
    monkeypatch.setattr(observability_backups, 'active_host', unexpected)
    BackupSchedules(JournalBackups(repo)).tick(now=2)
    with store.engine.connect() as connection:
        assert connection.scalar(select(schedules.c.next_at)) == 1
    for kind, handler in [('observability.journal-backup', observability_backups.run_journal_job),
                          ('observability.journal-restore', observability_backups.run_journal_job),
                          ('observability.journal-prune', observability_backups.prune_journal_backup)]:
        with pytest.raises(DomainError, match='Journal maintenance is held'):
            handler(store, {'host_id': 'vps_two', 'kind': kind, 'input': json.dumps({'zoneId': zone.id})})

    placements = {'primary': store.host('vps_one'), 'recovery': store.host('vps_two')}
    repo.configure_with_recovery_proof(zone.id, recovery, 1, placements, hold['id'], [], OPERATOR)
    for row in repo.deployment_records(zone.id):
        with store.engine.connect() as connection:
            assert recovery_staging.journal_maintenance_paused(connection, zone.id)
        succeeded(store, row['job_id'], zoneId=zone.id, site=row['site'],
                  bundleVersion=BUNDLE_VERSION, ingestionMode='available-site')
    assert recovery_staging.is_staged(store, zone.id)
    recovery_staging.require_journal_maintenance(store, zone.id)
