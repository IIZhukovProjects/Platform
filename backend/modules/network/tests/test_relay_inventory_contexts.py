"""One read may reuse only metadata whose mutation barriers it still holds."""
from concurrent.futures import ThreadPoolExecutor,TimeoutError
from copy import deepcopy
import time
import pytest
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.control_routes import transaction
from platform_backend.modules.vps import repository
from platform_backend.modules.network.relay_delivery import _ReadLinkContexts
from platform_backend.modules.network.transport_credentials import deliveries,link_credentials
from .test_receipt_transactions import postgres_system
from .test_relay_delivery import setup
from .test_transport_delivery import CONTROL
from .test_egress_discovery import ADMIN


def test_inventory_checks_each_available_pair_once_without_private_key_reads(postgres_system,monkeypatch):
    system=postgres_system;relay,a,w=setup(system)
    relay.issue(w,'ru1','proxy',None,0,'cache-proxy')
    relay.issue(w,'de','exit',a['id'],0,'cache-exit')
    original=relay._checked_link_context;calls=[]
    def checked(c,link,incarnation):
        value=original(c,link,incarnation);calls.append(link);return value
    monkeypatch.setattr(relay,'_checked_link_context',checked)
    monkeypatch.setattr(relay.secrets,'reveal',lambda *a,**k:pytest.fail('Inventory revealed a private key'))
    result=relay.inventory(w)
    assert calls.count(a['id'])==1
    assert any(item['role']=='proxy' and item['delivery']['current'] for item in result['components'] if item['delivery'])
    # A subsequent HTTP read must revalidate this pair, even on the same object.
    relay.inventory(w);assert calls.count(a['id'])==2


def test_reuse_keeps_original_expiry_isolates_results_and_cannot_cross_transactions(postgres_system):
    system=postgres_system;relay,a,_=setup(system);now=[time.time()]
    relay.clock=lambda:now[0];relay.transport.clock=lambda:now[0];relay.transport.credentials.clock=lambda:now[0]
    with transaction(system.store,read_authority=True) as c:
        read=_ReadLinkContexts(relay,c);expected=read(c,a['id'],1)
        changed=read(c,a['id'],1);changed['de']['address']='192.0.2.200'
        assert read(c,a['id'],1)==expected
        with pytest.raises(DomainError):read(c,a['id'],True)
        until=c.scalar(select(deliveries.c.intent).where(deliveries.c.link_id==a['id']).order_by(deliveries.c.sequence.desc()).limit(1))
        import json
        now[0]=json.loads(until)['expiresAt']
        with pytest.raises(DomainError,match='expired'):read(c,a['id'],1)
    with transaction(system.store,read_authority=True) as c:
        with pytest.raises(ValueError,match='outlive'):read(c,a['id'],1)


@pytest.mark.parametrize('change',['agent','secret','new-intent'])
def test_pair_reuse_holds_real_mutation_barriers_and_next_read_sees_change(postgres_system,change):
    system=postgres_system;relay,a,_=setup(system)
    if change=='secret':
        with system.store.engine.connect() as c:
            ref=c.scalar(select(link_credentials.c.client_id).where(link_credentials.c.link_id==a['id']))
        secret=relay.secrets.get(ADMIN,ref)
    def mutate():
        if change=='agent':repository.update_agent(system.store,'de',desired_status='revoked')
        elif change=='secret':relay.secrets.archive(ADMIN,ref,secret.revision)
        else:relay.transport.issue(CONTROL,a['id'],a['incarnation'],1,'newer-unconfirmed')
    # Always release the lock before waiting on a failed assertion/future.
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction(system.store,read_authority=True) as c:
            read=_ReadLinkContexts(relay,c);expected=deepcopy(read(c,a['id'],a['incarnation']))
            future=pool.submit(mutate)
            with pytest.raises(TimeoutError):future.result(.2)
            assert read(c,a['id'],a['incarnation'])==expected
        future.result(5)
    with transaction(system.store,read_authority=True) as c:
        with pytest.raises(DomainError):_ReadLinkContexts(relay,c)(c,a['id'],a['incarnation'])
