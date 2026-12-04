"""Mandatory, transaction-local HTTP component evidence for route discovery.

No caller observations, network I/O, private TLS read or token signing occurs here.
Transport and destination observations remain independent required gates.
"""
from dataclasses import dataclass
import json
from sqlalchemy import select,func
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import authority_is_read
from .relay_delivery import RelayDelivery,intents,public_plan,_ReadLinkContexts
from .relay_policy import digest
from .transport_controller import validate_scope


@dataclass(frozen=True)
class RelayPath:
    until:float
    proxy_trust:dict


def ready_paths(service,records,*,pairs=None):
    revision,raw=records.config()
    if not raw:return {}
    generation=raw['ownerGeneration'];c=records.connection
    allocations=[a for a in records.allocations() if a['active']
        and (pairs is None or (a['gatewayVpsId'],a['exitVpsId']) in pairs)]
    if not allocations:return {}
    components={digest([a['gatewayVpsId'],'proxy',None],sorted_keys=True)[:24] for a in allocations}
    components.update(digest([a['exitVpsId'],'exit',a['id']],sorted_keys=True)[:24] for a in allocations)
    # Choose latest BEFORE checking ACK or operation. Never resurrect a previous
    # configured component after an unacknowledged positive or negative intent.
    floors=select(intents.c.component_id,func.max(intents.c.sequence).label('sequence')).where(
        intents.c.generation==generation,intents.c.component_id.in_(components)).group_by(intents.c.component_id).subquery()
    latest={r['component_id']:r for r in c.execute(select(intents).join(floors,
        (intents.c.component_id==floors.c.component_id)&(intents.c.sequence==floors.c.sequence)).where(
        intents.c.generation==generation)).mappings()}
    broker=RelayDelivery(service);cache={}
    # Proxy and exit validate the same immutable pair. Reuse public metadata
    # only while this exact frozen authority transaction and its row barriers
    # remain held. Health receipts and controller checks are still read afresh.
    link_context=(_ReadLinkContexts(broker,c)
        if c.dialect.name=='postgresql' and authority_is_read(c) else None)
    def component(node,role,link):
        ident=digest([node,role,link],sorted_keys=True)[:24]
        if ident in cache:return cache[ident]
        cache[ident]=None;row=latest.get(ident)
        if not row or row['operation']!='configure':return None
        try:
            plan=public_plan(row)
            if (plan.grant['revision']!=revision or plan.grant['expiresAt']<=service.clock()
                    or not broker.has_health_candidate(c,row)):return None
            validate_scope(service.store,c,json.loads(row['controller']),service=service)
            broker.validate_plan(c,row,link_context=link_context)
            until=broker.current_health_until(c,row)
            if until is not None and until>service.clock():cache[ident]=(row,plan,until)
        except (DomainError,KeyError,TypeError,ValueError):pass
        return cache[ident]
    result={}
    for a in allocations:
        proxy=component(a['gatewayVpsId'],'proxy',None)
        if not proxy:continue
        exit=component(a['exitVpsId'],'exit',a['id'])
        if not exit:continue
        prow,pplan,puntil=proxy;erow,eplan,euntil=exit
        if (prow['controller']!=erow['controller'] or not pplan.tls or
                pplan.configuration['linkIncarnations'].get(a['id'])!=a['incarnation'] or
                eplan.configuration['linkIncarnations']!={a['id']:a['incarnation']}):continue
        result[a['gatewayVpsId'],a['exitVpsId']]=RelayPath(min(puntil,euntil),
            {key:pplan.tls[key] for key in ('caCertificate','caFingerprint')})
    return result
