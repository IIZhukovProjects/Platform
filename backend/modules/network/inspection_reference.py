"""Immutable public diagnostic reference. Never grants traffic authority."""
from dataclasses import dataclass,field
import json


@dataclass(frozen=True,init=False)
class InspectionReference:
    _encoded: str=field(repr=False)

    def __init__(self,authority):
        # No mutable command/authority alias survives preparation. Every view is
        # detached; the task and later comparison refer to one exact JSON grant.
        object.__setattr__(self,'_encoded',json.dumps(authority,sort_keys=True,
            separators=(',',':'),allow_nan=False))

    @property
    def authority(self):
        return json.loads(self._encoded)

    @property
    def operation(self):
        return 'inspect'

    @property
    def command(self):
        return {'operation':'inspect','grant':self.authority}

    def matches(self,authorized):
        return (authorized.operation=='inspect' and authorized.authority==self.authority
                and authorized.command==self.command)


def bound_target(connection,node,expected):
    """Current diagnostic access binds the exact pinned native target only.

    This is not a traffic-pair/secret permission. A changed target must be
    rejected before SSH/HTTP; peer/credential/plan authority is checked again
    by the complete atomic positive ACK.
    """
    from sqlalchemy import select
    from platform_backend.infrastructure.database import authority_is_read
    from platform_backend.modules.vps import repository
    from platform_backend.modules.vps.state_repository import agents
    from platform_backend.modules.vps.control_delivery import numeric
    from platform_backend.common.errors import DomainError
    host=connection.execute(select(repository.hosts).where(repository.hosts.c.id==node)
        .with_for_update(read=authority_is_read(connection),key_share=not authority_is_read(connection))).mappings().first()
    agent=connection.execute(select(agents).where(agents.c.host_id==node)
        .with_for_update(read=authority_is_read(connection))).mappings().first()
    if (not host or host['status']!='ready' or not agent or agent['status']!='ready'
            or agent['desired_status']=='revoked' or not agent['remote_identity']
            or agent['observed_version']!=agent['desired_version']):
        raise DomainError('forbidden','Confirmed current diagnostic target required')
    pin=json.loads(host['public']).get('hostKeyFingerprint')
    current={'address':numeric(host),'sshPin':pin,'nativeIdentity':agent['remote_identity']}
    if not pin or current!=expected:
        raise DomainError('conflict','Diagnostic target identity changed')
