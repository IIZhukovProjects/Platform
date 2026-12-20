"""Controller-instance-owned relay outbox. Jobs contain immutable references only."""
from platform_backend.infrastructure.database import authority_is_read
from copy import deepcopy
from dataclasses import dataclass,field
import hashlib,json,math,time
from sqlalchemy import Table,Column,String,Integer,BigInteger,Text,Float,UniqueConstraint,select,insert,update,func
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import metadata
from platform_backend.infrastructure.execution import checkpoint
from platform_backend.modules.vps import repository,service as state
from platform_backend.modules.vps.state_repository import agents,audit_events
from platform_backend.modules.vps.control_routes import transaction
from platform_backend.modules.observability.repository import workload_identities
from platform_backend.modules.secrets.protected_credentials import credential,PROXY_SIGNING
from .egress_repository import Records
from .egress_contracts import InternetConfiguration
from .relay_policy import project_relay,PublicRelayPlan,digest
from .relay_credentials import RelayTLSCredentials
from .transport_credentials import SYSTEM,canonical,deliveries as transport_intents
from .transport_delivery import TransportDelivery,batches
from .transport_controller import current_scope,validate_scope
from .receipt_transaction import receipt_transaction
from .inspection_reference import InspectionReference,bound_target
from . import inspection_window

KIND='internet.relay.dispatch'
HEALTH_SECONDS=30
# Queue/execution time is not measurement age. A receipt still expires 30s
# after checkedAt and must pass every current authority/fencing check.
PROBE_DEADLINE_SECONDS=120
intents=Table('internet_relay_deliveries',metadata,
    Column('id',String,primary_key=True),Column('component_id',String,nullable=False),Column('node_id',String,nullable=False),
    Column('generation',Integer,nullable=False),Column('sequence',BigInteger,nullable=False),Column('operation',String,nullable=False),
    Column('controller',Text,nullable=False),Column('view',Text,nullable=False),Column('plan',Text,nullable=False),
    Column('contexts',Text,nullable=False),Column('job_id',String,nullable=False),Column('ack',Text,nullable=False),
    Column('idempotency',String,unique=True,nullable=False),Column('request_hash',String,nullable=False),
    UniqueConstraint('component_id','generation','sequence'))
probes=Table('internet_relay_probes',metadata,
    Column('id',String,primary_key=True),Column('delivery_id',String,nullable=False,index=True),
    Column('sequence',Integer,nullable=False),Column('issued_at',Float,nullable=False),Column('expires_at',Float,nullable=False),Column('job_id',String,nullable=False),
    Column('ack',Text,nullable=False),Column('idempotency',String,unique=True,nullable=False),UniqueConstraint('delivery_id','sequence'))


def preserved(value):return json.dumps(value,separators=(',',':'),ensure_ascii=False)
def public_plan(row):
    value=json.loads(row['plan']);return PublicRelayPlan(value['configuration'],value['grant'],value['tls'])
def service_for_store(store):
    from .transport_controller import controller_service
    return RelayDelivery(controller_service(store))


@dataclass(frozen=True)
class AuthorizedRelay:
    operation:str
    authority:dict
    command:dict|None=field(default=None,repr=False)


def exact_receipt(operation,grant,value,clock,probe=None,configuration=None):
    fields=set(grant)|{'status'};status={'configure':'configured','withdraw':'denied','inspect':'http-ready'}[operation]
    if operation=='inspect':
        fields|={'protocol','checkedAt'}
        if isinstance(value,dict) and 'relayMetrics' in value:
            from .relay_metrics import relay_metric_sample
            try:relay_metric_sample(value['relayMetrics'],value.get('checkedAt'))
            except ValueError:raise DomainError('unavailable','Invalid native relay telemetry') from None
            fields.add('relayMetrics')
        if isinstance(value,dict) and 'originHealth' in value:
            from .origin_health import origin_evidence
            origin_evidence(value['originHealth'],configuration,value.get('checkedAt',clock()));fields.add('originHealth')
    if (not isinstance(value,dict) or set(value)!=fields or value['status']!=status
            or any(type(value[k]) is not type(grant[k]) or value[k]!=grant[k] for k in grant)):
        raise DomainError('unavailable','Native relay receipt differs from immutable authority')
    if operation=='inspect':
        checked=value['checkedAt'];now=clock()
        if (probe is None or value['protocol']!='http-relay-admission-v1' or type(checked) not in (int,float)
                or not math.isfinite(checked) or not probe['issued_at']-2<=checked<=now+2
                or checked+HEALTH_SECONDS<=now or checked>=grant['expiresAt'] or now>=probe['expires_at']):
            raise DomainError('unavailable','Relay readiness is stale or from another probe')
    return value


