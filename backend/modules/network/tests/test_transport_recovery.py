"""Maintenance cannot invent ACKs, stale-authority retries or unknown-action recovery."""
from copy import deepcopy
import hashlib,time
import pytest
from sqlalchemy import select,update
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.state_repository import audit_events
from platform_backend.modules.network.transport_recovery import resume_never_submitted
from .test_receipt_transactions import postgres_system
from .test_transport_controller import controller,issue
from .test_egress_discovery import ADMIN


def pending(system):
    c,a,w,_=controller(system);value=issue(c,a,w);e={'jobs':[],'native':{}}
    for op in value['operations']:
        with system.store.engine.begin() as db:
            db.execute(update(repository.jobs).where(repository.jobs.c.id==op['operationId']).values(status='needs_attention',error='DomainError',owner='old-owner',fence=1,lease_until=0,result='{}'))
            job=db.execute(select(repository.jobs).where(repository.jobs.c.id==op['operationId'])).mappings().one()
        identity='itrans_'+hashlib.sha256(job['id'].encode()).hexdigest()[:48]
        e['jobs'].append({'id':job['id'],'nodeId':job['host_id'],'owner':job['owner'],'fence':job['fence'],'updatedAt':job['updated_at'],'errorCode':'DomainError','batchId':value['id'],'linkId':a['id'],'sequence':value['sequence']})
        e['native'][job['host_id']]={'observedAt':time.time(),'nativeStateDirVerifiedFromRunningProcess':True,'previousDatabasePathMatches':True,'features':['internet-transport-v1'],'jobs':[{'id':job['id'],'nodeId':job['host_id'],'nativeId':identity,'nativeStatus':'not-submitted','ownedFloor':None}]}
    return c,a,w,value,e


def test_verified_same_id_recovery_is_atomic_audited_and_never_acks(postgres_system):
    s=postgres_system;c,a,w,v,e=pending(s)
    result=resume_never_submitted(s.store,ADMIN,e,service=c.delivery)
    assert result['sameImmutableTaskIds'] and not result['nativeAckWritten']
    for previous in e['jobs']:
        row=s.store.get_job(previous['id']);assert row['status']=='queued' and row['owner'] is None and row['fence']==previous['fence']
    assert not c.status(w,v['id'])['confirmed']
    with s.store.engine.connect() as db:
        audit=db.execute(select(audit_events).where(audit_events.c.action=='internet.transport.recovery.requeued')).mappings().all()
        assert len(audit)==2 and {a['operation_id'] for a in audit}==set(result['operationIds'])
    with pytest.raises(DomainError):resume_never_submitted(s.store,ADMIN,e,service=c.delivery)


@pytest.mark.parametrize('bad',['stale','native-running','native-failed','native-succeeded','identity','capability','installed','fence','owner','error','batch','sequence','agent','config','expired'])
def test_ambiguous_stale_or_changed_evidence_cannot_requeue_any_job(postgres_system,bad):
    s=postgres_system;c,a,w,v,e=pending(s);first=e['jobs'][0];node=e['native'][first['nodeId']];proof=node['jobs'][0]
    if bad=='stale':node['observedAt']-=121
    elif bad.startswith('native-'):proof['nativeStatus']=bad.split('-',1)[1]
    elif bad=='identity':proof['nativeId']='itrans_'+'f'*48
    elif bad=='capability':node['features']=[]
    elif bad=='installed':proof['ownedFloor']=[v['generation'],v['revision'],v['sequence']]
    elif bad=='fence':first['fence']+=1
    elif bad=='owner':first['owner']='another-owner'
    elif bad=='error':
        with s.store.engine.begin() as db:db.execute(update(repository.jobs).where(repository.jobs.c.id==first['id']).values(error='RECEIPT_WAIT_EXPIRED'))
    elif bad=='batch':first['batchId']='another-batch'
    elif bad=='sequence':first['sequence']+=1
    elif bad=='agent':repository.update_agent(s.store,first['nodeId'],desired_status='revoked')
    elif bad=='config':s.service.configure(ADMIN,s.config,1,'changed-recovery-scope')
    elif bad=='expired':
        for native in e['native'].values():native['observedAt']=v['expiresAt']
        with pytest.raises(DomainError):resume_never_submitted(s.store,ADMIN,e,clock=lambda:v['expiresAt'],service=c.delivery)
        return
    with pytest.raises(DomainError):resume_never_submitted(s.store,ADMIN,e,service=c.delivery)
    for previous in e['jobs']:assert s.store.get_job(previous['id'])['status']=='needs_attention'


def test_recovery_requires_operator_permissions(postgres_system):
    s=postgres_system;c,a,w,v,e=pending(s)
    with pytest.raises(DomainError):resume_never_submitted(s.store,Principal('unprivileged',False),e,service=c.delivery)
