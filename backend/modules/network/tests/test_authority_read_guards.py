"""Complete typed guards may share metadata reads; secret delivery stays exclusive."""
import pytest
from sqlalchemy import event
from platform_backend.infrastructure.database import authority_is_read
from .test_egress_discovery import system
from .test_transport_delivery import setup as transport_setup,CONTROL
from .test_relay_delivery import setup as relay_setup


@pytest.mark.parametrize('kind',['transport','relay'])
@pytest.mark.parametrize('read_keys',[False,True])
def test_full_authorization_uses_shared_rows_only_for_non_mutating_read(system,kind,read_keys):
    if kind=='transport':
        service,a=transport_setup(system)
        value=service.issue(CONTROL,a['id'],1,0,'shared-guard')
        job=system.store.get_job(value['operations'][0]['operationId'])
    else:
        service,a,w=relay_setup(system)
        value=service.issue(w,'ru1','proxy',None,0,'shared-guard')
        job=system.store.get_job(value['operationId'])
    locks=[];reads=[];writes=[]
    def before(connection,statement,multiparams,params,execution_options):
        lock=getattr(statement,'_for_update_arg',None)
        if lock is not None:
            locks.append((authority_is_read(connection),lock.read))
        if authority_is_read(connection):
            reads.append(statement)
            assert not (getattr(statement,'is_insert',False) or getattr(statement,'is_update',False) or getattr(statement,'is_delete',False))
        elif getattr(statement,'is_insert',False):writes.append(statement)
    event.listen(system.store.engine,'before_execute',before)
    try:authorized=service.authorize_job(job,read_keys=read_keys)
    finally:event.remove(system.store.engine,'before_execute',before)
    assert authorized.operation=='configure' and len(locks)>=4
    assert all(mode==shared for mode,shared in locks)
    if read_keys:
        assert not reads and writes # Audited private delivery remains exclusive.
        assert all(not shared for _,shared in locks)
    else:
        assert reads and not writes and authorized.command is None
        assert all(shared for _,shared in locks)
