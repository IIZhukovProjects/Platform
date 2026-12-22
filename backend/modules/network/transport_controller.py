"""Instance-bound transport delegation; apps never receive keys or operator tokens."""
from platform_backend.infrastructure.database import authority_is_read
import json
import math
from types import SimpleNamespace
from sqlalchemy import select
from platform_backend.modules.observability.repository import workload_identities
from platform_backend.modules.vps.repository import hosts
from platform_backend.modules.vps.state_repository import agents
from platform_backend.common.errors import DomainError
from .egress_contracts import InternetConfiguration
from .egress_repository import Records,EgressRepository
from .transport_credentials import SYSTEM
from .transport_delivery import TransportDelivery
from . import inspection_window

PATH='/api/v1/network/internet/controller/transports'


def controller_service(store):
    from platform_backend.modules.projects.repository import ProjectRepository
    from platform_backend.modules.observability.repository import WorkloadRepository
    from platform_backend.modules.secrets.repository import SecretRepository
    from platform_backend.modules.secrets.service import SecretService
    from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
    from .egress_service import InternetEgressService
    catalog=ProjectRepository(store.engine)
    secrets=SecretService(SecretRepository(store.engine),catalog,EncryptedSecretStorage(store.config,store.cipher))
    return InternetEgressService(EgressRepository(store.engine),catalog,store,secrets,
        SimpleNamespace(repository=WorkloadRepository(store.engine)))


def current_scope(service,connection,workload):
    records=Records(connection)
    # Row locks linearize final ACK with workload revocation and controller detach.
    identity=connection.execute(select(workload_identities).where(
        workload_identities.c.id==workload['id']).with_for_update(read=authority_is_read(connection))).mappings().first()
    if not identity or identity['revoked']:raise DomainError('forbidden','A live controller workload is required')
    current,location=service._workload(records,workload)
    host=connection.execute(select(hosts).where(hosts.c.id==location['host_id']).with_for_update(read=authority_is_read(connection), key_share=not authority_is_read(connection))).mappings().first()
    if not host or host['status']=='detached':raise DomainError('forbidden','Controller VPS is unavailable')
    revision,raw=records.config()
    if not raw:raise DomainError('unavailable','Internet configuration is not installed')
    config=InternetConfiguration.model_validate(raw)
    if (not config.controller or not config.controller.matches_workload(current)
            or config.controller.vpsId!=location['host_id']):
        raise DomainError('forbidden','Workload is not the assigned controller instance')
    service._catalog_scope(config.controller, connection)
    return {'workloadId':current['id'],'instanceId':location['instance_id'],
        'releaseId':location['release_id'],'hostId':location['host_id'],
        'revision':revision,'generation':config.ownerGeneration}


def validate_scope(store,connection,scope,*,service=None):
    if not isinstance(scope,dict) or set(scope)!={'workloadId','instanceId','releaseId','hostId','revision','generation'}:
        raise DomainError('forbidden','Exact controller instance provenance is required')
    actual=current_scope(service or controller_service(store),connection,{'id':scope['workloadId']})
    if actual!=scope:raise DomainError('forbidden','Transport controller authority was revoked or superseded')
    return actual


# Compare wall clocks conservatively. Never use an offline or identity-mismatched
# sample to replace a working grant, and never expose the host inventory itself.
BOOT_OBSERVATION_MAX_AGE = 120
BOOT_CLOCK_MARGIN = 2


def current_boot_times(connection, nodes, now):
    if not nodes:
        return {}
    rows = connection.execute(
        select(hosts.c.id, hosts.c.observation, agents.c.remote_identity,
               agents.c.desired_version, agents.c.observed_version)
        .join(agents, agents.c.host_id == hosts.c.id)
        .where(hosts.c.id.in_(nodes), hosts.c.status == 'ready',
               agents.c.status == 'ready', agents.c.desired_status == 'active')
    ).mappings()
    result = {}
    for row in rows:
        sample = json.loads(row['observation'])
        identity = sample.get('agent') or {}
        boot, seen = sample.get('bootedAt'), sample.get('observedAt')
        if (row['remote_identity'] and identity.get('identity') == row['remote_identity']
                and identity.get('version') == row['observed_version'] == row['desired_version']
                and type(boot) in (int, float) and math.isfinite(boot)
                and type(seen) in (int, float) and math.isfinite(seen)
                and 0 < boot <= seen and now - BOOT_OBSERVATION_MAX_AGE <= seen <= now + BOOT_CLOCK_MARGIN):
            result[row['id']] = boot
    return result


