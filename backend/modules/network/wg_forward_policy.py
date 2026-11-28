"""Public WG forward projection; cross-checked against the independent root compiler."""
import hashlib,ipaddress,json,time
from platform_backend.common.errors import DomainError
from .egress_contracts import CatalogSnapshot,ControllerConfiguration
from .egress_topology import compile_topology


def encoded(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()
def digest(value):return hashlib.sha256(encoded(value)).hexdigest()
def authority(grant):
    return {**{k:grant[k] for k in ('nodeId','generation','revision','sequence','expiresAt','catalogRevision','catalogHash')},'grantDigest':digest(grant)}


def validate_catalog(value):
    catalog=CatalogSnapshot.model_validate(value);raw=catalog.model_dump(mode='json')
    try:
        v4,v6=[ipaddress.ip_network(v) for v in catalog.addressSpace]
        if (v4.version!=4 or v6.version!=6 or not any(v4.subnet_of(ipaddress.ip_network(n)) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16'))
                or not v6.subnet_of(ipaddress.ip_network('fc00::/7'))):raise ValueError()
        for key in ('id','publicKey','ipv4','ipv6'):
            values=[getattr(d,key) for d in catalog.devices]
            if len(set(values))!=len(values):raise ValueError()
        if [d.id for d in catalog.devices]!=sorted(d.id for d in catalog.devices):raise ValueError()
        for d in catalog.devices:
            a,b=ipaddress.ip_address(d.ipv4),ipaddress.ip_address(d.ipv6)
            if (d.revision>catalog.revision or d.deleted and d.enabled or a not in v4 or b not in v6
                    or a in (v4.network_address,v4.broadcast_address) or b in (v6.network_address,v6.broadcast_address)
                    or d.exitPool is not None and len(set(d.exitPool))!=len(d.exitPool)):raise ValueError()
    except (ValueError,TypeError):raise DomainError('invalid_input','Invalid bounded WG device catalog') from None
    return catalog


def validate_policy(view,value,selections):
    view=ControllerConfiguration.model_validate(view);config=view.configuration;catalog=validate_catalog(value)
    try:compile_topology(config.topology,{n.vpsId:n.labels for n in view.nodes if n.status!='detached'})
    except ValueError:raise DomainError('conflict','WG topology labels require reconciliation') from None
    nodes={n.vpsId:n for n in view.nodes};pools={p.id:set(p.exits) for p in config.topology.pools};gateways={g.vpsId:g for g in config.topology.gateways}
    ingresses={i.vpsId:i for i in config.ingresses};devices={d.id:d for d in catalog.devices}
    active=[a for a in view.allocations if a.active]
    expected={(g.vpsId,e) for g in config.topology.gateways for e in pools[g.poolId]}
    if (len({(a.gatewayVpsId,a.exitVpsId) for a in active})!=len(active) or {(a.gatewayVpsId,a.exitVpsId) for a in active}!=expected):
        raise DomainError('conflict','WG transport graph requires reconciliation')
    if not isinstance(selections,dict) or not set(selections)<=set(ingresses):raise DomainError('forbidden','Unassigned WG ingress selections')
    for ident,ingress in ingresses.items():
        g=gateways.get(ident);n=nodes.get(ident)
        if not g or 'ingress' not in g.roles or not n or n.status=='detached' or ident in view.retiringNodes or n.labels.get('vpn.ingress')!='true':
            raise DomainError('conflict','WG ingress assignment unavailable')
        for exit in pools[g.poolId]:
            peer=nodes.get(exit)
            if not peer or peer.status=='detached' or exit in view.retiringNodes or peer.labels.get('vpn.exit')!='true' or peer.labels.get('region')=='RU':
                raise DomainError('conflict','WG foreign exit assignment unavailable')
        networks={ipaddress.ip_interface(v).version:ipaddress.ip_interface(v) for v in ingress.serverAddresses}
        assignments=selections.get(ident,{})
        if not isinstance(assignments,dict):raise DomainError('invalid_input','Exact WG selections required')
        for device,exit in assignments.items():
            d=devices.get(device)
            if (not d or not d.enabled or d.deleted or exit not in pools[g.poolId] or d.exitPool is not None and exit not in d.exitPool
                    or any(ipaddress.ip_address(getattr(d,'ipv'+str(f))) not in networks[f].network or
                        ipaddress.ip_address(getattr(d,'ipv'+str(f)))==networks[f].ip for f in (4,6))):
                raise DomainError('forbidden','WG device exit selection is not authorized')
    return view,catalog,{k:dict(sorted(v.items())) for k,v in sorted(selections.items())}


def project_forward(view,catalog,selections,node,sequence,*,ttl=300,now=None):
    view,catalog,selections=validate_policy(view,catalog,selections);now=time.time() if now is None else now
    if (type(sequence) is not int or not 1<=sequence<2**32 or type(ttl) is not int or not 30<=ttl<=900
            or view.issuedAt>now+1 or not now<view.validUntil or not 0<view.validUntil-view.issuedAt<=60):
        raise DomainError('conflict','Fresh bounded WG forwarding authority required')
    target=next((n for n in view.nodes if n.vpsId==node),None)
    policies={i.vpsId:i for i in view.configuration.ingresses}
    active=[a for a in view.allocations if a.active]
    if (not target or target.status!='ready' or node in view.retiringNodes or
            node not in policies and not any(a.exitVpsId==node for a in active)):
        raise DomainError('conflict','Assigned WG forwarding node unavailable')
    links={(a.gatewayVpsId,a.exitVpsId):a for a in active};devices={d.id:d for d in catalog.devices};paths=[];seen=set()
    for ingress,assignments in selections.items():
        for device,exit in sorted(assignments.items()):
            allocation=links[ingress,exit];d=devices[device]
            if node==ingress:paths.append(dict(allocation=allocation.model_dump(mode='json'),role='entry',
                ingressInterface=policies[ingress].interface,source4=str(ipaddress.ip_address(d.ipv4)),source6=str(ipaddress.ip_address(d.ipv6))))
            if node==exit and allocation.id not in seen:
                seen.add(allocation.id);paths.append(dict(allocation=allocation.model_dump(mode='json'),role='exit',ingressInterface=None,
                    source4=allocation.entryAddress4,source6=allocation.entryAddress6))
    return dict(nodeId=node,generation=view.configuration.ownerGeneration,revision=view.revision,sequence=sequence,
        issuedAt=float(view.issuedAt),expiresAt=float(view.issuedAt+ttl),catalogRevision=catalog.revision,catalogHash=catalog.policyHash,paths=paths)
