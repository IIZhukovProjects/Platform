"""Actual concurrent receipt writes retain authority fencing and JSON integrity."""
import importlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from uuid import uuid4
import pytest
from sqlalchemy import create_engine, select, insert, update
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.control_routes import transaction
from platform_backend.modules.vps.repository import Store
from platform_backend.modules.network.tests.test_egress_discovery import system


@pytest.fixture
def postgres_system(tmp_path, monkeypatch):
    url = os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for real receipt concurrency')
    admin = create_engine(url)
    schema = 'receipts_' + uuid4().hex
    with admin.begin() as c:
        c.exec_driver_sql('CREATE SCHEMA ' + schema)
    scoped = admin.url.update_query_dict({'options': '-csearch_path=' + schema})
    module = importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    monkeypatch.setattr(module, 'Store', lambda _url, key, state_dir: Store(scoped, key, state_dir))
    fixture = module.system.__wrapped__(tmp_path)
    try:
        yield next(fixture)
    finally:
        fixture.close()
        with admin.begin() as c:
            c.exec_driver_sql('DROP SCHEMA ' + schema + ' CASCADE')
        admin.dispose()


@pytest.mark.parametrize('family', ['wg', 'relay'])
def test_independent_receipts_overlap_and_revoke_waits_for_both(postgres_system, monkeypatch, family):
    system = postgres_system
    if family == 'wg':
        from .test_wg_forward_delivery import setup, issue
        service, workload, _, _, policy, _ = setup(system)
        values = [issue(service, workload, policy, node=node, key='parallel-' + node) for node in ('ru1', 'de')]
        def receipt(job):
            return {**service.authorize_job(job).authority, 'status': 'configured', 'installedTuples': 0}
    else:
        from .test_relay_delivery import setup
        service, allocation, workload = setup(system)
        values = [service.issue(workload, 'ru1', 'proxy', None, 0, 'parallel-proxy'),
                  service.issue(workload, 'de', 'exit', allocation['id'], 0, 'parallel-exit')]
        def receipt(job):
            return {**service.authorize_job(job).authority, 'status': 'configured'}
    jobs = [system.store.get_job(v['operationId']) for v in values]
    receipts = [receipt(job) for job in jobs]
    entered = {job['id']: threading.Event() for job in jobs}
    release = {job['id']: threading.Event() for job in jobs}
    original = service.authorize
    def held(connection, job, **kwargs):
        value = original(connection, job, **kwargs)
        entered[job['id']].set()
        assert release[job['id']].wait(10), 'Receipt test did not release its barrier'
        return value
    monkeypatch.setattr(service, 'authorize', held)
    with ThreadPoolExecutor(max_workers=2) as acknowledgements, ThreadPoolExecutor(max_workers=1) as mutations:
        try:
            first = acknowledgements.submit(service.acknowledge, jobs[0], receipts[0])
            assert entered[jobs[0]['id']].wait(5)
            second = acknowledgements.submit(service.acknowledge, jobs[1], receipts[1])
            assert entered[jobs[1]['id']].wait(5), 'Independent receipt blocked on global authority'
            # A third authority reader does not wait for these unrelated ACKs.
            with transaction(system.store, read_authority=True) as c:
                assert c.scalar(select(1)) == 1
            negative = mutations.submit(system.workloads.repository.revoke, workload['id'])
            with pytest.raises(TimeoutError):
                negative.result(.2)
            release[jobs[0]['id']].set()
            assert first.result(5)['receipt'] == receipts[0]
            with pytest.raises(TimeoutError):
                negative.result(.2)
            release[jobs[1]['id']].set()
            assert second.result(5)['receipt'] == receipts[1]
            negative.result(5)
        finally:
            for event in release.values():
                event.set()
    monkeypatch.setattr(service, 'authorize', original)
    for job in jobs:
        with pytest.raises(DomainError):
            service.authorize_job(job)


