"""Known negative receipt ages must not queue for live credential authority."""
from concurrent.futures import ThreadPoolExecutor,TimeoutError
import json,time
import pytest
from sqlalchemy import select,update
from platform_backend.modules.vps.control_routes import transaction
from platform_backend.modules.network.transport_delivery import probes
from platform_backend.modules.network.transport_credentials import link_credentials
from platform_backend.modules.secrets.repository import SecretRecords
from .test_receipt_transactions import postgres_system
from .test_transport_delivery import setup,CONTROL,Native,apply_all


def prepared(system):
    clock=[time.time()];delivery,a=setup(system,clock)
    issued=delivery.issue(CONTROL,a['id'],1,0,'negative-age');native=Native(delivery)
    apply_all(system,delivery,issued,native)
    probe=delivery.probe(CONTROL,issued['id'],'negative-age-probe');apply_all(system,delivery,probe,native,True)
    def view():
        with transaction(system.store,read_authority=True) as c:
            return delivery.view(c,delivery.row(c,issued['id']))
    assert view()['healthyUntil']>clock[0]
    return delivery,clock,issued,probe,view


def test_expired_health_returns_negative_while_unrelated_catalog_writer_is_held(postgres_system):
    service,clock,issued,probe,view=prepared(postgres_system);clock[0]+=31
    with postgres_system.store.engine.connect() as writer,ThreadPoolExecutor(max_workers=1) as pool:
        writer.exec_driver_sql('SELECT pg_advisory_xact_lock(721411)')
        future=pool.submit(view)
        try:assert future.result(2)['healthyUntil'] is None
        finally:writer.rollback()
        assert future.result(5)['healthyUntil'] is None


@pytest.mark.parametrize('bad',[None,True,'123',float('inf'),float('nan')])
def test_malformed_measurement_age_cannot_trigger_authority_or_positive_health(postgres_system,bad):
    service,clock,issued,probe,view=prepared(postgres_system)
    with postgres_system.store.engine.begin() as c:
        row=c.execute(select(probes).where(probes.c.id==probe['probe']['id'])).mappings().one()
        acks=json.loads(row['acks']);next(iter(acks.values()))['receipt']['checkedAt']=bad
        c.execute(update(probes).where(probes.c.id==row['id']).values(acks=json.dumps(acks)))
    with postgres_system.store.engine.connect() as writer,ThreadPoolExecutor(max_workers=1) as pool:
        writer.exec_driver_sql('SELECT pg_advisory_xact_lock(721411)');future=pool.submit(view)
        try:assert future.result(2)['healthyUntil'] is None
        finally:writer.rollback()
        assert future.result(5)['healthyUntil'] is None


def test_fresh_age_still_waits_for_current_credentials_and_sees_revocation(postgres_system):
    service,clock,issued,probe,view=prepared(postgres_system)
    with postgres_system.store.engine.connect() as writer,ThreadPoolExecutor(max_workers=1) as pool:
        writer.exec_driver_sql('SELECT pg_advisory_xact_lock(721411)')
        ref=writer.scalar(select(link_credentials.c.carrier_id))
        future=pool.submit(view)
        try:
            with pytest.raises(TimeoutError):future.result(.2)
            records=SecretRecords(writer);secret=records.one(ref);records.save(secret.model_copy(update={'status':'archived'}));writer.commit()
            assert future.result(5)['healthyUntil'] is None
        finally:writer.rollback()


def test_expiry_during_full_authority_check_is_still_negative(postgres_system,monkeypatch):
    service,clock,issued,probe,view=prepared(postgres_system)
    original=service.authority;calls=[]
    def expire(*args,**kw):
        value=original(*args,**kw);calls.append(True);clock[0]+=31;return value
    monkeypatch.setattr(service,'authority',expire)
    assert view()['healthyUntil'] is None and calls


def test_fresh_age_alone_cannot_bypass_exact_receipt_or_live_authority(postgres_system,monkeypatch):
    service,clock,issued,probe,view=prepared(postgres_system)
    with postgres_system.store.engine.begin() as c:
        row=c.execute(select(probes).where(probes.c.id==probe['probe']['id'])).mappings().one()
        acks=json.loads(row['acks']);next(iter(acks.values()))['receipt']['nodeId']='forged-node'
        c.execute(update(probes).where(probes.c.id==row['id']).values(acks=json.dumps(acks)))
    original=service.authority;calls=[]
    def checked(*args,**kw):calls.append(True);return original(*args,**kw)
    monkeypatch.setattr(service,'authority',checked)
    assert view()['healthyUntil'] is None and calls
