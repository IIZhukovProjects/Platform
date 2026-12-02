"""Typed configuration and instance-scoped discovery. HTTP payloads bypass API."""
from typing import Annotated,Literal

from fastapi import APIRouter, Header, Request, Response, Query
from pydantic import Field, BaseModel, ConfigDict, field_validator

from platform_backend.common.errors import DomainError
from platform_backend.modules.network.egress_contracts import (
    InternetConfiguration, NodeObservation, ResolveRoute, RouteDescriptor,
    ConfigurationView, ConfigurationOperation, ProxyVerificationKey,
    ControllerConfiguration, ObservationReceipt, ApplicationConfiguration, NodeApplyRequest, NodeOperation, CatalogSnapshot,
    HttpRouteInventory,
)
from platform_backend.modules.network.egress_service import (
    RUNTIME_ROUTE, RUNTIME_REPORT, CONTROLLER_CONFIG, APPLICATION_CONFIG, NODE_OPERATIONS,
)


class ProvisionTransport(BaseModel):
    model_config=ConfigDict(extra="forbid")
    expectedIncarnation:int=Field(ge=1,strict=True)
    ttlSeconds:int=Field(default=3600,ge=60,le=86400,strict=True)


class WithdrawTransport(BaseModel):
    model_config=ConfigDict(extra="forbid")
    expectedIncarnation:int=Field(ge=1,strict=True)


class ControllerProvision(ProvisionTransport):
    revision:int=Field(ge=1,strict=True)
    generation:int=Field(ge=1,strict=True)


class ControllerWithdrawal(WithdrawTransport):
    revision:int=Field(ge=1,strict=True)
    generation:int=Field(ge=1,strict=True)


class CreateProxyKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vpsId: str = Field(min_length=1, max_length=256)


def revision(value):
    try:
        revision = int(value.strip('"'))
        if revision < 0:
            raise ValueError
        return revision
    except ValueError:
        raise DomainError("invalid_input", "If-Match requires a nonnegative revision") from None


class RelaySubmit(BaseModel):
    model_config=ConfigDict(extra="forbid")
    nodeId:str=Field(pattern=r'^[a-zA-Z0-9_-]{1,70}$')
    role:Literal['proxy','exit']
    dataLinkId:str|None=Field(default=None,pattern=r'^link_[a-f0-9]{32}$')
    expectedSequence:int=Field(ge=0,le=2**32-1,strict=True)
    revision:int=Field(ge=1,strict=True)
    generation:int=Field(ge=1,strict=True)
    ttlSeconds:int=Field(default=300,ge=30,le=900,strict=True)


class RelayCancel(BaseModel):
    model_config=ConfigDict(extra="forbid")
    expectedSequence:int=Field(ge=0,le=2**32-1,strict=True)
    revision:int=Field(ge=1,strict=True)
    generation:int=Field(ge=1,strict=True)


class ForwardPolicySubmit(RelayCancel):
    catalog:CatalogSnapshot
    selections:dict[str,dict[str,str]]=Field(max_length=1024)
    deviceOwners:dict[str,str]=Field(default_factory=dict,max_length=65536)

    @field_validator('deviceOwners')
    @classmethod
    def owner_identities(cls,values):
        return NodeApplyRequest.owner_identities(values)


class ForwardSubmit(RelayCancel):
    nodeId:str=Field(pattern=r'^[a-zA-Z0-9_-]{1,70}$')
    policyId:str=Field(pattern=r'^[a-zA-Z0-9_-]{1,128}$')
    ttlSeconds:int=Field(default=300,ge=30,le=900,strict=True)


