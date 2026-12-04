"""Guarded native dispatch, immutable inspection tasks and transactional ACK."""
import hashlib
import json
import time
import httpx
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTaskFailure
from platform_backend.infrastructure.execution import checkpoint,ReceiptWaitExpired
from platform_backend.infrastructure.vps.client import checked_agent_request
from platform_backend.modules.network.transport_delivery import service_for_store,NATIVE_FAILURE_CODE
from platform_backend.modules.vps import service as state


def dispatch_transport(store,job,*,service=None,client_factory=None,timeout=180,pause=time.sleep):
    service=service or service_for_store(store)
    def authorize(*,read_keys=False):
        checkpoint()
        return service.authorize_job(job,read_keys=read_keys)
    first=authorize();authority=first.authority
    identity='itrans_'+hashlib.sha256(job['id'].encode()).hexdigest()[:48]
    instance='internet-transport-'+hashlib.sha256(json.dumps([authority['nodeId'],authority['allocation']['id'],authority['generation']],separators=(',',':')).encode()).hexdigest()[:48]
    client=client_factory(authority['nodeId']) if client_factory else state.agent_client(store,store.host(authority['nodeId']))
    def send(method,path,body=None):
        # Inspections expose no private result. The atomic ACK below repeats
        # complete typed authority before publishing a positive receipt. Keep
        # every pre-I/O check and every outer post-response access guard.
        return checked_agent_request(client,authorize,method,path,body,
            check_response=first.operation!='inspect')
    try:
        if first.operation=='inspect':
            # Inspection is read-only and contains no secret material. The
            # native submit API deduplicates the exact immutable task ID/hash;
            # its typed action rechecks installed capability before execution.
            # Configure/withdraw retain capability + read-before-replay below.
            if first.command is None:raise DomainError('conflict','Immutable transport inspection is unavailable')
            task={'taskId':identity,'instanceId':instance,'fence':authority['sequence'],
                'action':'internet-transport','payload':json.dumps(first.command,sort_keys=True,separators=(',',':'))}
            status=send('POST','/v1/data/tasks?waitSeconds=5',task)
        else:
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
        # A timeout or missing receipt stays outcome-unknown. Only the exact
        # native task's explicit final failed verdict may authorize early repair.
        if status.get('status')=='failed':raise AgentTaskFailure(NATIVE_FAILURE_CODE)
        if status.get('status')!='succeeded':raise DomainError('unavailable','Native transport action did not confirm')
        # acknowledge revalidates complete authority inside its write transaction.
        return service.acknowledge(job,status['result'])
    except httpx.TransportError:
        raise ReceiptWaitExpired('Transport request outcome may be unknown; inspect the same durable task') from None
    finally:client.close()
