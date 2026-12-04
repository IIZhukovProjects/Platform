"""Immutable paired data transport jobs and bounded native health acknowledgements.

Jobs contain references only. Configure secrets are revealed just before native
submission. This proves private transport, never HTTP policy or user WG readiness.
"""
from platform_backend.infrastructure.database import authority_is_read
from dataclasses import dataclass,field
import hashlib
import json
import math
import time
from contextlib import nullcontext
from sqlalchemy import Table,Column,String,Text,Float,Integer,UniqueConstraint,select,insert,update

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.modules.vps import repository
from platform_backend.modules.vps import service as state
from platform_backend.modules.vps.state_repository import agents
from platform_backend.modules.vps.control_routes import transaction
from .transport_credentials import TransportCredentials,SYSTEM,canonical,deliveries as credential_intents
from .receipt_transaction import receipt_transaction
from .inspection_reference import InspectionReference,bound_target
from . import inspection_window

KIND='internet.transport.dispatch'
NATIVE_FAILURE_CODE='INTERNET_TRANSPORT_NATIVE_FAILED'
HEALTH_SECONDS=30
# Queue/execution time is not measurement age. A receipt still expires 30s
# after checkedAt and must pass every current authority/fencing check.
PROBE_DEADLINE_SECONDS=120
batches=Table('internet_transport_batches',metadata,
    Column('id',String,primary_key=True),Column('credential_id',String,unique=True,nullable=False),
    Column('operation',String,nullable=False),Column('operations',Text,nullable=False),
    Column('acks',Text,nullable=False),Column('idempotency',String,unique=True,nullable=False),
    Column('request_hash',String,nullable=False))
probes=Table('internet_transport_probes',metadata,
    Column('id',String,primary_key=True),Column('batch_id',String,nullable=False,index=True),
    Column('sequence',Integer,nullable=False),Column('issued_at',Float,nullable=False),Column('expires_at',Float,nullable=False),
    Column('operations',Text,nullable=False),Column('acks',Text,nullable=False),
    Column('idempotency',String,unique=True,nullable=False),UniqueConstraint('batch_id','sequence'))


@dataclass(frozen=True)
class AuthorizedTransport:
    operation:str
    authority:dict
    command:dict|None=field(default=None,repr=False)


def service_for_store(store):
    from platform_backend.modules.vps.control_delivery import service_for_store as control_service
    return TransportDelivery(store,control_service(store).secrets)


def exact_receipt(operation,authority,value,clock,*,probe=None):
    allowed={'nodeId','linkId','generation','revision','sequence','expiresAt','status'}
    status={'configure':'configured','withdraw':'denied','inspect':'transport-healthy'}[operation]
    if operation=='inspect':
        allowed|={'checkedAt','protocols'}
        if isinstance(value,dict) and 'transportMetrics' in value:
            from .transport_metrics import validate_metrics
            try:validate_metrics(value['transportMetrics'],value.get('checkedAt'))
            except ValueError:raise DomainError('unavailable','Invalid public transport metrics') from None
            allowed.add('transportMetrics')
    if (not isinstance(value,dict) or set(value)!=allowed or value['status']!=status
            or type(value['linkId']) is not str or value['linkId']!=authority['allocation']['id']
            or any(type(value[key]) is not type(authority[key]) or value[key]!=authority[key]
                   for key in ('nodeId','generation','revision','sequence','expiresAt'))):
        raise DomainError('unavailable','Native transport receipt does not match immutable authority')
    if operation=='inspect':
        checked=value['checkedAt'];now=clock()
        if (type(checked) not in (int,float) or not math.isfinite(checked) or probe is None
                or not probe['issued_at']-2<=checked<=now+2 or checked+HEALTH_SECONDS<=now
                or checked>=authority['expiresAt'] or now>=probe['expires_at']
                or value['protocols']!=['icmp4','icmp6']):
            raise DomainError('unavailable','Transport health proof is stale, incomplete or from another probe')
    return value


