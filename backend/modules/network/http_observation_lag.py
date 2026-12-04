"""Bounded HTTP publication lag; immutable native evidence keeps its own TTL.

A previous positive observation is still required. This only handles a delayed
publication of a path already proven in the same authority transaction. No
negative, absent or different-revision observation is reconstructed. The public
observation rows and their sequence/deadlines are never rewritten here.
"""
from platform_backend.common.errors import DomainError

MAX_PUBLICATION_LAG=30


def candidate(node,now):
    return node.validUntil>now-MAX_PUBLICATION_LAG


def deadline(service,records,config,proxy,exit,binding,destination,transport_until,relay_until):
    now=service.clock()
    observed=min(proxy.validUntil,exit.validUntil,
        exit.originValidUntil if exit.targetFamilies is not None else float('inf'))
    if exit.targetFamilies is None:
        if observed>now:return min(transport_until,relay_until,observed)
        raise DomainError('unavailable','Current route observations are required')
    if (not all(candidate(n,now) for n in (proxy,exit))
            or (exit.originValidUntil or 0)<=now-MAX_PUBLICATION_LAG):
        raise DomainError('unavailable','Current route observations are required')
    # Modern target/family observations always check the latest origin receipt,
    # even while the publication is fresh: a newer explicit negative wins.
    # The caller already validated this exact pair's current native transport
    # and relay authority. Re-read only its exit component's origin receipt;
    # never borrow a different proxy/link's successful target check.
    from .relay_delivery import RelayDelivery
    from .relay_policy import digest
    allocations=[a for a in records.allocations() if a['active']
        and a['gatewayVpsId']==proxy.vpsId and a['exitVpsId']==exit.vpsId]
    if len(allocations)!=1:
        raise DomainError('unavailable','Current route observations are required')
    broker=RelayDelivery(service)
    row=broker.latest(records.connection,digest([exit.vpsId,'exit',allocations[0]['id']],sorted_keys=True)[:24],config.ownerGeneration)
    origin=broker.current_origin_health(records.connection,row) if row else None
    if (origin is None or binding.ipFamily not in origin['families']
            or not destination.allowUnknownHealth and binding.ipFamily not in origin['targets'].get(destination.id,[])):
        raise DomainError('unavailable','Current route observations are required')
    return min(transport_until,relay_until,origin['validUntil'],
        *(value for value in (proxy.validUntil,exit.validUntil,exit.originValidUntil) if value is not None and value>now))