def create_router(service):
    router = APIRouter(tags=["internet egress"])
    from platform_backend.modules.network.transport_delivery import TransportDelivery
    transport=TransportDelivery(service.store,service.secrets,clock=service.clock)
    from platform_backend.modules.network.transport_controller import ControllerTransports,PATH
    controller=ControllerTransports(service)
    from platform_backend.modules.network.route_inventory import ControllerRoutes, PATH as ROUTES_PATH
    routes=ControllerRoutes(service)

    @router.get(ROUTES_PATH, response_model=HttpRouteInventory)
    def controller_routes(request:Request,response:Response,
                          cursor:Annotated[str|None,Query(max_length=38)]=None,
                          limit:Annotated[int,Query(ge=1,le=100)]=20):
        response.headers['Cache-Control']='no-store'
        return routes.inventory(request.state.observability_workload,cursor=cursor,limit=limit)

    @router.get("/api/v1/network/internet/configuration", response_model=ConfigurationView)
    def configuration(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return service.get_configuration(request.state.principal)

    @router.put("/api/v1/network/internet/configuration", status_code=202, response_model=ConfigurationOperation)
    def configure(body: InternetConfiguration, request: Request, response: Response,
                  if_match: Annotated[str, Header(alias="If-Match")],
                  idempotency_key: Annotated[str, Header(alias="Idempotency-Key")]):
        result = service.configure(request.state.principal, body, revision(if_match), idempotency_key)
        if result["operationId"]:
            response.headers["X-Platform-Operation-Id"] = result["operationId"]
        return result

    @router.post("/api/v1/network/internet/proxy-keys", status_code=201, response_model=ProxyVerificationKey)
    def create_proxy_key(body: CreateProxyKey, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return service.create_proxy_key(request.state.principal, body.vpsId)

    @router.get(CONTROLLER_CONFIG, response_model=ControllerConfiguration)
    def controller_configuration(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return service.controller_configuration(request.state.observability_workload,verification_proxy_ids=[])

    from platform_backend.modules.network.account_authority import PATH as ACCOUNT_STATES,AccountStatesRequest,AccountStates,states as account_states

    @router.post(ACCOUNT_STATES,response_model=AccountStates)
    def controller_account_states(body:AccountStatesRequest,request:Request,response:Response):
        response.headers['Cache-Control']='no-store'
        return account_states(service,request.state.observability_workload,body)

    @router.get(APPLICATION_CONFIG, response_model=ApplicationConfiguration)
    def application_configuration(request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return service.application_configuration(request.state.observability_workload)

    @router.get('/api/v1/network/internet/application/metrics')
    def metric_history(request: Request,response: Response,metric: str,nodeId: str,
                       seconds:int=Query(3600,ge=60,le=86400),step:int=Query(30,ge=15,le=3600),
                       family:Literal['all','ipv4','ipv6']='all'):
        from platform_backend.modules.network.metric_history import read
        response.headers['Cache-Control']='no-store'
        return read(service,request.state.observability_workload,metric,nodeId,seconds,step,family)

    from platform_backend.modules.network.wg_sessions import SessionOperations,ReadRequest,Operation,PATH as SESSION_PATH
    session_operations=SessionOperations(service)

    @router.post(SESSION_PATH,status_code=202,response_model=Operation)
    def read_sessions(body:ReadRequest,request:Request,response:Response,
                      idempotency_key:Annotated[str,Header(alias='Idempotency-Key')]):
        response.headers['Cache-Control']='no-store'
        result=session_operations.submit(request.state.observability_workload,body,idempotency_key)
        response.headers['X-Platform-Operation-Id']=result['operationId']
        return result

    @router.get(SESSION_PATH+'/{identity}',response_model=Operation)
    def session_operation(identity:str,request:Request,response:Response):
        response.headers['Cache-Control']='no-store'
        return session_operations.operation(request.state.observability_workload,identity)

    @router.post(NODE_OPERATIONS, status_code=202, response_model=NodeOperation)
    def submit_node(body: NodeApplyRequest, request: Request, response: Response,
                    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")]):
        response.headers["Cache-Control"] = "no-store"
        result = service.submit_node(request.state.observability_workload, body, idempotency_key)
        response.headers["X-Platform-Operation-Id"] = result["operationId"]
        return result

    @router.get(NODE_OPERATIONS + "/{identity}", response_model=NodeOperation)
    def node_operation(identity: str, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return service.node_operation(request.state.observability_workload, identity)

    @router.post("/api/v1/network/internet/transport-links/{link}/deliveries",status_code=202)
    def provision_transport(link:str,body:ProvisionTransport,request:Request,response:Response,
                            if_match:Annotated[str,Header(alias="If-Match")],
                            idempotency_key:Annotated[str,Header(alias="Idempotency-Key")]):
        response.headers["Cache-Control"]="no-store"
        return transport.issue(request.state.principal,link,body.expectedIncarnation,revision(if_match),idempotency_key,ttl=body.ttlSeconds)

    @router.post("/api/v1/network/internet/transport-links/{link}/withdrawals",status_code=202)
    def withdraw_transport(link:str,body:WithdrawTransport,request:Request,response:Response,
                           if_match:Annotated[str,Header(alias="If-Match")],
                           idempotency_key:Annotated[str,Header(alias="Idempotency-Key")]):
        response.headers["Cache-Control"]="no-store"
        return transport.issue(request.state.principal,link,body.expectedIncarnation,revision(if_match),idempotency_key,operation="withdraw")

    @router.get("/api/v1/network/internet/transport-deliveries/{ident}")
    def transport_status(ident:str,request:Request,response:Response):
        response.headers["Cache-Control"]="no-store"
        return transport.get(request.state.principal,ident)

    @router.post("/api/v1/network/internet/transport-deliveries/{ident}/probes",status_code=202)
    def probe_transport(ident:str,request:Request,response:Response,
                        idempotency_key:Annotated[str,Header(alias="Idempotency-Key")]):
        response.headers["Cache-Control"]="no-store"
        return transport.probe(request.state.principal,ident,idempotency_key)

    @router.get(PATH)
    def controller_inventory(request:Request,response:Response):
        response.headers['Cache-Control']='no-store'
        return controller.inventory(request.state.observability_workload)

    @router.post(PATH+'/links/{link}/deliveries',status_code=202)
    def controller_issue(link:str,body:ControllerProvision,request:Request,response:Response,
                         if_match:Annotated[str,Header(alias='If-Match')],
                         idempotency_key:Annotated[str,Header(alias='Idempotency-Key')]):
        response.headers['Cache-Control']='no-store'
        return controller.issue(request.state.observability_workload,link,body.expectedIncarnation,
            revision(if_match),idempotency_key,body.revision,body.generation,ttl=body.ttlSeconds)

    @router.post(PATH+'/links/{link}/withdrawals',status_code=202)
    def controller_withdraw(link:str,body:ControllerWithdrawal,request:Request,response:Response,
                            if_match:Annotated[str,Header(alias='If-Match')],
                            idempotency_key:Annotated[str,Header(alias='Idempotency-Key')]):
        response.headers['Cache-Control']='no-store'
        return controller.issue(request.state.observability_workload,link,body.expectedIncarnation,
            revision(if_match),idempotency_key,body.revision,body.generation,operation='withdraw')

    @router.get(PATH+'/deliveries/{ident}')
    def controller_status(ident:str,request:Request,response:Response):
        response.headers['Cache-Control']='no-store'
        return controller.status(request.state.observability_workload,ident)

    @router.post(PATH+'/deliveries/{ident}/probes',status_code=202)
    def controller_probe(ident:str,request:Request,response:Response,
                         idempotency_key:Annotated[str,Header(alias='Idempotency-Key')],
                         receipt:Literal['full','accepted']='full'):
        response.headers['Cache-Control']='no-store'
        return controller.status(request.state.observability_workload,ident,probe_key=idempotency_key,
            accepted_only=receipt=='accepted')

    from platform_backend.modules.network.relay_delivery import RelayDelivery
    relay=RelayDelivery(service);relay_path='/api/v1/network/internet/controller/relays'

    @router.get(relay_path)
    def relay_inventory(request:Request,response:Response):
        response.headers['Cache-Control']='no-store'
        return relay.inventory(request.state.observability_workload)

    @router.post(relay_path+'/deliveries',status_code=202)
    def relay_submit(body:RelaySubmit,request:Request,response:Response,
                     idempotency_key:Annotated[str,Header(alias='Idempotency-Key')]):
        response.headers['Cache-Control']='no-store'
        return relay.issue(request.state.observability_workload,body.nodeId,body.role,body.dataLinkId,
            body.expectedSequence,idempotency_key,ttl=body.ttlSeconds,revision=body.revision,generation=body.generation)

    @router.post(relay_path+'/components/{component}/withdrawals',status_code=202)
    def relay_withdraw(component:str,body:RelayCancel,request:Request,response:Response,
                       idempotency_key:Annotated[str,Header(alias='Idempotency-Key')]):
        response.headers['Cache-Control']='no-store'
        return relay.withdraw(request.state.observability_workload,component,body.expectedSequence,idempotency_key,
            revision=body.revision,generation=body.generation)

    @router.get(relay_path+'/deliveries/{ident}')
    def relay_status(ident:str,request:Request,response:Response):
        response.headers['Cache-Control']='no-store'
        return relay.get(request.state.observability_workload,ident)

    @router.post(relay_path+'/deliveries/{ident}/probes',status_code=202)
    def relay_probe(ident:str,request:Request,response:Response,
                    idempotency_key:Annotated[str,Header(alias='Idempotency-Key')],
                    receipt:Literal['full','accepted']='full'):
        response.headers['Cache-Control']='no-store'
        return relay.probe(request.state.observability_workload,ident,idempotency_key,
            accepted_only=receipt=='accepted')

    from platform_backend.modules.network.wg_forward_delivery import WGForwardDelivery,PATH as FWD_PATH
    forward=WGForwardDelivery(service)

    @router.get(FWD_PATH)
    def forward_inventory(request:Request,response:Response):
        response.headers['Cache-Control']='no-store'
        return forward.inventory(request.state.observability_workload)

    @router.post(FWD_PATH+'/policies',status_code=202)
    def forward_policy(body:ForwardPolicySubmit,request:Request,response:Response,
                       idempotency_key:Annotated[str,Header(alias='Idempotency-Key')]):
        response.headers['Cache-Control']='no-store'
        return forward.publish(request.state.observability_workload,body.catalog,body.selections,body.expectedSequence,
            idempotency_key,body.revision,body.generation,device_owners=body.deviceOwners)

    @router.post(FWD_PATH+'/deliveries',status_code=202)
    def forward_submit(body:ForwardSubmit,request:Request,response:Response,
                       idempotency_key:Annotated[str,Header(alias='Idempotency-Key')]):
        response.headers['Cache-Control']='no-store'
        return forward.issue(request.state.observability_workload,body.nodeId,body.policyId,body.expectedSequence,
            idempotency_key,body.revision,body.generation,ttl=body.ttlSeconds)

    @router.post(FWD_PATH+'/nodes/{node}/withdrawals',status_code=202)
    def forward_withdraw(node:str,body:RelayCancel,request:Request,response:Response,
                         idempotency_key:Annotated[str,Header(alias='Idempotency-Key')]):
        response.headers['Cache-Control']='no-store'
        return forward.withdraw(request.state.observability_workload,node,body.expectedSequence,idempotency_key,body.revision,body.generation)

    @router.get(FWD_PATH+'/deliveries/{ident}')
    def forward_status(ident:str,request:Request,response:Response):
        response.headers['Cache-Control']='no-store'
        return forward.get(request.state.observability_workload,ident)

    @router.post(RUNTIME_ROUTE, response_model=RouteDescriptor, response_model_exclude_none=True)
    def resolve(body: ResolveRoute, request: Request, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return service.resolve(request.state.observability_workload, body)

    @router.post(RUNTIME_REPORT, response_model=ObservationReceipt)
    def report(body: Annotated[list[NodeObservation], Field(max_length=1024)], request: Request):
        return service.report(body, workload=request.state.observability_workload)

    return router

