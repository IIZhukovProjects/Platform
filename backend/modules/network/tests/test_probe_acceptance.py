"""Probe creation can acknowledge its durable outbox without health projection."""
import json
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select

from platform_backend.common.errors import DomainError
from platform_backend.modules.vps import repository
from .test_transport_credentials import system
from .test_transport_controller import controller, issue
from .test_transport_delivery import Native as DataNative, apply_all
from .test_relay_delivery import setup as relay_setup, Native as RelayNative, run


@pytest.fixture(autouse=True)
def probe_backend(monkeypatch):
    """Use isolated PostgreSQL schemas when explicitly requested by QA."""
    url=os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not url:
        yield
        return
    from . import test_egress_discovery as fixture
    admin=create_engine(url); schema='probe_acceptance_'+uuid4().hex; engines=[]
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    original=fixture.Store
    def store(database, key, state_dir):
        assert database.startswith('sqlite:///') and database.endswith('/platform.sqlite')
        value=original(admin.url.update_query_dict({'options':'-csearch_path='+schema}), key, state_dir)
        engines.append(value.engine)
        return value
    monkeypatch.setattr(fixture,'Store',store)
    try:yield
    finally:
        for engine in engines:engine.dispose()
        with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()


def configured(system, plane):
    if plane=='transport':
        controller_service, allocation, workload, authorization=controller(system)
        value=issue(controller_service, allocation, workload)
        service=controller_service.delivery
        apply_all(system, service, value, DataNative(service))
        submit=lambda key, accepted:controller_service.status(workload, value['id'],
            probe_key=key, accepted_only=accepted)
        path='/api/v1/network/internet/controller/transports/deliveries/'+value['id']+'/probes'
    else:
        service, allocation, _=relay_setup(system)
        workload, authorization=system.identity('ru1','svc-vpn')
        value=service.issue(workload, 'ru1', 'proxy', None, 0, 'configured')
        run(system, service, value, RelayNative(service))
        submit=lambda key, accepted:service.probe(workload, value['id'], key, accepted_only=accepted)
        path='/api/v1/network/internet/controller/relays/deliveries/'+value['id']+'/probes'
    return service, value, workload, authorization, submit, path


def job_count(system):
    with system.store.engine.connect() as c:
        return c.scalar(select(func.count()).select_from(repository.jobs))


@pytest.mark.parametrize('plane',['transport','relay'])
def test_accepted_probe_is_durable_idempotent_and_skips_health_projection(system, monkeypatch, plane):
    service, value, workload, _, submit, _=configured(system, plane)
    before=job_count(system)
    monkeypatch.setattr(service, 'view', lambda *args:pytest.fail('Full health projection under probe creation lock'))
    ack=submit('accepted', True)
    assert set(ack)=={'protocol','status','probeId','deliveryId','issuedAt','expiresAt','operations'}
    assert ack['protocol']=='probe-accepted-v1' and ack['status']=='accepted'
    assert ack['deliveryId']==value['id']
    assert 0<ack['expiresAt']-ack['issuedAt']<=120
    assert len(ack['operations'])==(2 if plane=='transport' else 1)
    assert job_count(system)==before+len(ack['operations'])
    for operation in ack['operations']:
        assert set(operation)=={'nodeId','operationId'}
        job=system.store.get_job(operation['operationId'])
        assert job['kind']=='internet.'+plane+'.dispatch'
        assert job['status']=='queued'
        assert json.loads(job['input'])['probeId']==ack['probeId']
    assert submit('accepted', True)==ack
    assert job_count(system)==before+len(ack['operations'])
    # A shorter acknowledgment does not bypass current workload revocation.
    system.workloads.repository.revoke(workload['id'])
    with pytest.raises(DomainError):submit('accepted', True)
    assert job_count(system)==before+len(ack['operations'])


@pytest.mark.parametrize('plane',['transport','relay'])
def test_real_probe_api_opt_in_preserves_full_default_and_workload_auth(system, monkeypatch, plane):
    _, value, _, authorization, _, path=configured(system, plane)
    from platform_backend.app import create_app
    app=create_app(system.store, 'operator-test-token')
    monkeypatch.setattr(app.state.internet_egress, 'catalog', system.service.catalog)
    headers={'Authorization':authorization,'Idempotency-Key':'same-probe'}
    with TestClient(app,client=('127.0.0.1',50000)) as http:
        response=http.post(path+'?receipt=accepted',headers=headers)
        assert response.status_code==202,response.text
        assert response.headers['cache-control']=='no-store'
        ack=response.json()
        assert ack['protocol']=='probe-accepted-v1' and ack['deliveryId']==value['id']
        full=http.post(path,headers=headers)
        assert full.status_code==202,full.text
        assert full.json()['probe']['id']==ack['probeId']
        assert 'healthyUntil' in full.json() and 'healthyUntil' not in ack
        before=job_count(system)
        assert http.post(path+'?receipt=unknown',headers=headers).status_code==422
        assert http.post(path+'?receipt=accepted',headers={'Idempotency-Key':'anonymous'}).status_code==401
        assert http.post(path+'?receipt=accepted',headers={'Authorization':'Bearer operator-test-token',
            'Idempotency-Key':'operator'}).status_code==401
        assert job_count(system)==before


@pytest.mark.parametrize('plane',['transport','relay'])
def test_acknowledgment_reduces_sql_inside_creation_transaction(system, record_property, plane):
    _, _, _, _, submit, _=configured(system, plane)
    counts=[]
    def query(*args):counts.append(1)
    event.listen(system.store.engine, 'before_cursor_execute', query)
    try:
        full=submit('full-count', False); full_count=len(counts); counts.clear()
        ack=submit('accepted-count', True); accepted_count=len(counts)
    finally:event.remove(system.store.engine, 'before_cursor_execute', query)
    assert full['probe']['id']!=ack['probeId']
    assert 0<accepted_count<full_count
    record_property('plane',plane)
    record_property('dialect',system.store.engine.dialect.name)
    record_property('fullSqlStatements',full_count)
    record_property('acceptedSqlStatements',accepted_count)