class _ReadLinkContexts:
    """Public pair metadata local to one transaction and original deadline.

    Permission checks retain frozen authority and row barriers. Inventory hints
    instead use one repeatable-read, read-only snapshot, followed by a separate
    live controller check. Neither form caches health or grants across calls.
    """
    def __init__(self,delivery,connection):
        if connection.dialect.name!='postgresql' or not authority_is_read(connection):
            raise ValueError('Locked PostgreSQL authority read required')
        self.delivery=delivery;self.connection=connection
        self.transaction=connection.get_transaction();self.values={}
        if self.transaction is None:raise ValueError('Active authority transaction required')

    def __call__(self,connection,link,incarnation):
        if (connection is not self.connection or connection.get_transaction() is not self.transaction
                or not authority_is_read(connection)):
            raise ValueError('Pair metadata cannot outlive its locked authority read')
        if type(incarnation) is not int or incarnation<1:
            raise DomainError('invalid_input','Exact data transport incarnation required')
        key=(link,incarnation)
        if key not in self.values:
            self.values[key]=self.delivery._checked_link_context(connection,link,incarnation)
        context,until=self.values[key]
        if self.delivery.clock()>=until:
            raise DomainError('conflict','Data transport permission expired during inventory')
        return deepcopy(context)


class RelayDelivery:
    def __init__(self,service):
        self.service=service;self.store=service.store;self.secrets=service.secrets;self.clock=service.clock
        self.tls=RelayTLSCredentials(self.store,self.secrets,clock=self.clock)
        self.transport=TransportDelivery(self.store,self.secrets,clock=self.clock,controller_service=service)

    def scope(self,c,w):return current_scope(self.service,c,w)
    def row(self,c,ident):
        value=c.execute(select(intents).where(intents.c.id==ident).with_for_update(read=authority_is_read(c))).mappings().first()
        if not value:raise DomainError('not_found','Relay delivery not found')
        return value
    def latest(self,c,component,generation=None):
        query=select(intents).where(intents.c.component_id==component)
        if generation is not None:query=query.where(intents.c.generation==generation)
        return c.execute(query.order_by(intents.c.generation.desc(),intents.c.sequence.desc()).limit(1)).mappings().first()
    def scoped(self,c,w,row):
        scope=self.scope(c,w)
        if json.loads(row['controller'])!=scope:raise DomainError('forbidden','Relay delivery belongs to another controller scope')
        return scope

    def target(self,c,node):
        host=c.execute(select(repository.hosts).where(repository.hosts.c.id==node).with_for_update(read=authority_is_read(c), key_share=not authority_is_read(c))).mappings().first()
        agent=c.execute(select(agents).where(agents.c.host_id==node).with_for_update(read=authority_is_read(c))).mappings().first()
        if (not host or host['status']!='ready' or not agent or agent['status']!='ready' or agent['desired_status']=='revoked'
                or not agent['remote_identity'] or agent['observed_version']!=agent['desired_version']):
            raise DomainError('conflict','Relay target requires a confirmed current native agent')
        from platform_backend.modules.vps.control_delivery import numeric
        public=json.loads(host['public']);pin=public.get('hostKeyFingerprint')
        if not pin:raise DomainError('conflict','Relay target requires confirmed host identity')
        return {'address':numeric(host),'sshPin':pin,'nativeIdentity':agent['remote_identity']}

    def link_context(self,c,link,incarnation):
        return self._checked_link_context(c,link,incarnation)[0]

    def _checked_link_context(self,c,link,incarnation):
        _,raw=Records(c).config()
        if not raw:raise DomainError('conflict','Internet assignments are not configured')
        config=InternetConfiguration.model_validate(raw)
        latest=c.execute(select(transport_intents).where(transport_intents.c.link_id==link,
            transport_intents.c.generation==config.ownerGeneration).order_by(transport_intents.c.sequence.desc()).limit(1)).mappings().first()
        batch=c.execute(select(batches).where(batches.c.credential_id==latest['id'])).mappings().first() if latest else None
        if not batch or batch['operation']!='configure' or not self.transport.confirmed(c,batch):
            raise DomainError('conflict','Relay requires configured paired native transport')
        # Public authority checks the complete configured pair, including the
        # foreign host identity/credentials, regardless of requested endpoint.
        context=self.transport.credentials.checked_context(SYSTEM,latest['id'],link,incarnation,connection=c)
        return context,json.loads(latest['intent'])['expiresAt']

    def refreshed_view(self,c,view):
        value=deepcopy(view);records=Records(c);revision,raw=records.config()
        if revision!=view['revision'] or raw!=view['configuration']:raise DomainError('revision_mismatch','Relay configuration changed')
        # Lock inventory and subjects before deriving current authorization; final ACK
        # cannot cross a source detach or consumer revoke after this snapshot.
        rows={r['id']:r for r in c.execute(select(repository.hosts).order_by(repository.hosts.c.id).with_for_update(read=authority_is_read(c), key_share=not authority_is_read(c))).mappings()}
        list(c.execute(select(workload_identities.c.id).order_by(workload_identities.c.id).with_for_update(read=authority_is_read(c))))
        nodes=[]
        for old in view['nodes']:
            host=rows.get(old['vpsId']);public=json.loads(host['public']) if host else {}
            nodes.append(dict(vpsId=old['vpsId'],name=host['name'] if host else old['vpsId'],status=host['status'] if host else 'detached',
                transportHost=public.get('sshHost'),meshAddress=host['mesh_ip'] if host else None,
                labels={k:v for k,v in public.get('labels',{}).items() if k in ('type','region','vpn.proxy','vpn.ingress','vpn.exit')}))
        value['nodes']=nodes;value['allocations']=records.allocations();value['revokedSubjects']=records.inactive_subjects()
        config=InternetConfiguration.model_validate(raw)
        value['retiringNodes']=sorted(self.service._retiring_nodes(records,revision,self.service._required_nodes(config)))
        disabled=[]
        for binding in config.bindings:
            try:self.service._catalog_scope(binding,c)
            except DomainError as error:
                if error.code not in ('forbidden','not_found'):raise
                disabled.append(binding.id)
        value['disabledBindingIds']=sorted(disabled)
        return value

    def validate_plan(self,c,row,*,link_context=None):
        plan=public_plan(row);scope=json.loads(row['controller'])
        if self.latest(c,row['component_id'],row['generation'])['id']!=row['id']:
            raise DomainError('conflict','Relay delivery was superseded')
        contexts=json.loads(row['contexts'])
        if self.target(c,row['node_id'])!=contexts['target']:raise DomainError('conflict','Relay native identity changed')
        if row['operation']=='withdraw':return plan
        if self.clock()>=plan.grant['expiresAt']:raise DomainError('conflict','Relay permission expired')
        refs=plan.configuration['linkIncarnations']
        for link,inc in refs.items():
            if (link_context or self.link_context)(c,link,inc)!=contexts['links'][link]:raise DomainError('conflict','Relay peer identity changed')
        config=InternetConfiguration.model_validate(json.loads(row['view'])['configuration'])
        for proxy in config.proxies:
            if proxy.vpsId in plan.configuration['spec']['snapshot']['proxyKeys']:
                credential(c,proxy.signingSecretRef,proxy.signingSecretVersion,PROXY_SIGNING)
        tls=None
        if plan.tls:
            tls=self.tls.for_node(c,row['node_id'],scope['revision'],scope['generation'],plan.tls['credentialRef'],plan.tls['credentialVersion'])
            if tls!=plan.tls:raise DomainError('conflict','Relay TLS identity changed')
        view=self.refreshed_view(c,json.loads(row['view']))
        current=project_relay(view,row['node_id'],plan.grant['role'],row['sequence'],data_link_id=plan.configuration['dataLinkId'],
            available_links=list(refs),tls=tls,expires_at=plan.grant['expiresAt'],now=view['issuedAt'])
        if current.configuration!=plan.configuration or current.grant!=plan.grant:
            raise DomainError('conflict','Relay authorization changed after planning')
        return plan

    def request_keys(self,scope,component,idempotency,request):
        if not isinstance(idempotency,str) or not 1<=len(idempotency)<=128:raise DomainError('invalid_input','Bounded idempotency key required')
        return digest([scope,component,idempotency],sorted_keys=True),digest(request,sorted_keys=True)
    def enqueue(self,c,scope,row,probe=None):
        job=self.store.enqueue(row['node_id'],KIND,{'deliveryId':row['id'],'probeId':probe},
            'relay-'+row['id']+'-'+(probe or row['operation']),connection=c,actor=None)
        return job['id']
    def audit(self,c,scope,row):
        c.execute(insert(audit_events).values(id=repository.identifier('audit'),host_id=row['node_id'],actor=scope['workloadId'],
            action='internet.relay.'+row['operation'],operation_id=row['job_id'],created_at=self.clock(),details=canonical(
                {'deliveryId':row['id'],'componentId':row['component_id'],'revision':scope['revision'],'generation':scope['generation']})))

    def issue(self,w,node,role,link,expected,idempotency,*,ttl=300,revision=None,generation=None):
        if type(expected) is not int or expected<0 or type(ttl) is not int or not 30<=ttl<=900:
            raise DomainError('invalid_input','Exact relay sequence and bounded TTL required')
        component=digest([node,role,link],sorted_keys=True)[:24]
        with transaction(self.store) as c:
            scope=self.scope(c,w)
            if (revision is not None and revision!=scope['revision']) or (generation is not None and generation!=scope['generation']):raise DomainError('revision_mismatch','Relay request has stale controller configuration')
            idem,hashed=self.request_keys(scope,component,idempotency,['configure',expected,ttl])
            old=c.execute(select(intents).where(intents.c.idempotency==idem)).mappings().first()
            if old:
                if old['request_hash']!=hashed:raise DomainError('conflict','Relay idempotency belongs to another request')
                return self.view(c,old)
            peers={node} if role=='proxy' else {a['gatewayVpsId'] for a in Records(c).allocations() if a['id']==link and a['exitVpsId']==node and a['active']}
        # Independent audited signing-key reads cannot hold SQLite's write lock.
        view=self.service.controller_configuration(w,verification_proxy_ids=peers)
        with transaction(self.store) as c:
            if self.scope(c,w)!=scope:raise DomainError('forbidden','Controller changed during relay planning')
            old=c.execute(select(intents).where(intents.c.idempotency==idem)).mappings().first()
            if old:
                if old['request_hash']!=hashed:raise DomainError('conflict','Relay idempotency belongs to another request')
                return self.view(c,old)
            last=self.latest(c,component,scope['generation'])
            if (last['sequence'] if last else 0)!=expected:raise DomainError('conflict','Relay sequence changed')
            if expected>=2**32-1:raise DomainError('conflict','Relay sequence exhausted')
            target=self.target(c,node);links={}
            for a in Records(c).allocations():
                if not a['active'] or not ((role=='proxy' and a['gatewayVpsId']==node) or (role=='exit' and a['id']==link and a['exitVpsId']==node)):continue
                try:links[a['id']]=self.link_context(c,a['id'],a['incarnation'])
                except DomainError:
                    if role=='exit':raise
            view=self.refreshed_view(c,view)
            peers={node} if role=='proxy' else {a['gatewayVpsId'] for a in view['allocations'] if a['id']==link}
            for proxy in InternetConfiguration.model_validate(view['configuration']).proxies:
                if proxy.vpsId in peers:credential(c,proxy.signingSecretRef,proxy.signingSecretVersion,PROXY_SIGNING)
            tls=self.tls.prepare(SYSTEM,node,scope['revision'],scope['generation'],connection=c) if role=='proxy' else None
            view['issuedAt']=float(self.clock());view['validUntil']=view['issuedAt']+60
            plan=project_relay(view,node,role,expected+1,data_link_id=link,available_links=list(links),tls=tls,
                expires_at=view['issuedAt']+ttl,now=view['issuedAt'])
            # Signing refs are rechecked after the independent read.
            for proxy in InternetConfiguration.model_validate(view['configuration']).proxies:
                if proxy.vpsId in plan.configuration['spec']['snapshot']['proxyKeys']:
                    credential(c,proxy.signingSecretRef,proxy.signingSecretVersion,PROXY_SIGNING)
            row=dict(id=repository.identifier('rdelivery'),component_id=component,node_id=node,generation=scope['generation'],sequence=expected+1,
                operation='configure',controller=canonical(scope),view=preserved(view),
                plan=preserved({'configuration':plan.configuration,'grant':plan.grant,'tls':plan.tls}),contexts=canonical({'target':target,'links':links}),
                job_id='',ack='{}',idempotency=idem,request_hash=hashed)
            row['job_id']=self.enqueue(c,scope,row);c.execute(insert(intents).values(**row));self.audit(c,scope,row)
            return self.view(c,row)

    def withdraw(self,w,component,expected,idempotency,*,revision=None,generation=None):
        with transaction(self.store) as c:
            scope=self.scope(c,w)
            if (revision is not None and revision!=scope['revision']) or (generation is not None and generation!=scope['generation']):raise DomainError('revision_mismatch','Relay cancellation has stale controller configuration')
            idem,hashed=self.request_keys(scope,component,idempotency,['withdraw',expected])
            old=c.execute(select(intents).where(intents.c.idempotency==idem)).mappings().first()
            if old:
                if old['request_hash']!=hashed:raise DomainError('conflict','Relay idempotency belongs to another request')
                return self.view(c,old)
            last=self.latest(c,component,scope['generation']);basis=self.latest(c,component)
            if type(expected) is not int or not basis or (last['sequence'] if last else 0)!=expected or expected>=2**32-1:
                raise DomainError('conflict','Exact existing relay cancellation floor required')
            plan=public_plan(basis);grant={**plan.grant,'generation':scope['generation'],'revision':scope['revision'],'sequence':expected+1}
            row=dict(id=repository.identifier('rdelivery'),component_id=component,node_id=basis['node_id'],generation=scope['generation'],sequence=expected+1,
                operation='withdraw',controller=canonical(scope),view='{}',plan=preserved({'configuration':plan.configuration,'grant':grant,'tls':None}),
                contexts=canonical({'target':self.target(c,basis['node_id']),'links':{}}),job_id='',ack='{}',idempotency=idem,request_hash=hashed)
            row['job_id']=self.enqueue(c,scope,row);c.execute(insert(intents).values(**row));self.audit(c,scope,row)
            return self.view(c,row)

    def job_reference(self,c,job):
        if job['kind']!=KIND:raise DomainError('forbidden','Not a relay operation')
        stored=c.execute(select(repository.jobs).where(repository.jobs.c.id==job['id']).with_for_update(read=authority_is_read(c))).mappings().first()
        if not stored or any(stored[k]!=job.get(k) for k in ('kind','host_id','input','actor_user_id','actor_session_id')):
            raise DomainError('forbidden','Relay job differs from stored operation')
        body=json.loads(job['input'])
        if set(body)!={'deliveryId','probeId'}:raise DomainError('forbidden','Exact relay operation reference required')
        row=self.row(c,body['deliveryId']);validate_scope(self.store,c,json.loads(row['controller']),service=self.service)
        if job['host_id']!=row['node_id']:raise DomainError('forbidden','Relay target differs from operation')
        operation=row['operation'];probe=None
        if body['probeId'] is not None:
            probe=c.execute(select(probes).where(probes.c.id==body['probeId'],probes.c.delivery_id==row['id']).with_for_update(read=authority_is_read(c))).mappings().first()
            if not probe or probe['job_id']!=job['id'] or row['operation']!='configure' or self.clock()>=probe['expires_at']:
                raise DomainError('conflict','Relay probe expired or was superseded')
            inspection_window.authorize(c,probes,probes.c.delivery_id,row['id'],probe['id'],self.clock())
            operation='inspect'
        elif row['job_id']!=job['id']:raise DomainError('forbidden','Relay job does not own delivery')
        return row,probe,operation

    def inspection_reference(self,job):
        """Public stored command reference, never a current relay permission."""
        state.authorize_queued_command(self.store,job)
        with transaction(self.store,read_authority=True) as c:
            row,probe,operation=self.job_reference(c,job)
            if operation!='inspect':raise DomainError('forbidden','An inspection job reference is required')
            bound_target(c,row['node_id'],json.loads(row['contexts'])['target'])
            return InspectionReference(public_plan(row).grant)

    def authorize(self,c,job,*,read_keys=False):
        row,probe,operation=self.job_reference(c,job)
        plan=self.validate_plan(c,row)
        command=None
        if operation=='configure' and read_keys:
            bundle=self.tls.for_node(c,row['node_id'],plan.grant['revision'],plan.grant['generation'],plan.tls['credentialRef'],plan.tls['credentialVersion'],read=True).payload if plan.tls else None
            command=plan.command(bundle)
        elif operation!='configure':command={'operation':operation,'grant':plan.grant}
        return AuthorizedRelay(operation,plan.grant,command),row,probe
    def authorize_job(self,job,*,read_keys=False):
        state.authorize_queued_command(self.store,job)
        # Inspect/withdraw and exit configurations contain no private material.
        # Select that path from the fully validated stored plan, never from an
        # untrusted job hint. Keep its locks through public payload projection.
        with transaction(self.store,read_authority=True) as c:
            authorized,row,_=self.authorize(c,job,read_keys=False)
            if not read_keys or authorized.operation!='configure':return authorized
            plan=public_plan(row)
            if plan.tls is None:
                return AuthorizedRelay(authorized.operation,authorized.authority,plan.command())
        # Proxy TLS reads must commit their secret audit. Revalidate everything
        # after closing the public snapshot; never upgrade held shared locks or
        # carry an old plan/authority across the transaction boundary.
        with transaction(self.store) as c:return self.authorize(c,job,read_keys=True)[0]

    def acknowledge(self,job,value):
        body=json.loads(job['input'])
        if set(body)!={'deliveryId','probeId'}:raise DomainError('forbidden','Exact relay operation reference required')
        target_table=probes if body['probeId'] is not None else intents
        target_id=body['probeId'] if body['probeId'] is not None else body['deliveryId']
        with receipt_transaction(self.store,target_table,target_id,user_owned=bool(job.get('actor_user_id'))) as c:
            state.authorize_queued_command(self.store,job)
            authorized,row,probe=self.authorize(c,job)
            exact_receipt(authorized.operation,authorized.authority,value,self.clock,probe,public_plan(row).configuration)
            checkpoint(c);table=probes if probe else intents;target=probe or row
            previous=json.loads(target['ack'])
            if previous and previous['receipt']!=value:raise DomainError('conflict','Relay immutable ACK already differs')
            ack=previous or {'receipt':value,'acknowledgedAt':self.clock()}
            c.execute(update(table).where(table.c.id==target['id']).values(ack=preserved(ack)))
            return {'receipt':value}

    def probe(self,w,ident,idempotency,*,accepted_only=False):
        from .probe_transaction import probe_transaction
        with probe_transaction(self.store, intents, ident, authorize=lambda c:self.scope(c,w)) as (c,_scope):
            row=self.row(c,ident);scope=self.scoped(c,w,row);self.validate_plan(c,row)
            if row['operation']!='configure' or not self.confirmed(row):raise DomainError('conflict','Configured relay required for readiness probe')
            self.request_keys(scope,row['component_id'],idempotency,['inspect',ident])
            idem=digest([scope,ident,idempotency],sorted_keys=True)
            old=c.execute(select(probes).where(probes.c.idempotency==idem)).mappings().first()
            if not old:
                inspection_window.admit(c,probes,probes.c.delivery_id,ident,self.clock())
                sequence=c.scalar(select(probes.c.sequence).where(probes.c.delivery_id==ident).order_by(probes.c.sequence.desc()).limit(1)) or 0
                now=float(self.clock());probe=dict(sequence=sequence+1,id=repository.identifier('rprobe'),delivery_id=ident,issued_at=now,
                    expires_at=min(now+PROBE_DEADLINE_SECONDS,public_plan(row).grant['expiresAt']),job_id='',ack='{}',idempotency=idem)
                probe['job_id']=self.enqueue(c,scope,row,probe['id']);c.execute(insert(probes).values(**probe))
            if accepted_only:
                from .probe_receipts import accepted_probe
                selected=old if old else probe
                return accepted_probe(selected,ident,[dict(nodeId=row['node_id'],operationId=selected['job_id'])])
            return self.view(c,row)

    def confirmed(self,row):
        try:
            ack=json.loads(row['ack'])
            if not ack:return False
            exact_receipt(row['operation'],public_plan(row).grant,ack['receipt'],self.clock)
            return True
        except (DomainError,KeyError,TypeError,ValueError):return False

    def current_health_until(self,c,row):
        # Only callers which revalidated this exact current intent may use the
        # result. An in-flight probe cannot extend the previous proof's TTL.
        return self._health_until(c,row,lock_status=True)

    def has_health_candidate(self,c,row):
        """Negative-only preflight; never evidence authorizing a route.

        Avoid taking job locks before scope/host/credential locks. A true hint
        must be followed by the original complete authorization and locked
        health read; concurrent failure, expiry or revocation still wins there.
        """
        until=self._health_until(c,row,lock_status=False)
        return until is not None and until>self.clock()

    def _health_until(self,c,row,*,lock_status):
        if row['operation']!='configure' or not self.confirmed(row):return None
        plan=public_plan(row)
        for probe in c.execute(select(probes).where(probes.c.delivery_id==row['id'],
                probes.c.expires_at>self.clock()).order_by(probes.c.sequence.desc())).mappings():
            query=select(repository.jobs.c.status).where(repository.jobs.c.id==probe['job_id'])
            if lock_status:query=query.with_for_update(read=authority_is_read(c))
            status=c.scalar(query)
            if status in ('failed','cancelled','outcome-unknown'):return None
            ack=json.loads(probe['ack'])
            if ack:
                try:exact_receipt('inspect',plan.grant,ack['receipt'],self.clock,probe,plan.configuration)
                except (DomainError,KeyError,TypeError,ValueError):return None
                return min(probe['expires_at'],ack['receipt']['checkedAt']+HEALTH_SECONDS,plan.grant['expiresAt'])
            if status not in ('queued','running','retrying','pending','cancel_requested'):return None
        return None

    def probe_pending(self,c,probe):
        if json.loads(probe['ack']):return False
        status=c.scalar(select(repository.jobs.c.status).where(repository.jobs.c.id==probe['job_id']).with_for_update(read=authority_is_read(c)))
        return status in ('queued','running','retrying','pending','cancel_requested')

    def current_origin_health(self,c,row):
        if self.current_health_until(c,row) is None:return None
        plan=public_plan(row)
        for probe in c.execute(select(probes).where(probes.c.delivery_id==row['id'],
                probes.c.expires_at>self.clock()).order_by(probes.c.sequence.desc())).mappings():
            status=c.scalar(select(repository.jobs.c.status).where(repository.jobs.c.id==probe['job_id']))
            if status in ('failed','cancelled','outcome-unknown'):return None
            ack=json.loads(probe['ack'])
            if ack:
                health=ack['receipt'].get('originHealth')
                if health is None:return None
                try:
                    from .origin_health import origin_evidence
                    return origin_evidence(health,plan.configuration,self.clock())
                except DomainError:return None
            if status not in ('queued','running','retrying','pending','cancel_requested'):return None
        return None

    def view(self,c,row,*,link_context=None):
        plan=public_plan(row);probe=c.execute(select(probes).where(probes.c.delivery_id==row['id']).order_by(probes.c.sequence.desc()).limit(1)).mappings().first()
        healthy=None;current=False
        try:
            validate_scope(self.store,c,json.loads(row['controller']),service=self.service);self.validate_plan(c,row,link_context=link_context)
            current=True;healthy=self.current_health_until(c,row)
        except DomainError:pass
        return {'id':row['id'],'componentId':row['component_id'],'nodeId':row['node_id'],'operation':row['operation'],
            'generation':row['generation'],'sequence':row['sequence'],'revision':plan.grant['revision'],'expiresAt':plan.grant['expiresAt'],
            'operationId':row['job_id'],'operationStatus':c.scalar(select(repository.jobs.c.status).where(repository.jobs.c.id==row['job_id'])),
            'issuedAt':plan.configuration['spec']['snapshot']['issuedAt'],'dataLinkIds':sorted(plan.configuration['linkIncarnations']),
            'confirmed':self.confirmed(row),'current':current,'healthyUntil':healthy,
            'originHealth':self.current_origin_health(c,row) if current and healthy is not None else None,
            'probe':None if not probe else {'id':probe['id'],'issuedAt':probe['issued_at'],'expiresAt':probe['expires_at'],
                'pending':self.probe_pending(c,probe),'operationId':probe['job_id']}}
    def get(self,w,ident):
        from .inventory_projection import controller_projection
        def build(c,scope):
            row=self.row(c,ident)
            if json.loads(row['controller'])!=scope:
                raise DomainError('forbidden','Relay delivery belongs to another controller scope')
            return self.view(c,row)
        return controller_projection(self.service,w,build)


    def retired_components(self,c,known):
        # History is durable, but inventory needs only one identity per removed
        # component. Rank narrow columns first: do not transfer every historical
        # view/plan/context/receipt into Python on each controller poll. Preserve
        # the former first-generation/first-sequence identity selection. These
        # rows describe withdrawal targets, never current positive authority.
        history=select(intents.c.id,func.row_number().over(
            partition_by=intents.c.component_id,
            order_by=(intents.c.generation,intents.c.sequence)).label('ordinal'))
        if known:history=history.where(intents.c.component_id.not_in(known))
        ranked=history.subquery()
        return c.execute(select(intents.c.component_id,intents.c.node_id,intents.c.plan)
            .join(ranked,intents.c.id==ranked.c.id).where(ranked.c.ordinal==1)).mappings()

    def inventory(self,w):
        from .inventory_projection import controller_inventory
        def build(c,scope):
            _,raw=Records(c).config();config=InternetConfiguration.model_validate(raw)
            proxy_ids={g.vpsId for g in config.topology.gateways if 'proxy' in g.roles}
            components={digest([node,'proxy',None],sorted_keys=True)[:24]:{'nodeId':node,'role':'proxy','dataLinkId':None,'desired':True} for node in proxy_ids}
            for a in Records(c).allocations():
                if a['active'] and a['gatewayVpsId'] in proxy_ids:
                    components[digest([a['exitVpsId'],'exit',a['id']],sorted_keys=True)[:24]]={'nodeId':a['exitVpsId'],'role':'exit','dataLinkId':a['id'],'desired':True}
            for row in self.retired_components(c,tuple(components)):
                plan=public_plan(row);components[row['component_id']]={'nodeId':row['node_id'],'role':plan.grant['role'],'dataLinkId':plan.configuration['dataLinkId'],'desired':False}
            # Public availability is derived here, never from app-ready flags.
            link_context=_ReadLinkContexts(self,c) if c.dialect.name=='postgresql' else self.link_context
            available={}
            for a in Records(c).allocations():
                if not a['active'] or a['gatewayVpsId'] not in proxy_ids:continue
                try:link_context(c,a['id'],a['incarnation'])
                except DomainError:continue
                available.setdefault(a['gatewayVpsId'],[]).append(a['id'])
            result=[]
            for ident,component in sorted(components.items()):
                row=self.latest(c,ident,scope['generation']);own=row and json.loads(row['controller'])==scope
                denied=bool(row and row['operation']=='withdraw' and public_plan(row).grant['revision']>=scope['revision'])
                links=sorted(available.get(component['nodeId'],[])) if component['role']=='proxy' else (
                    [component['dataLinkId']] if any(component['dataLinkId'] in ids for ids in available.values()) else [])
                result.append({**component,'componentId':ident,'sequence':row['sequence'] if row else 0,'denied':denied,
                    'availableDataLinkIds':links,'delivery':self.view(c,row,link_context=link_context) if own else None})
            return {'issuedAt':self.clock(),'validUntil':self.clock()+30,'revision':scope['revision'],'generation':scope['generation'],'components':result,'inspectionWindow':inspection_window.capability()}
        return controller_inventory(self.service,w,build)
