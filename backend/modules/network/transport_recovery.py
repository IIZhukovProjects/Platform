"""Privileged maintenance recovery of a verified never-submitted configure job.

This is not a public RPC and must receive freshly collected canonical native
journal evidence from the operator's pinned host channel. It never issues a new
intent or marks a native action successful. The ordinary worker reuses the same
immutable task ID and revalidates authority before every network boundary.
"""
import hashlib
import json
import time
from sqlalchemy import insert, select, update
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import authority_read_scope, authority_advisory_lock
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.state_repository import audit_events
from .transport_delivery import KIND, service_for_store


def resume_never_submitted(store, actor, evidence, *, clock=time.time, service=None):
    for permission in ('network.internet.manage','vps.agent.manage','vps.prepare'):
        actor.require(permission)
    observed=evidence.get('jobs')
    if not isinstance(observed,list) or not 1<=len(observed)<=16 or len({v['id'] for v in observed})!=len(observed):
        raise DomainError('invalid_input','Bounded distinct configure operations required')
    proofs={j['id']:(node,j) for node in evidence['native'].values() for j in node['jobs']}
    if set(proofs)!={j['id'] for j in observed}:
        raise DomainError('conflict','Exact native evidence is required for every operation')
    service=service or service_for_store(store)
    if service.store is not store:raise DomainError('forbidden','Recovery authority must use the same store')
    with store.engine.connect() as c, c.begin():
        with authority_read_scope(c,True):
            if c.dialect.name=='sqlite':c.exec_driver_sql('BEGIN IMMEDIATE')
            authority_advisory_lock(c,721430)
            authority_advisory_lock(c,721411)
            rows={v['id']:dict(v) for v in c.execute(select(repository.jobs).where(repository.jobs.c.id.in_(proofs)).order_by(repository.jobs.c.id).with_for_update()).mappings()}
            if len(rows)!=len(observed):raise DomainError('not_found','Configure operation not found')
            checked=[]
            for previous in observed:
                row=rows[previous['id']];node,proof=proofs[row['id']];now=clock()
                if (row['kind']!=KIND or row['status']!='needs_attention' or row['error'] not in ('DomainError','unavailable') or row['error']!=previous['errorCode']
                        or row['actor_user_id'] is not None or row['actor_session_id'] is not None
                        or json.loads(row['result'] or '{}')!={}
                        or any(row[key]!=previous[source] for key,source in (('host_id','nodeId'),('fence','fence'),('owner','owner'),('updated_at','updatedAt')))):
                    raise DomainError('conflict','Operation changed or is not an eligible preflight failure')
                identity='itrans_'+hashlib.sha256(row['id'].encode()).hexdigest()[:48]
                if (not node.get('nativeStateDirVerifiedFromRunningProcess') or not node.get('previousDatabasePathMatches')
                        or not 0<=now-node['observedAt']<=120 or proof.get('nativeStatus')!='not-submitted'
                        or 'internet-transport-v1' not in node.get('features',[])
                        or proof.get('nodeId')!=row['host_id'] or proof.get('nativeId')!=identity):
                    raise DomainError('conflict','Fresh canonical absence evidence required')
                # Same connection: never request a second checkout while holding
                # this job's exclusive row lock. No key material is revealed.
                authorized,_,probe=service.authorize(c,row,read_keys=False)
                authority=authorized.authority
                if authorized.operation!='configure' or probe is not None or authority['expiresAt']<=now+120:
                    raise DomainError('conflict','Current live configure authority required')
                owned=proof.get('ownedFloor')
                if owned is not None and tuple(owned)>=(authority['generation'],authority['revision'],authority['sequence']):
                    raise DomainError('conflict','Native installed authority already reached this configure intent')
                body=json.loads(row['input'])
                if body['batchId']!=previous['batchId'] or authority['allocation']['id']!=previous['linkId'] or authority['sequence']!=previous['sequence']:
                    raise DomainError('conflict','Configure intent differs from collected evidence')
                checked.append(row)
            now=clock()
            for row in checked:
                c.execute(update(repository.jobs).where(repository.jobs.c.id==row['id']).values(
                    status='queued',owner=None,lease_until=0,updated_at=now,error='VERIFIED_NATIVE_NOT_SUBMITTED'))
                c.execute(insert(audit_events).values(id=repository.identifier('audit'),host_id=row['host_id'],
                    action='internet.transport.recovery.requeued',actor=actor.user_id,operation_id=row['id'],created_at=now,
                    details=json.dumps({'reason':'verified-native-not-submitted','priorFence':row['fence'],'sameImmutableTaskId':True})))
    return {'operationIds':[v['id'] for v in checked],'sameImmutableTaskIds':True,'nativeAckWritten':False}