class TransportDelivery:
    def __init__(self,store,secrets,*,clock=time.time,controller_service=None):
        self.store,self.secrets,self.clock=store,secrets,clock
        self.credentials=TransportCredentials(store,secrets,clock=clock)
        self.controller_service=controller_service

    require=staticmethod(TransportCredentials.require)

    @staticmethod
    def owner(actor):
        return None if actor is SYSTEM or (actor.admin and actor.user_id=='service:control' and actor.session_id is None) else actor

    def enqueue(self,connection,actor,batch,operation,nodes,probe=None,controller=None):
        result=[]
        for node in nodes:
            payload={'batchId':batch,'nodeId':node,'probeId':probe}
            if controller is not None:payload['controller']=controller
            job=self.store.enqueue(node,KIND,payload,'transport-'+batch+'-'+(probe or operation),
                connection=connection,actor=self.owner(actor))
            result.append({'nodeId':node,'operationId':job['id']})
        return result

    def issue(self,actor,link,incarnation,expected,idempotency,*,operation='configure',ttl=3600,connection=None,_controller=None):
        self.require(actor)
        if operation not in ('configure','withdraw') or not isinstance(idempotency,str) or not 1<=len(idempotency)<=128:
            raise DomainError('invalid_input','Exact transport operation and bounded idempotency key required')
        idem=hashlib.sha256(canonical([actor.user_id,link,idempotency]+([_controller] if _controller is not None else [])).encode()).hexdigest()
        request_hash=hashlib.sha256(canonical([operation,incarnation,expected,ttl if operation=='configure' else None]).encode()).hexdigest()
        with (nullcontext(connection) if connection is not None else transaction(self.store)) as connection:
            if _controller is not None:self.check_controller(connection,_controller)
            old=connection.execute(select(batches).where(batches.c.idempotency==idem)).mappings().first()
            if old:
                if old['request_hash']!=request_hash:raise DomainError('conflict','Transport idempotency key belongs to another request')
                return self.view(connection,old)
            if operation=='configure':
                self.credentials.prepare(actor,link,incarnation,connection=connection)
                issued=self.credentials.issue(actor,link,incarnation,expected_sequence=expected,
                    idempotency_key='batch-'+idem,ttl_seconds=ttl,connection=connection)
            else:
                issued=self.credentials.issue_withdrawal(actor,link,incarnation,expected_sequence=expected,
                    idempotency_key='batch-'+idem,connection=connection)
            ident=repository.identifier('tbatch')
            nodes=(issued['exitVpsId'],issued['gatewayVpsId'])
            operations=self.enqueue(connection,actor,ident,operation,nodes,controller=_controller)
            row={'id':ident,'credential_id':issued['deliveryId'],'operation':operation,'operations':canonical(operations),
                'acks':'{}','idempotency':idem,'request_hash':request_hash}
            connection.execute(insert(batches).values(**row))
            if _controller is not None:
                from platform_backend.modules.identity.permissions import Principal
                intent=self.intent(connection,row)
                self.credentials.audit(connection,Principal('workload:'+_controller['workloadId'],False),
                    {'id':link,'incarnation':incarnation,'exitVpsId':intent['exitVpsId']},
                    'internet.transport.controller.'+operation,{'batchId':ident,'controller':_controller})
            return self.view(connection,row)

    def row(self,connection,ident):
        row=connection.execute(select(batches).where(batches.c.id==ident).with_for_update(read=authority_is_read(connection))).mappings().first()
        if not row:raise DomainError('not_found','Transport delivery not found')
        return dict(row)

    def intent(self,connection,row):
        value=connection.execute(select(credential_intents).where(credential_intents.c.id==row['credential_id'])).mappings().first()
        if not value:raise DomainError('conflict','Immutable transport intent is unavailable')
        return json.loads(value['intent'])

    def check_controller(self,connection,scope):
        from .transport_controller import validate_scope
        return validate_scope(self.store,connection,scope,service=self.controller_service)

    def batch_controller(self,connection,row):
        # Paired jobs are immutable provenance, not an app-supplied bearer token.
        operations=json.loads(row['operations']);scopes=[]
        for operation in operations:
            payload=connection.scalar(select(repository.jobs.c.input).where(repository.jobs.c.id==operation['operationId']))
            if payload is None:raise DomainError('forbidden','Transport batch provenance is unavailable')
            scopes.append(json.loads(payload).get('controller'))
        if len(scopes)!=2 or scopes[0]!=scopes[1]:
            raise DomainError('forbidden','Transport batch has inconsistent controller provenance')
        return scopes[0]

    def authority(self,connection,row,node):
        if row['operation']=='withdraw':
            return self.credentials.withdrawal_for_node(SYSTEM,row['credential_id'],node,connection=connection).payload
        return self.credentials.for_node(SYSTEM,row['credential_id'],node,connection=connection,read_keys=False).payload

    def job_reference(self,connection,job):
        if job['kind']!=KIND:raise DomainError('forbidden','Not a transport operation')
        stored=connection.execute(select(repository.jobs).where(repository.jobs.c.id==job['id']).with_for_update(read=authority_is_read(connection))).mappings().first()
        if not stored or any(stored[key]!=job.get(key) for key in ('kind','host_id','input','actor_user_id','actor_session_id')):
            raise DomainError('forbidden','Transport operation identity differs from stored job')
        target=connection.execute(select(repository.hosts).where(repository.hosts.c.id==job['host_id']).with_for_update(read=authority_is_read(connection), key_share=not authority_is_read(connection))).mappings().first()
        agent=connection.execute(select(agents).where(agents.c.host_id==job['host_id']).with_for_update(read=authority_is_read(connection))).mappings().first()
        if not target or target['status']=='detached' or not agent or agent['status']=='revoked' or agent['desired_status']=='revoked':
            raise DomainError('forbidden','Native transport target is detached or revoked')
        body=json.loads(job['input'])
        if set(body) not in ({'batchId','nodeId','probeId'},{'batchId','nodeId','probeId','controller'}) or body['nodeId']!=job['host_id']:
            raise DomainError('forbidden','Transport job scope mismatch')
        if 'controller' in body:self.check_controller(connection,body['controller'])
        row=self.row(connection,body['batchId']);probe=None
        if self.batch_controller(connection,row)!=body.get('controller'):
            raise DomainError('forbidden','Transport controller provenance differs from its batch')
        operations=json.loads(row['operations']);operation=row['operation']
        if body['probeId'] is not None:
            probe=connection.execute(select(probes).where(probes.c.id==body['probeId'],probes.c.batch_id==row['id']).with_for_update(read=authority_is_read(connection))).mappings().first()
            if (not probe or row['operation']!='configure' or self.clock()>=probe['expires_at']):
                raise DomainError('conflict','Transport probe is expired or has another owner')
            inspection_window.authorize(connection,probes,probes.c.batch_id,row['id'],probe['id'],self.clock())
            operations=json.loads(probe['operations']);operation='inspect'
        if {'nodeId':body['nodeId'],'operationId':job['id']} not in operations:
            raise DomainError('forbidden','Operation does not own this transport dispatch')
        return body,row,dict(probe) if probe else None,operation

    def inspection_reference(self,job):
        """Project current diagnostic access, never a traffic permission.

        Stored job/probe/controller/target provenance is checked here. Current
        pair, credential, latest-sequence and deadline checks are deliberately
        NOT represented by this type; authorize_job must repeat them at every
        positive ACK; each actual I/O rechecks caller/probe/pinned target access.
        """
        state.authorize_queued_command(self.store,job)
        with transaction(self.store,read_authority=True) as connection:
            body,row,probe,operation=self.job_reference(connection,job)
            if operation!='inspect':raise DomainError('forbidden','An inspection job reference is required')
            intent=self.intent(connection,row)
            if (intent.get('operation','configure')!='configure'
                    or body['nodeId'] not in (intent['allocation']['gatewayVpsId'],intent['allocation']['exitVpsId'])):
                raise DomainError('forbidden','Inspection reference differs from configured transport')
            bound_target(connection,body['nodeId'],intent['context'][body['nodeId']])
            return InspectionReference({'nodeId':body['nodeId'],
                **{k:intent[k] for k in ('generation','revision','sequence','issuedAt','expiresAt','allocation')}})

    def authorize(self,connection,job,*,read_keys=False):
        body,row,probe,operation=self.job_reference(connection,job)
        authority=self.authority(connection,row,body['nodeId'])
        command=None
        if operation=='configure' and read_keys:
            value=self.credentials.for_node(SYSTEM,row['credential_id'],body['nodeId'],connection=connection).payload
            command={'operation':'configure','enrollment':value}
        elif operation!='configure':command={'operation':operation,'grant':authority}
        return AuthorizedTransport(operation,authority,command),row,dict(probe) if probe else None

    def authorize_job(self,job,*,read_keys=False):
        # The shared guard is required even for direct worker invocation/tests.
        state.authorize_queued_command(self.store,job)
        # Inspection payloads contain only the existing grant; they never
        # reveal or audit keys. The exact stored job/input and probe ownership
        # are checked inside authorize before producing that payload. A forged
        # probe reference therefore cannot turn configuration into a shared read.
        inspection=json.loads(job['input']).get('probeId') is not None
        with transaction(self.store,read_authority=read_keys is False or inspection) as connection:
            return self.authorize(connection,job,read_keys=read_keys)[0]

    def acknowledge(self,job,receipt):
        body=json.loads(job['input'])
        if set(body) not in ({'batchId','nodeId','probeId'},{'batchId','nodeId','probeId','controller'}):
            raise DomainError('forbidden','Transport job scope mismatch')
        target_table=probes if body['probeId'] is not None else batches
        target_id=body['probeId'] if body['probeId'] is not None else body['batchId']
        with receipt_transaction(self.store,target_table,target_id,user_owned=bool(job.get('actor_user_id'))) as connection:
            state.authorize_queued_command(self.store,job)
            authorized,row,probe=self.authorize(connection,job)
            value=exact_receipt(authorized.operation,authorized.authority,receipt,self.clock,probe=probe)
            checkpoint(connection)
            target=probe or row;table=probes if probe else batches
            acknowledgements=json.loads(target['acks']);prior=acknowledgements.get(job['id'])
            if prior is not None and prior['receipt']!=value:
                raise DomainError('conflict','Transport job already has another immutable receipt')
            acknowledgements[job['id']]={'receipt':value,'acknowledgedAt':prior['acknowledgedAt'] if prior else self.clock()}
            connection.execute(update(table).where(table.c.id==target['id']).values(acks=canonical(acknowledgements)))
            return {'receipt':value}

    def confirmed(self,connection,row):
        operations=json.loads(row['operations']);acks=json.loads(row['acks']);intent=self.intent(connection,row)
        if len(operations)!=2 or {o['nodeId'] for o in operations}!={intent['gatewayVpsId'],intent['exitVpsId']}:return False
        for operation in operations:
            saved=acks.get(operation['operationId'])
            if saved is None:return False
            authority={'nodeId':operation['nodeId'],**{key:intent[key] for key in ('generation','revision','sequence','expiresAt')},
                'allocation':intent.get('allocation') or {'id':intent['linkId']}}
            try:exact_receipt(row['operation'],authority,saved['receipt'],self.clock)
            except DomainError:return False
        return True

    def probe(self,actor,batch,idempotency,*,connection=None,_controller=None,accepted_only=False):
        self.require(actor)
        if not isinstance(idempotency,str) or not 1<=len(idempotency)<=128:raise DomainError('invalid_input','Bounded probe idempotency key required')
        idem=hashlib.sha256(canonical([actor.user_id,batch,idempotency]).encode()).hexdigest()
        with (nullcontext(connection) if connection is not None else transaction(self.store)) as connection:
            row=self.row(connection,batch)
            controller=self.batch_controller(connection,row)
            if _controller is not None and controller!=_controller:
                raise DomainError('forbidden','Transport batch belongs to another controller')
            if controller is not None:self.check_controller(connection,controller)
            old=connection.execute(select(probes).where(probes.c.idempotency==idem)).mappings().first()
            if old:
                if accepted_only:
                    from .probe_receipts import accepted_probe
                    return accepted_probe(old,batch,json.loads(old['operations']))
                return self.view(connection,row)
            if row['operation']!='configure' or not self.confirmed(connection,row):
                raise DomainError('conflict','Both endpoints must confirm current transport before probing')
            intent=self.intent(connection,row)
            for node in (intent['exitVpsId'],intent['gatewayVpsId']):self.authority(connection,row,node)
            previous=connection.scalar(select(probes.c.sequence).where(probes.c.batch_id==batch).order_by(probes.c.sequence.desc()).limit(1)) or 0
            inspection_window.admit(connection,probes,probes.c.batch_id,batch,self.clock())
            now=self.clock();ident=repository.identifier('tprobe')
            operations=self.enqueue(connection,actor,batch,'inspect',(intent['exitVpsId'],intent['gatewayVpsId']),ident,controller=controller)
            value=dict(id=ident,batch_id=batch,sequence=previous+1,issued_at=now,
                expires_at=min(now+PROBE_DEADLINE_SECONDS,intent['expiresAt']),operations=canonical(operations),acks='{}',idempotency=idem)
            connection.execute(insert(probes).values(**value))
            if accepted_only:
                from .probe_receipts import accepted_probe
                return accepted_probe(value,batch,operations)
            return self.view(connection,row)

    def healthy_until(self,connection,row,probe):
        if row['operation']!='configure' or not probe or not self.confirmed(connection,row):return None
        operations=json.loads(probe['operations']);acks=json.loads(probe['acks']);intent=self.intent(connection,row)
        if len(operations)!=2 or {o['nodeId'] for o in operations}!={intent['gatewayVpsId'],intent['exitVpsId']}:return None
        until=min(probe['expires_at'],intent['expiresAt'])
        # Negative-only preflight: an expired/malformed measurement cannot
        # become healthy after credential validation. Avoid queuing inventory
        # behind global catalog writers for that known negative. Fresh-looking
        # receipts still run the complete original authority and exact checks.
        now=self.clock()
        if now>=until:return None
        for operation in operations:
            saved=acks.get(operation['operationId'])
            receipt=saved.get('receipt') if isinstance(saved,dict) else None
            checked=receipt.get('checkedAt') if isinstance(receipt,dict) else None
            if (type(checked) not in (int,float) or not math.isfinite(checked)
                    or checked+HEALTH_SECONDS<=now):return None
        try:
            controller=self.batch_controller(connection,row)
            if controller is not None:self.check_controller(connection,controller)
            # for_node validates both hosts/agents and all three credentials of
            # this immutable pair. Only the public endpoint nodeId differs.
            paired=self.authority(connection,row,intent['gatewayVpsId'])
            for operation in operations:
                authority={**paired,'nodeId':operation['nodeId']}
                saved=acks.get(operation['operationId'])
                if saved is None:return None
                value=exact_receipt('inspect',authority,saved['receipt'],self.clock,probe=probe)
                until=min(until,value['checkedAt']+HEALTH_SECONDS)
        except DomainError:return None
        return until if self.clock()<until else None

    def current_health_until(self,connection,row):
        # An in-flight periodic check must not create a health gap. A previous
        # completed proof keeps only its original TTL; an explicit newer failed
        # job or a completed invalid proof cancels that grace immediately.
        for probe in connection.execute(select(probes).where(probes.c.batch_id==row['id'],
                probes.c.expires_at>self.clock()).order_by(probes.c.sequence.desc())).mappings():
            operations=json.loads(probe['operations'])
            states=connection.execute(select(repository.jobs.c.status).where(repository.jobs.c.id.in_(
                [operation['operationId'] for operation in operations]))).scalars().all()
            # Only known active work may preserve the previous bounded proof.
            # Missing jobs and terminal/unknown outcomes cannot attest liveness.
            if (len(operations)!=2 or len(states)!=2
                    or any(status not in inspection_window.ACTIVE|{'succeeded'} for status in states)):return None
            if len(json.loads(probe['acks']))==2:return self.healthy_until(connection,row,probe)
        return None

    def probe_pending(self,connection,probe):
        if len(json.loads(probe['acks']))==2:return False
        ids=[operation['operationId'] for operation in json.loads(probe['operations'])]
        states=connection.execute(select(repository.jobs.c.status).where(repository.jobs.c.id.in_(ids))).scalars().all()
        return any(status in ('queued','running','retrying','pending','cancel_requested') for status in states)

    def view(self,connection,row):
        intent=self.intent(connection,row)
        probe=connection.execute(select(probes).where(probes.c.batch_id==row['id']).order_by(probes.c.sequence.desc()).limit(1)).mappings().first()
        operations=json.loads(row['operations'])
        # Read only the exact paired jobs already owned by this scoped batch.
        # No queue payload, error details or private enrollment enter inventory.
        ids=[operation['operationId'] for operation in operations]
        outcomes={job['id']:job for job in connection.execute(select(repository.jobs.c.id,repository.jobs.c.status,
            repository.jobs.c.kind,repository.jobs.c.error).where(repository.jobs.c.id.in_(ids))).mappings()}
        return {'id':row['id'],'linkId':intent['linkId'],'operation':row['operation'],
            **{key:intent[key] for key in ('generation','revision','sequence','incarnation','issuedAt','expiresAt')},
            'operations':[{**operation,'operationStatus':outcomes[operation['operationId']]['status'] if operation['operationId'] in outcomes else None,
                'failureConfirmed':bool((job:=outcomes.get(operation['operationId'])) and job['kind']==KIND
                    and job['status'] in ('failed','needs_attention') and job['error']==NATIVE_FAILURE_CODE)} for operation in operations],
            'confirmed':self.confirmed(connection,row),
            'healthyUntil':self.current_health_until(connection,row),'probe':None if not probe else
                {'id':probe['id'],'issuedAt':probe['issued_at'],'expiresAt':probe['expires_at'],'pending':self.probe_pending(connection,probe),'operations':json.loads(probe['operations'])}}

    def get(self,actor,ident):
        self.require(actor)
        with transaction(self.store) as connection:return self.view(connection,self.row(connection,ident))


