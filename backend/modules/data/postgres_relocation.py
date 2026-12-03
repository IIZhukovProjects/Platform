"""Offline adoption of a promoted, retained single PostgreSQL managed instance.

Not an HTTP route. The authorized coordinator must already have quiesced writers,
fenced the source and installed/verified the retained target runtime. This step
verifies the database reached by THIS transaction, then atomically adopts catalog
metadata. It never creates volumes, edits backup policies or makes network calls.
"""

import hashlib
import json
from ipaddress import IPv4Address,IPv4Network
from pydantic import BaseModel,ConfigDict,Field,StrictInt,model_validator
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from .models import InfrastructureJob
from .repository import infra_jobs,now
from .infra_repository import public_job


class RetainedPostgresMove(BaseModel):
    model_config=ConfigDict(extra='forbid',frozen=True,revalidate_instances='always')
    operationId:str=Field(pattern=r'^dij_[a-f0-9]{32}$')
    clusterId:str=Field(min_length=1,max_length=128)
    clusterRevision:StrictInt=Field(ge=1)
    clusterGeneration:StrictInt=Field(ge=0,lt=(2**63-1)//1000000-1)
    nodeId:str=Field(min_length=1,max_length=128)
    instanceId:str=Field(min_length=1,max_length=128)
    nodeHash:str=Field(pattern=r'^[a-f0-9]{64}$')
    connectionHashes:dict[str,str]
    targetVpsId:str=Field(min_length=1,max_length=128)
    targetAddress:str
    targetPort:StrictInt=Field(ge=28000,lt=58000)
    systemIdentifier:str=Field(pattern=r'^[1-9][0-9]{0,19}$')
    sourceTimeline:StrictInt=Field(ge=1)
    promotedTimeline:StrictInt=Field(ge=2,lt=2**32)

    @model_validator(mode='after')
    def valid_target(self):
        import re
        ip=IPv4Address(self.targetAddress)
        if (not any(ip in IPv4Network(c) for c in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16'))
                or (self.targetPort-28000)%32!=0 or int(self.systemIdentifier)>=2**64 or self.promotedTimeline<=self.sourceTimeline
                or not self.connectionHashes or any(not re.fullmatch(r'[a-f0-9]{64}',v) for v in self.connectionHashes.values())):
            raise ValueError('Invalid retained PostgreSQL relocation target')
        return self


def digest(value):
    payload=value.model_dump(mode='json') if hasattr(value,'model_dump') else value
    return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def _verify_target(connection,plan):
    if connection.dialect.name!='postgresql':raise DomainError('unavailable','Relocation requires the actual promoted PostgreSQL')
    row=connection.exec_driver_sql("SELECT pg_catalog.pg_is_in_recovery(),system_identifier::text,timeline_id,pg_catalog.current_database() FROM pg_catalog.pg_control_system(),pg_catalog.pg_control_checkpoint()").one()
    if row[0] is not False or row[1]!=plan.systemIdentifier or row[2]!=plan.promotedTimeline:
        raise DomainError('conflict','Connected PostgreSQL has not proved the planned promotion')
    return row[3]


def adopt(service,principal,plan):
    plan=RetainedPostgresMove.model_validate(plan).model_copy(deep=True)
    principal.require('data.placement.approve')
    fingerprint=digest(plan)
    with service.repository.transaction() as records:
        cluster=service._visible(principal,records,plan.clusterId,'data.cluster.manage')
        # Query this same connection, never trust an HTTP/cached target proof or
        # acquire another connection while the catalog authority lock is held.
        database=_verify_target(records.connection,plan)
        internal=[r for r in records.catalog.all('resources') if r.platformInternal and r.kind=='postgresql-database' and r.name==database]
        if len(internal)!=1 or internal[0].clusterId!=plan.clusterId:
            raise DomainError('conflict','Connected database is not the assigned internal control resource')
        nodes=[n for n in records.all('nodes') if n.clusterId==cluster.id]
        connections=[c for c in records.catalog.all('connections') if c.clusterId==cluster.id]
        old=records.connection.execute(select(infra_jobs.c.payload).where(infra_jobs.c.id==plan.operationId)).scalar_one_or_none()
        if old:
            receipt=json.loads(old)
            if (receipt.get('digest')!=fingerprint or receipt.get('action')!='apply'
                    or receipt.get('actorId')!=principal.user_id or receipt.get('status')!='succeeded'):
                raise DomainError('conflict','Relocation operation belongs to another request')
            request=service.store.decrypt(receipt['request'])
            if request.get('kind')!='retained-postgres-relocation' or request.get('planHash')!=fingerprint:
                raise DomainError('conflict','Relocation receipt is not a retained-data adoption')
            current=(cluster.management=='managed' and cluster.profile=='single' and cluster.phase in ('ready','degraded')
                and len(nodes)==1 and nodes[0].id==plan.nodeId and nodes[0].vpsId==plan.targetVpsId
                and nodes[0].address==plan.targetAddress and nodes[0].port==plan.targetPort
                and nodes[0].instanceId==plan.instanceId and nodes[0].state=='running'
                and all(getattr(nodes[0],k)==v for k,v in request['sizing'].items())
                and set(plan.connectionHashes).issubset({c.id for c in connections})
                and all(c.host==plan.targetAddress and c.port==plan.targetPort and not c.fallbackHosts for c in connections))
            return {'operation':public_job(receipt),'alreadyApplied':True,'current':current}
        if (cluster.kind!='postgresql' or cluster.engine!='postgresql' or cluster.management!='managed'
                or cluster.profile!='single' or cluster.phase not in ('ready','degraded')
                or not cluster.adminConnectionId or cluster.adminConnectionId not in plan.connectionHashes
                or cluster.revision!=plan.clusterRevision or cluster.generation!=plan.clusterGeneration):
            raise DomainError('revision_mismatch','Managed PostgreSQL changed since writer freeze')
        if len(nodes)!=1 or nodes[0].id!=plan.nodeId or nodes[0].instanceId!=plan.instanceId or digest(nodes[0])!=plan.nodeHash:
            raise DomainError('revision_mismatch','Retained PostgreSQL node changed')
        if {c.id:digest(c) for c in connections}!=plan.connectionHashes:
            raise DomainError('revision_mismatch','PostgreSQL connections changed')
        node=nodes[0]
        if node.vpsId==plan.targetVpsId or any(c.host!=node.address or c.port!=node.port or c.fallbackHosts for c in connections):
            raise DomainError('conflict','Unexpected source placement or compatibility connection')
        pending=records.jobs(statuses=['queued','running','outcome-unknown'],cluster_id=cluster.id)
        if any(j['action']!='observe' or j['generation']>plan.clusterGeneration for j in pending):
            raise DomainError('conflict','Another infrastructure mutation is not complete')
        if pending:principal.require('data.infra.cancel')
        host=service.store.host(plan.targetVpsId,connection=records.connection)
        if not host or host['status']!='ready' or host['mesh_ip']!=plan.targetAddress:
            raise DomainError('conflict','Target VPS identity or mesh address changed')
        target_nodes=records.all('nodes')
        if any(n.vpsId==plan.targetVpsId and n.id!=node.id and abs(n.port-plan.targetPort)<32 for n in target_nodes):
            raise DomainError('conflict','Target data port block is already reserved')
        request={'cpu':node.cpu,'memoryBytes':node.memoryBytes,'diskBytes':node.diskBytes}
        if not service._capacity(host,target_nodes,request):
            raise DomainError('conflict','Target VPS has insufficient fresh capacity')
        public=json.loads(host['public']);zone=(public.get('labels') or {}).get('zone') or (public.get('region') or {}).get('code','unknown')
        timestamp=now();generation=cluster.generation+1
        records.save('nodes',node.model_copy(update=dict(vpsId=plan.targetVpsId,address=plan.targetAddress,port=plan.targetPort,
            zone=zone,revision=node.revision+1,updatedAt=timestamp,state='running',healthy=True,observedRole='primary',observedAt=timestamp)))
        for connection in connections:
            records.catalog.save('connections',connection.model_copy(update=dict(host=plan.targetAddress,port=plan.targetPort,
                revision=connection.revision+1,updatedAt=timestamp)))
        records.catalog.save('clusters',cluster.model_copy(update=dict(revision=cluster.revision+1,generation=generation,updatedAt=timestamp)))
        # Completed apply is a catalog-adoption receipt, never queued for a
        # worker to initialize/recreate the retained volume on retry.
        job=InfrastructureJob(id=plan.operationId,revision=1,createdAt=timestamp,updatedAt=timestamp,
            clusterId=cluster.id,actorId=principal.user_id,action='apply',status='succeeded',
            requestedAt=timestamp,finishedAt=timestamp,generation=generation)
        receipt={**job.model_dump(mode='json'),'digest':fingerprint,
            'idem':hashlib.sha256((principal.user_id+':'+plan.operationId).encode()).hexdigest(),
            'request':service.store.encrypt({'jobId':plan.operationId,'kind':'retained-postgres-relocation','planHash':fingerprint,'sizing':{k:getattr(node,k) for k in ('cpu','memoryBytes','diskBytes')}})}
        # Old read-only observations refer to the former placement. Fence their
        # SQL acknowledgements in this same transaction; never cancel mutations.
        for old in pending:
            old.update(status='cancelled',finishedAt=timestamp.isoformat(),updatedAt=timestamp.isoformat(),
                revision=old['revision']+1,owner=None,lease=0,fence=old.get('fence',0)+1,
                error='Observation superseded by retained PostgreSQL relocation')
            records.save_job(old)
            records.catalog.event(principal.user_id,cluster.id,'infra.observe.superseded',old['id'])
        records.save_job(receipt,new=True)
        records.catalog.event(principal.user_id,cluster.id,'infra.storage-relocated',plan.operationId)
        return {'operation':public_job(receipt),'alreadyApplied':False,'current':True}
