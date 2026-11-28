"""Validate public origin receipts against the immutable relay policy."""
import math
from platform_backend.common.errors import DomainError


def origin_evidence(value,configuration,now):
    try:
        if (not isinstance(value,dict) or set(value)!={'protocol','issuedAt','validUntil','families','targets'}
                or value['protocol']!='tls-origin-v1' or any(type(value[k]) not in (int,float) or not math.isfinite(value[k]) for k in ('issuedAt','validUntil'))
                or not 0<value['validUntil']-value['issuedAt']<=30 or value['issuedAt']>now+2 or value['validUntil']<=now):raise ValueError
        spec=configuration['spec'];snapshot=spec['snapshot']
        if spec['role']!='exit' or value['issuedAt']<snapshot['issuedAt']-1 or value['validUntil']>snapshot['validUntil']:raise ValueError
        families=value['families'];targets=value['targets']
        if (not isinstance(families,list) or families!=sorted(set(families)) or not set(families)<={'ipv4','ipv6'}
                or not isinstance(targets,dict) or len(targets)>64):raise ValueError
        allowed={b['destinationProfileId'] for b in snapshot['bindings'].values() if b['enabled'] and snapshot['nodeId'] in b['allowedExits']}
        allowed={i for i in allowed if snapshot['destinations'][i].get('healthChecks')}
        if not set(targets)<=allowed or families and not allowed:raise ValueError
        for values in targets.values():
            if not isinstance(values,list) or not values or values!=sorted(set(values)) or not set(values)<=set(families):raise ValueError
    except (ValueError,KeyError,TypeError):raise DomainError('unavailable','Origin receipt is stale, malformed or unassigned') from None
    return value