def withdraw_retired_in_transaction(store,secrets,connection):
    """Durable config retirement can only remove existing transport authority.

    This internal maintenance path cannot create a positive link or reveal a key.
    Node access guards remain enabled. It intentionally outlives the editor's UI
    session: the committed removed edge, not a queued interactive command, owns it.
    """
    from .egress_repository import Records
    revision,raw=Records(connection).config()
    if not raw:return
    generation=raw.get('ownerGeneration',1)
    service=TransportDelivery(store,secrets)
    for allocation in Records(connection).allocations():
        if allocation['active']:continue
        old=connection.execute(select(credential_intents).where(credential_intents.c.link_id==allocation['id']).order_by(
            credential_intents.c.generation.desc(),credential_intents.c.sequence.desc()).limit(1)).mappings().first()
        if not old:continue
        if json.loads(old['intent']).get('operation','configure')=='withdraw' and old['generation']==generation:continue
        sequence=connection.scalar(select(credential_intents.c.sequence).where(credential_intents.c.link_id==allocation['id'],
            credential_intents.c.generation==generation).order_by(credential_intents.c.sequence.desc()).limit(1)) or 0
        service.issue(SYSTEM,allocation['id'],allocation['incarnation'],sequence,
            'retire-'+str(revision)+'-'+allocation['id']+'-'+str(generation),operation='withdraw',connection=connection)
