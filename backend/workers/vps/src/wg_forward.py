"""Read-before-replay native WG forwarding dispatch with current guards and final ACK."""
import hashlib
import json
import time
import httpx
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.execution import checkpoint,ReceiptWaitExpired
from platform_backend.infrastructure.vps.client import agent_authority_scope
from platform_backend.modules.network.wg_forward_delivery import service_for_store
from platform_backend.modules.vps import service as state


def dispatch_forward(store,job,*,service=None,client_factory=None,timeout=180,pause=time.sleep):
    service=service or service_for_store(store)
    def authorize():
        checkpoint()
        state.authorize_queued_command(store,job)
        return service.authorize_job(job)
    first=authorize();authority=first.authority
    identity='iwgforward_'+hashlib.sha256(job['id'].encode()).hexdigest()[:48]
    instance='internet-wg-forward-'+hashlib.sha256(json.dumps([authority['nodeId'],authority['generation']],separators=(',',':')).encode()).hexdigest()[:48]
    client=client_factory(authority['nodeId']) if client_factory else state.agent_client(store,store.host(authority['nodeId']))
    def send(method,path,body=None):
        authorize()
        with agent_authority_scope(authorize):
            return client.request(method,path,body) if body is not None else client.request(method,path)
    try:
        features=send('GET','/v1/data/capabilities')
        if features.get('version')!=1 or 'internet-wg-forward-v1' not in features.get('features',[]):
            raise DomainError('unavailable','Checked internet-wg-forward-v1 capability is required')
        try:status=send('GET','/v1/data/tasks/'+identity)
        except Exception as error:
            if getattr(error,'status_code',None)!=404:raise
            fresh=authorize()
            if fresh.command['operation']=='configure' and fresh.command['configuration']['controllerView']['validUntil']<=service.clock():
                raise DomainError('conflict','WG forward dispatch view expired; issue a fresh sequence')
            task={'taskId':identity,'instanceId':instance,'fence':(authority['revision']<<32)+authority['sequence'],
                'action':'internet-wg-forward','payload':json.dumps(fresh.command,ensure_ascii=False,separators=(',',':'))}
            status=send('POST','/v1/data/tasks',task)
        deadline=time.monotonic()+timeout
        while True:
            if not isinstance(status,dict) or status.get('taskId')!=identity:
                raise DomainError('unavailable','Native WG forwarding task identity mismatch')
            if status.get('status') not in ('queued','running'):break
            if time.monotonic()>=deadline:raise ReceiptWaitExpired('WG forwarding task may be running; inspect its durable receipt')
            pause(min(.3,max(0,deadline-time.monotonic())))
            status=send('GET','/v1/data/tasks/'+identity)
        if status.get('status')=='outcome-unknown':raise ReceiptWaitExpired('WG forwarding task outcome requires inspection')
        if status.get('status')!='succeeded':raise DomainError('unavailable','Native WG forwarding action did not confirm')
        authorize()
        return service.acknowledge(job,status['result'])
    except httpx.TransportError:
        raise ReceiptWaitExpired('WG forwarding request outcome may be unknown; inspect the same durable task') from None
    finally:client.close()
