"""Instance-owned WG catalog/selection policy and reference-only native outbox."""
from copy import deepcopy
from contextlib import contextmanager
from dataclasses import dataclass,field
import json
import hashlib
from sqlalchemy import Table,Column,String,Integer,BigInteger,Text,Float,UniqueConstraint,select,insert,update
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata,authority_is_read,authority_read_scope,authority_advisory_lock
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.modules.vps import repository,service as state
from platform_backend.modules.vps.state_repository import audit_events
from platform_backend.modules.vps.control_routes import transaction
from .egress_repository import Records
from .egress_contracts import InternetConfiguration
from .transport_controller import current_scope,validate_scope,controller_service
from .relay_delivery import RelayDelivery,preserved,_ReadLinkContexts
from .wg_forward_policy import validate_policy,project_forward,digest,authority
from .receipt_transaction import receipt_transaction

PATH='/api/v1/network/internet/controller/wg-forwards'
KIND='internet.wg-forward.dispatch'
policies=Table('internet_wg_forward_policies',metadata,
    Column('id',String,primary_key=True),Column('generation',Integer,nullable=False),Column('sequence',BigInteger,nullable=False),
    Column('controller',Text,nullable=False),Column('catalog',Text,nullable=False),Column('selections',Text,nullable=False),Column('created_at',Float,nullable=False),
    Column('idempotency',String,unique=True,nullable=False),Column('request_hash',String,nullable=False),UniqueConstraint('generation','sequence'))
intents=Table('internet_wg_forward_deliveries',metadata,
    Column('id',String,primary_key=True),Column('node_id',String,nullable=False),Column('generation',Integer,nullable=False),
    Column('sequence',BigInteger,nullable=False),Column('operation',String,nullable=False),Column('policy_id',String,nullable=True),
    Column('controller',Text,nullable=False),Column('view',Text,nullable=False),Column('command',Text,nullable=False),Column('contexts',Text,nullable=False),
    Column('job_id',String,nullable=False),Column('ack',Text,nullable=False),Column('idempotency',String,unique=True,nullable=False),
    Column('request_hash',String,nullable=False),UniqueConstraint('node_id','generation','sequence'))


def latest_policy(c,generation):
    return c.execute(select(policies).where(policies.c.generation==generation).order_by(policies.c.sequence.desc()).limit(1)).mappings().first()


def policy_catalog(row):
    # Account provenance lives only in the control DB. The public catalog hash
    # and every native command retain the previous exact catalog schema.
    raw=json.loads(row['catalog']);owners=raw.pop('_deviceOwners',{})
    from .account_authority import validate_owners
    return raw,validate_owners(owners)


def guard_accounts(c,view,catalog,owners):
    if InternetConfiguration.model_validate(view['configuration']).wireguardAccountGuard:
        from .account_authority import authorize_device_accounts
        authorize_device_accounts(c,catalog,owners)


def guard_node_policy(service,c,workload,request):
    row=latest_policy(c,request.generation)
    if row is None:return # Old peer-only API cannot create forwarding authority.
    scope=current_scope(service,c,workload)
    if json.loads(row['controller'])!=scope:raise DomainError('forbidden','WG policy belongs to another controller instance')
    catalog,owners=policy_catalog(row)
    if InternetConfiguration.model_validate(Records(c).config()[1]).wireguardAccountGuard and request.deviceOwners!=owners:
        raise DomainError('conflict','WG node owner mapping differs from current device policy')
    if request.catalog.model_dump(mode='json')!=catalog or request.selections!=json.loads(row['selections']).get(request.nodeId,{}):
        raise DomainError('conflict','WG peer request no longer matches current device policy')


def node_intent_lock(connection,node,*,exclusive=False):
    """Freeze one node's latest WG intent; network/catalog changes stay fenced.

    Catalog authority always precedes the node lock, including on readers. This
    avoids a node reader waiting behind a queued catalog writer while the node
    writer holds shared catalog authority. Namespace is below route-session keys.
    """
    authority_advisory_lock(connection,721411)
    value=json.dumps(['internet-wg-forward-node-v1',node],separators=(',',':'))
    key=(1<<61)|(int.from_bytes(hashlib.sha256(value.encode()).digest()[:8],'big')&((1<<61)-1))
    with authority_read_scope(connection,not exclusive):
        authority_advisory_lock(connection,key)