def transport_needs_boot_reissue(delivery, boot_times, now):
    if (delivery['operation'] != 'configure' or delivery['expiresAt'] <= now
            or (delivery['healthyUntil'] or 0) > now):
        return False
    operations = delivery['operations']
    terminal = {'succeeded', 'failed', 'needs_attention', 'cancelled'}
    return (len(operations) == 2
            and all(op['operationStatus'] in terminal for op in operations)
            and any(boot_times.get(op['nodeId'], 0) > delivery['issuedAt'] + BOOT_CLOCK_MARGIN
                    for op in operations))


class ControllerTransports:
    def __init__(self,service):
        self.service=service
        self.delivery=TransportDelivery(service.store,service.secrets,clock=service.clock,controller_service=service)

    def inventory(self,workload):
        from .inventory_projection import controller_inventory
        from .transport_credentials import deliveries
        from .transport_delivery import batches
        def build(connection,scope):
            links=[]
            allocations = [a for a in Records(connection).allocations() if a['active']]
            nodes = {a[key] for a in allocations for key in ('gatewayVpsId', 'exitVpsId')}
            boot_times = current_boot_times(connection, nodes, self.service.clock())
            for allocation in allocations:
                intent=connection.execute(select(deliveries).where(deliveries.c.link_id==allocation['id'],
                    deliveries.c.generation==scope['generation']).order_by(deliveries.c.sequence.desc()).limit(1)).mappings().first()
                row=connection.execute(select(batches).where(batches.c.credential_id==intent['id'])).mappings().first() if intent else None
                # Operator/previous-instance jobs remain private to their issuer;
                # only the shared CAS floor is needed for a fresh delegation.
                own=row and self.delivery.batch_controller(connection,row)==scope
                old=json.loads(intent['intent']) if intent else None
                denied=bool(old and old.get('operation')=='withdraw' and old['incarnation']>=allocation['incarnation'])
                delivery = self.delivery.view(connection, row) if own else None
                if delivery and not denied and transport_needs_boot_reissue(delivery, boot_times, self.service.clock()):
                    delivery['rebootRequiresReissue'] = True
                links.append({'allocation':allocation,'sequence':intent['sequence'] if intent else 0,'denied':denied,
                    'delivery':delivery})
            now=self.service.clock()
            return {'issuedAt':now,'validUntil':now+30,'revision':scope['revision'],
                'generation':scope['generation'],'links':links,'inspectionWindow':inspection_window.capability()}
        return controller_inventory(self.service,workload,build)

    def issue(self,workload,link,incarnation,expected,idempotency,revision,generation,*,operation='configure',ttl=3600):
        from platform_backend.modules.vps.control_routes import transaction
        with transaction(self.service.store) as connection:
            scope=current_scope(self.service,connection,workload)
            if scope['revision']!=revision or scope['generation']!=generation:
                raise DomainError('revision_mismatch','Transport request has stale controller configuration')
            return self.delivery.issue(SYSTEM,link,incarnation,expected,idempotency,operation=operation,
                ttl=ttl,connection=connection,_controller=scope)

    def _status(self,connection,scope,ident,probe_key,accepted_only):
        row=self.delivery.row(connection,ident)
        if self.delivery.batch_controller(connection,row)!=scope:
            raise DomainError('forbidden','Transport batch belongs to another controller instance')
        if probe_key is not None:
            return self.delivery.probe(SYSTEM,ident,probe_key,connection=connection,_controller=scope,
                accepted_only=accepted_only)
        return self.delivery.view(connection,row)

    def status(self,workload,ident,*,probe_key=None,accepted_only=False):
        from platform_backend.modules.vps.control_routes import transaction
        if probe_key is not None:
            from .probe_transaction import probe_transaction
            from .transport_delivery import batches
            with probe_transaction(self.service.store, batches, ident,
                    authorize=lambda c:current_scope(self.service,c,workload)) as (connection,scope):
                return self._status(connection,scope,ident,probe_key,accepted_only)
        with transaction(self.service.store,read_authority=True) as connection:
            return self._status(connection,current_scope(self.service,connection,workload),ident,None,accepted_only)
