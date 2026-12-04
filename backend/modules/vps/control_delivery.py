"""Privileged, immutable paired control delivery; no PSKs in jobs/public state."""
import hashlib
import ipaddress
import json
import secrets as random
import time

from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import Table,Column,String,Integer,Text,UniqueConstraint,select,insert,update

from platform_backend.infrastructure.database import metadata
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.secrets.repository import SecretRepository,SecretRecords
from platform_backend.modules.secrets.service import SecretService
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from . import repository
from .state_repository import agents,audit_events
from .control_routes import transaction,assignments,routes,pools

KIND='agent.control.apply'
SYSTEM=Principal('service:agent-control',True)
deliveries=Table('vps_agent_control_deliveries',metadata,
    Column('route_id',String,primary_key=True),Column('revision',Integer,primary_key=True),
    Column('intent',Text,nullable=False),Column('secret_id',String),Column('secret_version',Integer),
    Column('operations',Text,nullable=False),Column('idempotency',String,unique=True,nullable=False),
    Column('request_hash',String,nullable=False))


class ProvisionControl(BaseModel):
    model_config=ConfigDict(extra='forbid')
    ttlSeconds:int=Field(default=3600,ge=60,le=86400,strict=True)
    rotateKey:bool=Field(default=False,strict=True)
    autoRenew:bool=Field(default=True,strict=True)


def service_for_store(store):
    return ControlDelivery(store,SecretService(SecretRepository(store.engine),ProjectRepository(store.engine),
        EncryptedSecretStorage(store.config,store.cipher)))


def latest(connection,route):
    value=connection.execute(select(deliveries).where(deliveries.c.route_id==route).order_by(deliveries.c.revision.desc()).limit(1)).mappings().first()
    return dict(value) if value else None


def public(row):
    if not row:return {'revision':0,'operations':[]}
    intent=json.loads(row['intent'])
    return dict(routeId=row['route_id'],revision=row['revision'],incarnation=intent['incarnation'],
        active=intent['active'],expiresAt=intent['expiresAt'],autoRenew=intent.get('autoRenew',False),operations=json.loads(row['operations']))


def numeric(host):
    try:
        value=ipaddress.IPv4Address(json.loads(host['public'])['sshHost'])
        if value.is_loopback or value.is_multicast or value.is_link_local or value.is_unspecified:raise ValueError()
        return str(value)
    except (KeyError,ValueError):raise DomainError('conflict','Control peers require configured numeric unicast IPv4 addresses') from None


def current_route(connection,target,route):
    row=connection.execute(select(routes).where(routes.c.id==route,routes.c.target==target)).mappings().first()
    if not row:raise DomainError('not_found','Control route not found')
    return dict(row)


def live(store,connection,row,intent,clock):
    # Withdrawals must remain deliverable after topology removal or agent revoke.
    if not intent['active']:return
    revision=connection.scalar(select(pools.c.revision).where(pools.c.target==row['target']))
    if (not row['active'] or row['revision']!=revision or intent['poolRevision']!=revision
            or intent['incarnation']!=row['incarnation'] or intent['expiresAt']<=clock()):
        raise DomainError('conflict','Control delivery is superseded or expired')
    allowed,hosts,labels=assignments(store,connection)
    if ((row['gateway'],row['target']) not in allowed or labels.get(row['gateway'],{}).get('region')!='RU'
            or labels.get(row['target'],{}).get('vpn.exit')!='true' or labels.get(row['target'],{}).get('region') in (None,'RU')):
        raise DomainError('forbidden','Control assignment was withdrawn')
    for node,address,pin in ((row['gateway'],intent['gatewayAddress'],intent['gatewayPin']),(row['target'],intent['targetAddress'],intent['targetPin'])):
        host=hosts.get(node)
        if not host or numeric(host)!=address or not pin or json.loads(host['public']).get('hostKeyFingerprint')!=pin:
            raise DomainError('conflict','Control address or confirmed SSH identity changed')
        state=connection.execute(select(agents).where(agents.c.host_id==node)).mappings().first()
        if not state or state['status']=='revoked' or state['desired_status']=='revoked':
            raise DomainError('forbidden','Control node enrollment is revoked')