@contextmanager
def append_transaction(store,node):
    """Commit only WG outbox/queue/audit rows under frozen shared authority."""
    with store.engine.begin() as connection:
        with authority_read_scope(connection,True):
            if connection.dialect.name=='sqlite':
                connection.exec_driver_sql('BEGIN IMMEDIATE')
            authority_advisory_lock(connection,721430)
            node_intent_lock(connection,node,exclusive=True)
            yield connection


def service_for_store(store):return WGForwardDelivery(controller_service(store))


@dataclass(frozen=True)
class AuthorizedForward:
    authority:dict
    command:dict=field(repr=False)


def exact_receipt(command,value):
    grant=command['grant'];expected=authority(grant);status='configured' if command['operation']=='configure' else 'denied'
    if (not isinstance(value,dict) or set(value)!=set(expected)|{'status','installedTuples'} or value['status']!=status
            or any(type(value[k]) is not type(v) or value[k]!=v for k,v in expected.items())
            or type(value['installedTuples']) is not int or not 0<=value['installedTuples']<=2*len(grant['paths'])
            or status=='denied' and value['installedTuples']!=0):raise DomainError('unavailable','WG forward receipt differs from immutable permission')
    return value


class WGForwardDelivery:
    def __init__(self,service):
        self.service=service;self.store=service.store;self.clock=service.clock;self.meta=RelayDelivery(service)
    def scope(self,c,w):return current_scope(self.service,c,w)
    def keys(self,scope,purpose,key,body):
        if not isinstance(key,str) or not 1<=len(key)<=128:raise DomainError('invalid_input','Bounded idempotency key required')
        return digest([scope,purpose,key]),digest(body)
    def coordinates(self,scope,revision,generation):
        if scope['revision']!=revision or scope['generation']!=generation:raise DomainError('revision_mismatch','Stale WG forwarding configuration')
    def latest(self,c,node,generation=None):
        q=select(intents).where(intents.c.node_id==node)
        if generation is not None:q=q.where(intents.c.generation==generation)
        return c.execute(q.order_by(intents.c.generation.desc(),intents.c.sequence.desc()).limit(1)).mappings().first()
    def row(self,c,ident):
        row=c.execute(select(intents).where(intents.c.id==ident).with_for_update(read=authority_is_read(c))).mappings().first()
        if not row:raise DomainError('not_found','WG forward delivery not found')
        return row
    def own(self,c,w,row):
        scope=self.scope(c,w)
        if json.loads(row['controller'])!=scope:raise DomainError('forbidden','WG forward operation belongs to another controller')
        return scope
    def policy_view(self,row):
        if row is None:return None
        catalog,_=policy_catalog(row)
        return dict(id=row['id'],sequence=row['sequence'],catalogRevision=catalog['revision'],catalogHash=catalog['policyHash'],
            selectionsDigest=digest(json.loads(row['selections'])),createdAt=row['created_at'])

    def publish(self,w,catalog,selections,expected,key,revision,generation,*,device_owners=None):
        view=self.service.controller_configuration(w,verification_proxy_ids=[])
        view,catalog,selections=validate_policy(view,catalog,selections);catalog=catalog.model_dump(mode='json')
        from .account_authority import validate_owners
        owners=validate_owners({} if device_owners is None else device_owners)
        with transaction(self.store) as c:
            scope=self.scope(c,w);self.coordinates(scope,revision,generation)
            fresh=self.meta.refreshed_view(c,view.model_dump(mode='json'))
            validate_policy(fresh,catalog,selections);guard_accounts(c,fresh,catalog,owners)
            payload=[expected,catalog,selections]+([owners] if owners else [])
            idem,hashed=self.keys(scope,'policy',key,payload)
            old=c.execute(select(policies).where(policies.c.idempotency==idem)).mappings().first()
            if old:
                if old['request_hash']!=hashed:raise DomainError('conflict','WG policy idempotency changed payload')
                return self.policy_view(old)
            previous=latest_policy(c,generation)
            if type(expected) is not int or not 0<=expected<2**32-1 or (previous['sequence'] if previous else 0)!=expected:
                raise DomainError('conflict','WG policy sequence changed')
            if previous:
                before,_=policy_catalog(previous)
                if catalog['revision']<before['revision'] or catalog['revision']==before['revision'] and catalog['policyHash']!=before['policyHash']:
                    raise DomainError('conflict','WG catalog rollback requires owner generation migration')
            row=dict(id=repository.identifier('wgpolicy'),generation=generation,sequence=expected+1,controller=preserved(scope),
                catalog=preserved({**catalog,**({'_deviceOwners':owners} if owners else {})}),selections=preserved(selections),created_at=self.clock(),idempotency=idem,request_hash=hashed)
            c.execute(insert(policies).values(**row));self.audit(c,scope,'policy',None,dict(policyId=row['id'],catalogRevision=catalog['revision']))
            return self.policy_view(row)

    def audit(self,c,scope,operation,row,details):
        c.execute(insert(audit_events).values(id=repository.identifier('audit'),host_id=row['node_id'] if row else scope['hostId'],
            actor=scope['workloadId'],action='internet.wg-forward.'+operation,operation_id=row['job_id'] if row else None,
            created_at=self.clock(),details=preserved(details)))
    def targets(self,c):
        _,raw=Records(c).config();config=InternetConfiguration.model_validate(raw);ingresses={i.vpsId for i in config.ingresses}
        return ingresses|{a['exitVpsId'] for a in Records(c).allocations() if a['active'] and a['gatewayVpsId'] in ingresses}
    def require_policy(self,c,scope,ident):
        row=latest_policy(c,scope['generation'])
        if not row or row['id']!=ident or json.loads(row['controller'])!=scope:raise DomainError('conflict','Exact latest controller WG policy required')
        return row
    def projection(self,c,view,policy,node,sequence,ttl,*,link_context=None):
        catalog,owners=policy_catalog(policy);guard_accounts(c,view,catalog,owners);selections=json.loads(policy['selections'])
        candidate=project_forward(view,catalog,selections,node,sequence,ttl=ttl,now=view['issuedAt']);contexts={};usable=set()
        for p in candidate['paths']:
            a=p['allocation']
            if a['id'] in usable:continue
            try:context=(link_context or self.meta.link_context)(c,a['id'],a['incarnation'])
            except DomainError:continue
            usable.add(a['id']);contexts[a['id']]=context
        allocations={(a['gatewayVpsId'],a['exitVpsId']):a for a in view['allocations'] if a['active']}
        filtered={g:{d:e for d,e in choices.items() if not (g==node or e==node) or allocations[g,e]['id'] in usable} for g,choices in selections.items()}
        grant=project_forward(view,catalog,filtered,node,sequence,ttl=ttl,now=view['issuedAt'])
        command=dict(operation='configure',grant=grant,configuration=dict(nodeId=node,controllerView=view,catalog=catalog,
            sequence=sequence,selections=filtered,ttlSeconds=ttl))
        return command,contexts
    def issue(self,w,node,policy_id,expected,key,revision,generation,*,ttl=300):
        if type(ttl) is not int or not 30<=ttl<=900:raise DomainError('invalid_input','Bounded WG forwarding TTL required')
        view=self.service.controller_configuration(w,verification_proxy_ids=[])
        # Only immutable outbox/audit/queue rows are appended here. Serialize
        # sequence allocation per node while freezing network/catalog metadata.
        with append_transaction(self.store,node) as c:
            scope=self.scope(c,w);self.coordinates(scope,revision,generation)
            policy=self.require_policy(c,scope,policy_id)
            catalog,owners=policy_catalog(policy);guard_accounts(c,self.meta.refreshed_view(c,view),catalog,owners)
            idem,hashed=self.keys(scope,node,key,['configure',policy_id,expected,ttl])
            old=c.execute(select(intents).where(intents.c.idempotency==idem)).mappings().first()
            if old:
                if old['request_hash']!=hashed:raise DomainError('conflict','WG forward idempotency changed payload')
                return self.view(c,old)
            if node not in self.targets(c):raise DomainError('forbidden','Node is not assigned WG forwarding')
            last=self.latest(c,node,generation)
            if type(expected) is not int or not 0<=expected<2**32-1 or (last['sequence'] if last else 0)!=expected:
                raise DomainError('conflict','WG forward sequence changed')
            view=self.meta.refreshed_view(c,view);view['issuedAt']=float(self.clock());view['validUntil']=view['issuedAt']+60
            command,links=self.projection(c,view,policy,node,expected+1,ttl)
            return self.insert(c,scope,node,expected+1,'configure',policy_id,view,command,links,idem,hashed)
    def insert(self,c,scope,node,sequence,operation,policy_id,view,command,links,idem,hashed):
        row=dict(id=repository.identifier('wgdelivery'),node_id=node,generation=scope['generation'],sequence=sequence,operation=operation,
            policy_id=policy_id,controller=preserved(scope),view=preserved(view),command=preserved(command),
            contexts=preserved(dict(target=self.meta.target(c,node),links=links)),job_id='',ack='{}',idempotency=idem,request_hash=hashed)
        row['job_id']=self.store.enqueue(node,KIND,{'deliveryId':row['id']},'wg-forward-'+row['id'],connection=c,actor=None)['id']
        c.execute(insert(intents).values(**row));self.audit(c,scope,operation,row,dict(deliveryId=row['id'],policyId=policy_id,revision=scope['revision']))
        return self.view(c,row)
    def withdraw(self,w,node,expected,key,revision,generation):
        with transaction(self.store) as c:
            scope=self.scope(c,w);self.coordinates(scope,revision,generation)
            idem,hashed=self.keys(scope,node,key,['withdraw',expected]);old=c.execute(select(intents).where(intents.c.idempotency==idem)).mappings().first()
            if old:
                if old['request_hash']!=hashed:raise DomainError('conflict','WG forward idempotency changed payload')
                return self.view(c,old)
            last=self.latest(c,node,generation);basis=self.latest(c,node)
            if type(expected) is not int or not 0<=expected<2**32-1 or not basis or (last['sequence'] if last else 0)!=expected:
                raise DomainError('conflict','Exact WG forward cancellation floor required')
            grant={**json.loads(basis['command'])['grant'],'generation':generation,'revision':revision,'sequence':expected+1}
            return self.insert(c,scope,node,expected+1,'withdraw',None,{},dict(operation='withdraw',grant=grant),{},idem,hashed)

    def validate(self,c,row,*,link_context=None):
        node_intent_lock(c,row['node_id'])
        command=json.loads(row['command']);scope=json.loads(row['controller']);validate_scope(self.store,c,scope,service=self.service)
        if self.latest(c,row['node_id'],row['generation'])['id']!=row['id']:raise DomainError('conflict','WG forward operation superseded')
        contexts=json.loads(row['contexts'])
        if self.meta.target(c,row['node_id'])!=contexts['target']:raise DomainError('conflict','WG forward target identity changed')
        if row['operation']=='withdraw':return command
        if self.clock()>=command['grant']['expiresAt']:raise DomainError('conflict','WG forwarding permission expired')
        policy=self.require_policy(c,scope,row['policy_id']);view=self.meta.refreshed_view(c,json.loads(row['view']))
        current,links=self.projection(c,view,policy,row['node_id'],row['sequence'],command['configuration']['ttlSeconds'],link_context=link_context)
        if current['grant']!=command['grant'] or current['configuration']['selections']!=command['configuration']['selections'] or links!=contexts['links']:
            raise DomainError('conflict','WG forwarding authority changed')
        return command
    def authorize(self,c,job):
        stored=c.execute(select(repository.jobs).where(repository.jobs.c.id==job['id']).with_for_update(read=authority_is_read(c))).mappings().first()
        if not stored or job['kind']!=KIND or any(stored[k]!=job.get(k) for k in ('kind','host_id','input','actor_user_id','actor_session_id')):
            raise DomainError('forbidden','WG forward job provenance changed')
        body=json.loads(job['input'])
        if set(body)!={'deliveryId'}:raise DomainError('forbidden','Exact WG forward reference required')
        row=self.row(c,body['deliveryId'])
        if row['job_id']!=job['id'] or row['node_id']!=job['host_id']:raise DomainError('forbidden','WG forward job does not own operation')
        command=self.validate(c,row);return row,command
    def authorize_job(self,job):
        state.authorize_queued_command(self.store,job)
        with transaction(self.store,read_authority=True) as c:
            row,command=self.authorize(c,job);return AuthorizedForward(authority(command['grant']),command)
    def acknowledge(self,job,value):
        body=json.loads(job['input'])
        if set(body)!={'deliveryId'}:raise DomainError('forbidden','Exact WG forward reference required')
        with receipt_transaction(self.store,intents,body['deliveryId'],user_owned=bool(job.get('actor_user_id'))) as c:
            state.authorize_queued_command(self.store,job);row,command=self.authorize(c,job);exact_receipt(command,value);checkpoint(c)
            previous=json.loads(row['ack'])
            if previous and previous['receipt']!=value:raise DomainError('conflict','WG immutable ACK differs')
            c.execute(update(intents).where(intents.c.id==row['id']).values(ack=preserved(previous or dict(receipt=value,acknowledgedAt=self.clock()))))
            return {'receipt':value}
    def view(self,c,row,*,link_context=None):
        command=json.loads(row['command']);grant=command['grant'];ack=json.loads(row['ack']);confirmed=False;current=False
        try:
            if ack:exact_receipt(command,ack['receipt']);confirmed=True
        except (DomainError,KeyError,TypeError,ValueError):pass
        try:self.validate(c,row,link_context=link_context);current=True
        except DomainError:pass
        return dict(id=row['id'],nodeId=row['node_id'],policyId=row['policy_id'],operation=row['operation'],generation=row['generation'],
            revision=grant['revision'],sequence=row['sequence'],catalogRevision=grant['catalogRevision'],catalogHash=grant['catalogHash'],
            issuedAt=grant['issuedAt'],expiresAt=grant['expiresAt'],operationId=row['job_id'],
            operationStatus=c.scalar(select(repository.jobs.c.status).where(repository.jobs.c.id==row['job_id'])),
            confirmed=confirmed,current=current,grantDigest=authority(grant)['grantDigest'])
    def get(self,w,ident):
        from .inventory_projection import controller_projection
        def build(c,scope):
            row=self.row(c,ident)
            if json.loads(row['controller'])!=scope:
                raise DomainError('forbidden','WG forward operation belongs to another controller')
            return self.view(c,row)
        return controller_projection(self.service,w,build)
    def inventory(self,w):
        from .inventory_projection import controller_inventory
        def build(c,scope):
            policy=latest_policy(c,scope['generation']);own_policy=policy and json.loads(policy['controller'])==scope
            desired=self.targets(c);nodes=set(desired)|set(c.execute(select(intents.c.node_id)).scalars());result=[]
            # Reuse public pair metadata only inside this consistent snapshot;
            # actual job authorization independently freezes current authority.
            # Dispatch/configure/ACK use the default uncached authorization.
            link_context=_ReadLinkContexts(self.meta,c) if c.dialect.name=='postgresql' else self.meta.link_context
            for node in sorted(nodes):
                row=self.latest(c,node,scope['generation']);own=row and json.loads(row['controller'])==scope
                denied=bool(row and row['operation']=='withdraw' and json.loads(row['command'])['grant']['revision']>=scope['revision'])
                result.append(dict(nodeId=node,desired=node in desired,sequence=row['sequence'] if row else 0,denied=denied,delivery=self.view(c,row,link_context=link_context) if own else None))
            return dict(issuedAt=self.clock(),validUntil=self.clock()+30,revision=scope['revision'],generation=scope['generation'],
                policySequence=policy['sequence'] if policy else 0,policy=self.policy_view(policy) if own_policy else None,nodes=result)
        return controller_inventory(self.service,w,build)
