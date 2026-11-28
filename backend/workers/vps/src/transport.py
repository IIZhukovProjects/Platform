"""Read-before-replay native transport dispatch with current guards and final ACK."""
import hashlib
import json
import time
import httpx
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import checkpoint,ReceiptWaitExpired
from platform_backend.infrastructure.vps.client import agent_authority_scope
from platform_backend.modules.network.transport_delivery import service_for_store
from platform_backend.modules.vps import service as state


def dispatch_transport(store,job,*,service=None,client_factory=None,timeout=180,pause=time.sleep):
    service=service or service_for_store(store)
    def authorize(*,read_keys=False):
        checkpoint()
        state.authorize_queued_command(store,job)
        return service.authorize_job(job,read_keys=read_keys)
    first=authorize();authority=first.authority
    identity='itrans_'+hashlib.sha256(job['id'].encode()).hexdigest()[:48]
    instance='internet-transport-'+hashlib.sha256(json.dumps([authority['nodeId'],authority['allocation']['id'],authority['generation']],separators=(',',':')).encode()).hexdigest()[:48]
    client=client_factory(authority['nodeId']) if client_factory else state.agent_client(store,store.host(authority['nodeId']))
    def send(method,path,body=None):
        authorize()
        with agent_authority_scope(authorize):
            return client.request(method,path,body) if body is not None else client.request(method,path)
    try:
        features=send('GET','/v1/data/capabilities')
        if features.get('version')!=1 or 'internet-transport-v1' not in features.get('features',[]):
            raise DomainError('unavailable','Checked internet-transport-v1 capability is required')
        try:status=send('GET','/v1/data/tasks/'+identity)
        except Exception as error:
            if getattr(error,'status_code',None)!=404:raise
            fresh=authorize(read_keys=True)
            if fresh.command is None:raise DomainError('conflict','Immutable transport command is unavailable')
            task={'taskId':identity,'instanceId':instance,'fence':authority['sequence'],
                'action':'internet-transport','payload':json.dumps(fresh.command,sort_keys=True,separators=(',',':'))}
            status=send('POST','/v1/data/tasks',task)
        deadline=time.monotonic()+timeout
        while True:
            if not isinstance(status,dict) or status.get('taskId')!=identity:
                raise DomainError('unavailable','Native transport task identity mismatch')
            if status.get('status') not in ('queued','running'):break
            if time.monotonic()>=deadline:raise ReceiptWaitExpired('Transport task may be running; inspect its durable receipt')
            pause(min(.3,max(0,deadline-time.monotonic())))
            status=send('GET','/v1/data/tasks/'+identity)
        if status.get('status')=='outcome-unknown':raise ReceiptWaitExpired('Transport task outcome requires inspection')
        if status.get('status')!='succeeded':raise DomainError('unavailable','Native transport action did not confirm')
        authorize()
        return service.acknowledge(job,status['result'])
    except httpx.TransportError:
        raise ReceiptWaitExpired('Transport request outcome may be unknown; inspect the same durable task') from None
    finally:client.close()
