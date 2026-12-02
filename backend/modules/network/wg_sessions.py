"""Assigned-controller, immutable paginated WG session operations."""
import json
from pydantic import Field,model_validator
from sqlalchemy import select

from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.repository import jobs
from .egress_contracts import Model
from .wg_sessions_schema import validate_reply

PATH='/api/v1/network/internet/wg-session-operations'
KIND='internet.wg-sessions.read'


class ReadRequest(Model):
    nodeId:str=Field(pattern=r'^[a-zA-Z0-9_-]{1,70}$')
    revision:int=Field(ge=1,le=2**32-1,strict=True)
    generation:int=Field(ge=1,strict=True)
    sequence:int=Field(ge=1,le=2**32-1,strict=True)
    deviceRevision:int=Field(ge=0,strict=True)
    devicePolicyHash:str=Field(pattern=r'^sha256:[a-f0-9]{64}$')
    resumeEpoch:str|None=Field(default=None,pattern=r'^[a-f0-9]{32}$')
    afterCursor:int=Field(default=0,ge=0,le=2**63-1,strict=True)
    limit:int=Field(default=32,ge=1,le=32,strict=True)

    @model_validator(mode='after')
    def baseline(self):
        if self.resumeEpoch is None and self.afterCursor!=0:raise ValueError('A baseline starts at cursor zero')
        return self


class Receipt(Model):
    nodeId:str
    generation:int=Field(strict=True)
    revision:int=Field(strict=True)
    sequence:int=Field(strict=True)
    deviceRevision:int=Field(strict=True)
    devicePolicyHash:str
    validUntil:float
    reset:bool=Field(strict=True)
    samplingPaused:bool=Field(strict=True)
    page:dict

    @model_validator(mode='after')
    def bounded(self):
        validate_reply(self.model_dump(mode='json'));return self


class Operation(Model):
    operationId:str
    status:str
    revision:int
    result:Receipt|None=None


class SessionOperations:
    def __init__(self,service):self.service=service

    def authorize(self,records,workload,request):
        return self.service._node_authority(records,workload,request,require_forwarding=False)

    def submit(self,workload,request,key):
        request=ReadRequest.model_validate(request)
        if not key or len(key)>256:raise DomainError('invalid_input','Idempotency-Key is required')
        actor=Principal('service:internet:'+workload['id'],True)
        with self.service.repository.transaction() as records:
            self.authorize(records,workload,request)
            payload={'workloadId':workload['id'],'request':request.model_dump(mode='json')}
            try:job=self.service.store.enqueue(request.nodeId,KIND,payload,key,connection=records.connection,actor=actor)
            except ValueError:raise DomainError('conflict','Session idempotency key changed payload') from None
            self.service._audit(records,actor,KIND,request.revision,self.service.clock(),job['id'])
        if job['status']=='succeeded':return self.operation(workload,job['id'])
        return dict(operationId=job['id'],status=job['status'],revision=request.revision,result=None)

    def authorize_job(self,job):
        if job.get('kind')!=KIND:raise DomainError('forbidden','Not a WG session operation')
        payload=json.loads(job['input']);request=ReadRequest.model_validate(payload['request'])
        if (job.get('actor_user_id')!='service:internet:'+payload['workloadId'] or job['host_id']!=request.nodeId):
            raise DomainError('forbidden','WG session operation has no trusted controller provenance')
        with self.service.repository.transaction(read_authority=True) as records:
            self.authorize(records,{'id':payload['workloadId']},request)
        return request,payload['workloadId']

    def operation(self,workload,identity):
        with self.service.repository.transaction(read_authority=True) as records:
            job=records.connection.execute(select(jobs).where(jobs.c.id==identity)).mappings().first()
            if not job or job['kind']!=KIND:raise DomainError('not_found','WG session operation not found')
            request=ReadRequest.model_validate(json.loads(job['input'])['request'])
            self.authorize(records,workload,request)
            saved=json.loads(job['result'] or '{}')
            try:receipt=Receipt.model_validate(saved['receipt']).model_dump(mode='json') if saved.get('receipt') else None
            except (ValueError,TypeError,KeyError):raise DomainError('unavailable','Invalid stored WG session receipt') from None
            return dict(operationId=identity,status=job['status'],revision=request.revision,result=receipt)

    def dispatch(self,job):
        request,workload=self.authorize_job(job)
        with self.service.repository.transaction(read_authority=True) as records:saved=records.dispatch(job['id'])
        if saved is not None:return saved
        authority=self.service.controller_configuration({'id':workload},verification_proxy_ids=[])
        envelope={'nodeId':request.nodeId,'controllerView':authority,**request.model_dump(mode='json',exclude={'nodeId','revision','generation'})}
        with self.service.repository.transaction() as records:
            if not self.service.store.owns_lease(job,records.connection):
                from platform_backend.infrastructure.execution import LeaseLost
                raise LeaseLost('WG session operation lease was lost')
            self.authorize(records,{'id':workload},request)
            saved=records.dispatch(job['id'])
            if saved is None:records.save_dispatch(job['id'],envelope);saved=envelope
        return saved