def test_paired_transport_receipts_serialize_one_json_row_without_lost_ack(postgres_system, monkeypatch):
    from .test_transport_delivery import setup, CONTROL, jobs as paired_jobs
    from platform_backend.modules.network.transport_delivery import batches
    system = postgres_system
    service, allocation = setup(system)
    value = service.issue(CONTROL, allocation['id'], 1, 0, 'paired-row')
    jobs = paired_jobs(system, value)
    receipts = [{k: v for k, v in service.authorize_job(job).authority.items()
                 if k in ('nodeId', 'generation', 'revision', 'sequence', 'expiresAt')} |
                {'linkId': allocation['id'], 'status': 'configured'} for job in jobs]
    first_entered, second_entered, release = threading.Event(), threading.Event(), threading.Event()
    original = service.authorize
    def held(connection, job, **kwargs):
        result = original(connection, job, **kwargs)
        if job['id'] == jobs[0]['id']:
            first_entered.set()
            assert release.wait(10)
        else:
            second_entered.set()
        return result
    monkeypatch.setattr(service, 'authorize', held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(service.acknowledge, jobs[0], receipts[0])
            assert first_entered.wait(5)
            second = pool.submit(service.acknowledge, jobs[1], receipts[1])
            assert not second_entered.wait(.2)
            release.set()
            assert first.result(5)['receipt'] == receipts[0]
            assert second.result(5)['receipt'] == receipts[1]
        finally:
            release.set()
    monkeypatch.setattr(service, 'authorize', original)
    with system.store.engine.connect() as c:
        saved = json.loads(c.scalar(select(batches.c.acks).where(batches.c.id == value['id'])))
    assert set(saved) == {job['id'] for job in jobs}
    assert all(saved[job['id']]['receipt'] == receipt for job, receipt in zip(jobs, receipts))
    assert service.get(CONTROL, value['id'])['confirmed']


def test_same_job_conflicting_receipts_choose_one_immutable_winner(postgres_system):
    from .test_wg_forward_delivery import setup, issue
    from platform_backend.modules.network.wg_forward_delivery import intents
    service, workload, _, _, policy, _ = setup(postgres_system)
    value = issue(service, workload, policy)
    job = service.store.get_job(value['operationId'])
    authority = service.authorize_job(job).authority
    candidates = [{**authority, 'status': 'configured', 'installedTuples': count} for count in (0, 2)]
    started = threading.Barrier(2)
    def acknowledge(receipt):
        started.wait(5)
        try:
            return service.acknowledge(job, receipt)['receipt']
        except DomainError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(acknowledge, candidates))
    winners = [v for v in outcomes if v is not None]
    assert len(winners) == 1
    with service.store.engine.connect() as c:
        saved = json.loads(c.scalar(select(intents.c.ack).where(intents.c.id == value['id'])))
    assert saved['receipt'] == winners[0]
    assert service.acknowledge(job, winners[0])['receipt'] == winners[0]


def test_user_owned_receipt_blocks_logout_then_rejects_reuse(postgres_system, monkeypatch):
    from .test_transport_delivery import setup, jobs as paired_jobs
    from platform_backend.modules.identity.permissions import Principal
    from platform_backend.modules.identity.repository import users, sessions, IdentityRepository
    system = postgres_system
    service, allocation = setup(system)
    now = time.time()
    with system.store.engine.begin() as c:
        c.execute(insert(users).values(id='receipt-owner', name='Owner', status='active', is_admin=True, created_at=now, revision=1))
        c.execute(insert(sessions).values(id='receipt-session', user_id='receipt-owner', token_hash='receipt-session-hash', csrf='test', created_at=now, expires_at=now+3600, last_seen_at=now, revoked=False))
    actor = Principal('receipt-owner', True, session_id='receipt-session')
    value = service.issue(actor, allocation['id'], 1, 0, 'owned-receipt')
    job = paired_jobs(system, value)[0]
    authority = service.authorize_job(job).authority
    receipt = {k: v for k, v in authority.items() if k in ('nodeId', 'generation', 'revision', 'sequence', 'expiresAt')} | {'linkId': allocation['id'], 'status': 'configured'}
    entered, release = threading.Event(), threading.Event()
    original = service.authorize
    def held(connection, job, **kwargs):
        result = original(connection, job, **kwargs)
        entered.set()
        assert release.wait(10)
        return result
    monkeypatch.setattr(service, 'authorize', held)
    def logout():
        with IdentityRepository(system.store.engine).transaction() as records:
            records.connection.execute(update(sessions).where(sessions.c.id == 'receipt-session').values(revoked=True))
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            ack = pool.submit(service.acknowledge, job, receipt)
            assert entered.wait(5)
            negative = pool.submit(logout)
            with pytest.raises(TimeoutError):
                negative.result(.2)
            release.set()
            assert ack.result(5)['receipt'] == receipt
            negative.result(5)
        finally:
            release.set()
    monkeypatch.setattr(service, 'authorize', original)
    with pytest.raises(DomainError, match='session'):
        service.acknowledge(job, receipt)
