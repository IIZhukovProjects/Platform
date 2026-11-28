"""Current WG configuration prerequisites, never a client Internet/DNS probe.

Read inside the network transaction. No I/O, keys, raw catalog or receipts are
exported. Reported observations cannot create a path without current root ACKs
and paired transport proof. Old successful grants are never a fallback.
"""
import json
from platform_backend.common.errors import DomainError
from .wg_forward_delivery import WGForwardDelivery,latest_policy,exact_receipt
from .transport_controller import validate_scope


def configured_paths(service,records):
    c=records.connection;revision,raw=records.config()
    if not raw or not raw.get('ingresses'):return []
    broker=WGForwardDelivery(service);policy=latest_policy(c,raw['ownerGeneration'])
    if not policy:return []
    try:
        scope=json.loads(policy['controller'])
        if scope['revision']!=revision: return []
        validate_scope(service.store,c,scope,service=service)
    except DomainError:return []
    catalog=json.loads(policy['catalog']);devices={d['id']:d for d in catalog['devices']}
    selections=json.loads(policy['selections']);now=service.clock();health=service.transport_health(records)
    cache={};exit_allocations={}
    def current(node):
        if node in cache:return cache[node]
        cache[node]=None;row=broker.latest(c,node,raw['ownerGeneration'])
        if (not row or row['operation']!='configure' or row['policy_id']!=policy['id']
                or json.loads(row['controller'])!=scope):return None
        try:
            command=broker.validate(c,row);ack=json.loads(row['ack'])
            if not ack:return None
            receipt=exact_receipt(command,ack['receipt']);grant=command['grant']
            # A count cannot identify which family/path is absent. Only a complete
            # dual-stack installation may advertise configuration prerequisites.
            if not grant['paths'] or receipt['installedTuples']!=2*len(grant['paths']):return None
            cache[node]=grant
            exit_allocations[node]={p['allocation']['id']:p['allocation'] for p in grant['paths'] if p['role']=='exit'}
        except DomainError:return None
        return cache[node]
    result=[]
    for ingress,choices in sorted(selections.items()):
        entry=current(ingress)
        if entry is None:continue
        paths={(p['source4'],p['source6'],p['allocation']['exitVpsId']):p['allocation']
            for p in entry['paths'] if p['role']=='entry'}
        ready={};selected={}
        for ident,exit in choices.items():
            device=devices[ident];allocation=paths.get((device['ipv4'],device['ipv6'],exit));foreign=current(exit)
            if not allocation or foreign is None:continue
            if exit_allocations[exit].get(allocation['id'])!=allocation:continue
            until=min(now+60,entry['expiresAt'],foreign['expiresAt'],health.get((ingress,exit),0))
            if until<=now:continue
            ready[exit]=until;selected[ident]=exit
        if selected:result.append(dict(ingressId=ingress,catalogRevision=catalog['revision'],catalogHash=catalog['policyHash'],
            selections=selected,readyUntilByExit=ready))
    return result
