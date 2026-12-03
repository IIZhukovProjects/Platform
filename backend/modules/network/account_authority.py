"""Bounded account eligibility for the assigned VPN controller; no user directory."""
import re
from pydantic import Field,field_validator,model_validator
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.repository import users
from .egress_contracts import Model

PATH='/api/v1/network/internet/controller/account-states'
LIFETIME=15
BATCH=100


def valid_subject(value):
    if not isinstance(value,str) or not re.fullmatch(r'[a-zA-Z0-9_:-]{1,256}',value):
        raise ValueError('Opaque bounded account identity required')
    return value


class AccountStatesRequest(Model):
    subjects:list[str]=Field(min_length=1,max_length=BATCH)

    @field_validator('subjects')
    @classmethod
    def identities(cls,values):
        for value in values:valid_subject(value)
        if len(set(values))!=len(values):raise ValueError('Duplicate account identity')
        return values


class AccountState(Model):
    subject:str
    active:bool


class AccountStates(Model):
    issuedAt:float
    validUntil:float
    generation:int=Field(ge=1)
    items:list[AccountState]=Field(max_length=BATCH)

    @model_validator(mode='after')
    def bounded(self):
        if not 0<self.validUntil-self.issuedAt<=LIFETIME:raise ValueError('Bounded account sample required')
        return self


def active_accounts(connection,subjects,*,lock=False):
    result=set();subjects=sorted(set(subjects))
    for first in range(0,len(subjects),BATCH):
        query=select(users.c.id).where(users.c.id.in_(subjects[first:first+BATCH]),
            users.c.status=='active').order_by(users.c.id)
        if lock:query=query.with_for_update(read=True)
        result.update(connection.execute(query).scalars())
    return result


def states(service,workload,request):
    from .transport_controller import current_scope
    request=AccountStatesRequest.model_validate(request)
    with service.repository.transaction(read_authority=True) as records:
        # Freeze the live controller/host and current configuration, then lock
        # positive accounts. A concurrent disable cannot cross sample issuance.
        scope=current_scope(service,records.connection,workload)
        active=active_accounts(records.connection,request.subjects,lock=True)
        issued=service.clock()
    # Start a NEW sample at its locked authorization point, never after lock
    # release, response I/O or retry. Existing samples retain their deadlines.
    if issued+LIFETIME<=service.clock():raise DomainError('unavailable','Account sample expired during lookup')
    return AccountStates(issuedAt=issued,validUntil=issued+LIFETIME,generation=scope['generation'],
        items=[AccountState(subject=value,active=value in active) for value in request.subjects])


def validate_owners(values):
    if not isinstance(values,dict) or len(values)>65536:raise DomainError('invalid_input','Bounded device owner mapping required')
    for device,owner in values.items():
        if not isinstance(device,str) or not re.fullmatch(r'dev_[a-f0-9]{32}',device):raise DomainError('invalid_input','Invalid owned device identity')
        try:valid_subject(owner)
        except ValueError:raise DomainError('invalid_input','Invalid opaque owner identity') from None
    return values


def authorize_device_accounts(connection,catalog,owners):
    from .egress_contracts import CatalogSnapshot
    catalog=CatalogSnapshot.model_validate(catalog);owners=validate_owners(owners)
    devices={d.id:d for d in catalog.devices}
    if set(owners)-set(devices):raise DomainError('forbidden','Account mapping contains an unknown device')
    enabled={d.id for d in devices.values() if d.enabled and not d.deleted}
    if enabled-set(owners):raise DomainError('forbidden','Every enabled WireGuard device requires an owner account')
    accounts={owners[ident] for ident in enabled}
    if active_accounts(connection,accounts,lock=True)!=accounts:
        raise DomainError('forbidden','WireGuard owner account is not active')


def authorize_catalog(connection,request):
    authorize_device_accounts(connection,request.catalog,request.deviceOwners)