def audit(connection,actor,target,action,details):
    connection.execute(insert(audit_events).values(id=repository.identifier('audit'),host_id=target,
        action=action,actor=actor.user_id,operation_id=None,created_at=time.time(),details=json.dumps(details)))


class ControlDelivery:
    def __init__(self,store,secrets,*,clock=time.time):self.store,self.secrets,self.clock=store,secrets,clock

    @staticmethod
    def require(actor):actor.require('vps.agent.manage');actor.require('vps.prepare')

    def get(self,actor,target,route):
        self.require(actor)
        with self.store.engine.connect() as connection:
            current_route(connection,target,route)
            return public(latest(connection,route))

    def issue(self,actor,target,route,body,expected,idempotency):
        self.require(actor);body=ProvisionControl.model_validate(body)
        if not isinstance(idempotency,str) or not 1<=len(idempotency)<=128:raise DomainError('invalid_input','Bounded idempotency key required')
        idem=hashlib.sha256(json.dumps([actor.user_id,route,idempotency]).encode()).hexdigest()
        request_hash=hashlib.sha256(json.dumps([target,expected,body.model_dump()],sort_keys=True).encode()).hexdigest()
        with transaction(self.store) as connection:
            row=current_route(connection,target,route)
            old=latest(connection,route)
            previous=connection.execute(select(deliveries).where(deliveries.c.idempotency==idem)).mappings().first()
            if previous:
                if previous['request_hash']!=request_hash:raise DomainError('conflict','Idempotency key belongs to another control request')
                return public(previous)
            if (old['revision'] if old else 0)!=expected:raise DomainError('revision_mismatch','Control delivery revision changed')
            if not row['active']:raise DomainError('conflict','Cannot provision a withdrawn control route')
            old_intent=json.loads(old['intent']) if old else None
            gateway=self.store.host(row['gateway']);target_host=self.store.host(row['target'])
            if not gateway or not target_host:raise DomainError('conflict','Control node is missing')
            gateway_address,target_address=numeric(gateway),numeric(target_host)
            gateway_pin=json.loads(gateway['public']).get('hostKeyFingerprint');target_pin=json.loads(target_host['public']).get('hostKeyFingerprint')
            rotate=body.rotateKey or not old or not old_intent['active'] or old_intent['incarnation']!=row['incarnation']
            changed=old_intent and (old_intent['gatewayAddress']!=gateway_address or old_intent['targetAddress']!=target_address or old_intent['gatewayPin']!=gateway_pin or old_intent['targetPin']!=target_pin)
            if (body.rotateKey or changed) and old_intent and row['incarnation']<=old_intent['incarnation']:
                row['incarnation']=old_intent['incarnation']+1
                connection.execute(update(routes).where(routes.c.id==route).values(incarnation=row['incarnation'],verified_until=0))
                rotate=True
            intent=dict(routeId=route,gatewayVpsId=row['gateway'],targetVpsId=target,localPort=row['port'],
                incarnation=row['incarnation'],poolRevision=row['revision'],active=True,
                gatewayAddress=gateway_address,targetAddress=target_address,gatewayPin=gateway_pin,targetPin=target_pin,issuedAt=int(self.clock()),leaseSeconds=body.ttlSeconds,
                autoRenew=body.autoRenew,expiresAt=int(self.clock())+body.ttlSeconds)
            live(self.store,connection,row,intent,self.clock)
            if rotate:
                secret=self.secrets.create(SYSTEM,'Agent ICMP control '+route,'Unbound privileged control PSK; never bind to workloads',[],random.token_hex(32),connection=connection)
                ref,version=secret.id,secret.currentVersion
            else:
                ref,version=old['secret_id'],old['secret_version']
                self.key(connection,ref,version,read=False)
            saved=self.save(connection,actor,row,intent,old,ref,version,idem,request_hash)
            return public(saved)

    def key(self,connection,ref,version,*,read):
        records=SecretRecords(connection);secret=records.one(ref)
        if secret.status!='active' or secret.bindings or secret.currentVersion!=version:
            raise DomainError('conflict','Control credential is archived, rebound or superseded')
        if not read:return
        # Same storage, version audit and encryption-context checks as secret API;
        # share the control transaction instead of opening a second writer.
        value=self.secrets.reveal(SYSTEM,ref,version,connection=connection)['value']
        import re
        if not isinstance(value,str) or not re.fullmatch('[a-f0-9]{64}',value):raise DomainError('conflict','Invalid control credential')
        return value

    def save(self,connection,actor,row,intent,old,ref,version,idem,request_hash):
        revision=(old['revision'] if old else 0)+1
        # The configured local control token is a platform service credential,
        # not an interactive identity session. All other owners retain session
        # identity for live permission rechecks at worker dispatch.
        owner=None if actor is SYSTEM or (actor.admin and actor.user_id=='service:control' and actor.session_id is None) else actor
        operations=[]
        for node in (row['target'],row['gateway']):
            job=self.store.enqueue(node,KIND,dict(routeId=row['id'],revision=revision,nodeId=node),
                'control-'+row['id']+'-'+str(revision),connection=connection,actor=owner)
            operations.append(dict(nodeId=node,operationId=job['id']))
        value=dict(route_id=row['id'],revision=revision,intent=json.dumps(intent,sort_keys=True),secret_id=ref,
            secret_version=version,operations=json.dumps(operations),idempotency=idem,request_hash=request_hash)
        connection.execute(insert(deliveries).values(**value))
        audit(connection,actor,row['target'],'agent.control.issue',dict(routeId=row['id'],revision=revision,
            incarnation=intent['incarnation'],active=intent['active'],expiresAt=intent['expiresAt']))
        return value

    @staticmethod
    def confirmed(connection,row):
        intent=json.loads(row['intent']);operations=json.loads(row['operations'])
        expected={intent['gatewayVpsId'],intent['targetVpsId']}
        if len(operations)!=2 or {op['nodeId'] for op in operations}!=expected:return False
        for op in operations:
            job=connection.execute(select(repository.jobs).where(repository.jobs.c.id==op['operationId'])).mappings().first()
            if not job or job['kind']!=KIND or job['host_id']!=op['nodeId'] or job['status']!='succeeded':return False
            try:
                receipt=json.loads(job['result'])['receipt']
                if set(receipt)!={'nodeId','routeId','revision','incarnation','active','expiresAt','status'}:return False
                if any(receipt[key]!=value for key,value in dict(nodeId=op['nodeId'],routeId=row['route_id'],revision=row['revision'],incarnation=intent['incarnation'],active=intent['active'],expiresAt=intent['expiresAt'],status='configured').items()):return False
            except (KeyError,TypeError,ValueError):return False
        return True

    def _renewal_candidates(self,connection):
        active=[dict(row) for row in connection.execute(select(routes).where(routes.c.active==1)).mappings()]
        pending=[]
        for route in active:
            row=latest(connection,route['id'])
            if not row:continue
            intent=json.loads(row['intent']);ttl=intent.get('leaseSeconds')
            if (not intent.get('active') or not intent.get('autoRenew') or type(ttl) is not int or not 60<=ttl<=86400):continue
            if intent['expiresAt']-self.clock()>max(30,ttl//3):continue
            pending.append((intent['expiresAt'],route,row,intent,ttl))
        return sorted(pending,key=lambda value:(value[0],value[1]['id']))

    def renew_due(self,*,limit=16):
        # Negative-only hint: close this plain read before entering the original
        # writer path. It grants no permission, including for an expired lease.
        result={'issued':0,'blocked':0}
        with self.store.engine.connect() as connection:
            hint=self._renewal_candidates(connection)
        if not hint or result['issued']>=limit:return result
        if all(intent['expiresAt']<=self.clock() for _,_,_,intent,_ in hint):
            return {'issued':0,'blocked':len(hint)}
        # A possible live candidate still requires exclusion, a fresh candidate
        # list, full authority and exact paired receipts before creating jobs.
        with transaction(self.store) as connection:
            pending=self._renewal_candidates(connection)
            for _,route,row,intent,ttl in pending:
                if result['issued']>=limit:break
                try:
                    live(self.store,connection,route,intent,self.clock)
                    self.key(connection,row['secret_id'],row['secret_version'],read=False)
                except DomainError:
                    result['blocked']+=1;continue
                if not self.confirmed(connection,row):result['blocked']+=1;continue
                renewed={**intent,'issuedAt':int(self.clock()),'expiresAt':int(self.clock())+ttl}
                self.save(connection,SYSTEM,route,renewed,row,row['secret_id'],row['secret_version'],
                    hashlib.sha256(('renew:'+route['id']+':'+str(row['revision']+1)).encode()).hexdigest(),'automatic-renewal')
                result['issued']+=1
        return result

    def snapshot(self,connection,target,route,revision,node,*,job_id=None,read_key=False):
        row=current_route(connection,target,route);record=latest(connection,route)
        if not record or record['revision']!=revision:raise DomainError('conflict','Control delivery is superseded')
        intent=json.loads(record['intent'])
        if node not in (row['gateway'],row['target']):raise DomainError('forbidden','Node does not own this control route')
        if job_id is not None and {'nodeId':node,'operationId':job_id} not in json.loads(record['operations']):
            raise DomainError('forbidden','Operation does not own this control delivery')
        live(self.store,connection,row,intent,self.clock)
        value=dict(nodeId=node,routeId=route,gatewayVpsId=row['gateway'],targetVpsId=row['target'],revision=revision,
            incarnation=intent['incarnation'],active=intent['active'],localPort=intent['localPort'],expiresAt=intent['expiresAt'],
            peerAddress=intent['targetAddress'] if node==row['gateway'] else intent['gatewayAddress'])
        if intent['active']:
            key=self.key(connection,record['secret_id'],record['secret_version'],read=read_key)
            if read_key:value['key']=key
        elif read_key:value['key']=None
        return value

    def authorize_job(self,job,*,read_key=False):
        if job['kind']!=KIND:raise DomainError('forbidden','Not a control delivery operation')
        body=json.loads(job['input'])
        if set(body)!={'routeId','revision','nodeId'} or body['nodeId']!=job['host_id']:raise DomainError('forbidden','Control job scope mismatch')
        with transaction(self.store) as connection:
            route=connection.execute(select(routes).where(routes.c.id==body['routeId'])).mappings().first()
            if not route:raise DomainError('not_found','Control route not found')
            return self.snapshot(connection,route['target'],route['id'],body['revision'],body['nodeId'],job_id=job['id'],read_key=read_key)

    def export(self,actor,target,route,revision,node):
        self.require(actor)
        from platform_backend.infrastructure.vps.control_installation import render
        with transaction(self.store) as connection:
            value=self.snapshot(connection,target,route,revision,node,read_key=True)
            artifact=render(value)
            audit(connection,actor,target,'agent.control.export',dict(routeId=route,revision=revision,nodeId=node,artifactSha256=artifact.sha256))
            return artifact


def withdraw_in_transaction(store,connection,actor,row):
    old=latest(connection,row['id'])
    if not old:return
    intent=json.loads(old['intent'])
    if not intent['active']:return
    intent.update(active=False,poolRevision=connection.scalar(select(pools.c.revision).where(pools.c.target==row['target'])))
    service_for_store(store).save(connection,actor,row,intent,old,None,None,
        hashlib.sha256(('withdraw:'+row['id']+':'+str(old['revision']+1)).encode()).hexdigest(),'withdrawn')
