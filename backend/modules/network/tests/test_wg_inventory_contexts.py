"""WG inventory may reuse only pair metadata held by this exact read."""
from concurrent.futures import ThreadPoolExecutor,TimeoutError
import threading
import pytest
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps import repository
from platform_backend.modules.network.transport_credentials import link_credentials
from .test_receipt_transactions import postgres_system
from .test_wg_forward_delivery import setup,issue
from .test_transport_delivery import CONTROL
from .test_egress_discovery import ADMIN


def prepared(system):
    service,w,_,_,policy,a=setup(system)
    values=[issue(service,w,policy,node=node,key='inventory-'+node) for node in ('ru1','de')]
    return service,w,a['ru1','de'],[system.store.get_job(v['operationId']) for v in values]


def test_wg_inventory_checks_shared_pair_once_but_each_new_authorization_is_fresh(postgres_system,monkeypatch):
    service,w,a,jobs=prepared(postgres_system);original=service.meta._checked_link_context;calls=[]
    def checked(c,link,incarnation):
        value=original(c,link,incarnation);calls.append(link);return value
    monkeypatch.setattr(service.meta,'_checked_link_context',checked)
    monkeypatch.setattr(service.service.secrets,'reveal',lambda *a,**k:pytest.fail('WG inventory read private material'))
    result=service.inventory(w)
    assert len([n for n in result['nodes'] if n['delivery'] and n['delivery']['current']])==2
    assert calls.count(a['id'])==1
    service.inventory(w);assert calls.count(a['id'])==2
    # The request-local reuse is not inherited by a job's I/O or final ACK guard.
    service.authorize_job(jobs[0]);service.authorize_job(jobs[0]);assert calls.count(a['id'])==4


@pytest.mark.parametrize('change',['agent','secret','new-intent'])
def test_wg_hint_snapshot_allows_mutations_but_fresh_authorization_and_next_read_reject_them(postgres_system,monkeypatch,change):
    service,w,a,jobs=prepared(postgres_system)
    if change=='secret':
        with postgres_system.store.engine.connect() as c:ref=c.scalar(select(link_credentials.c.client_id).where(link_credentials.c.link_id==a['id']))
        secret=service.service.secrets.get(ADMIN,ref)
    def mutate():
        if change=='agent':repository.update_agent(postgres_system.store,'de',desired_status='revoked')
        elif change=='secret':service.service.secrets.archive(ADMIN,ref,secret.revision)
        else:service.meta.transport.issue(CONTROL,a['id'],a['incarnation'],1,'newer-pair')
    first,release=threading.Event(),threading.Event();original=service.view;calls=[]
    def view(*args,**kw):
        result=original(*args,**kw);calls.append(True)
        if len(calls)==1:
            first.set();assert release.wait(5),'Inventory barrier not released'
        return result
    monkeypatch.setattr(service,'view',view)
    with ThreadPoolExecutor(max_workers=2) as pool:
        read=pool.submit(service.inventory,w)
        try:
            assert first.wait(5);negative=pool.submit(mutate)
            negative.result(2)
            # A consistent old hint is not current permission. Even while the
            # snapshot is paused, actual command authorization must see revoke.
            with pytest.raises(DomainError):service.authorize_job(jobs[0])
            release.set();result=read.result(5)
            assert len([n for n in result['nodes'] if n['delivery'] and n['delivery']['current']])==2
        finally:release.set()
    result=service.inventory(w)
    assert all(not n['delivery']['current'] for n in result['nodes'] if n['delivery'])
