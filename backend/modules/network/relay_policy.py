"""Pure server-side relay projection; callers must guard the current controller scope.

The public plan can be persisted in a reference-only outbox. Private TLS is
attached only after the worker revalidates that outbox and the broker reference.
Wire defaults/order are cross-checked against the independently installed node.
"""
from dataclasses import dataclass,field
from copy import deepcopy
import hashlib,ipaddress,json,math,re,time
from urllib.parse import urlsplit
from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from platform_backend.common.errors import DomainError
from .egress_contracts import ControllerConfiguration
from .egress_topology import compile_topology


def encoded(value,*,sorted_keys=False):return json.dumps(value,sort_keys=sorted_keys,separators=(',',':'),ensure_ascii=sorted_keys).encode()
def digest(value,*,sorted_keys=False):return hashlib.sha256(encoded(value,sorted_keys=sorted_keys)).hexdigest()


@dataclass(frozen=True)
class PublicRelayPlan:
    configuration:dict=field(repr=False)
    grant:dict=field(repr=False)
    tls:dict|None=field(default=None,repr=False)

    def command(self,private_tls=None):
        configuration=deepcopy(self.configuration)
        if self.tls is None:
            if private_tls is not None:raise DomainError('conflict','Exit cannot receive proxy TLS credentials')
        else:
            try:
                if (not isinstance(private_tls,dict) or set(private_tls)!={'serverName','certificate','privateKey','caCertificate'}
                        or private_tls['serverName']!=self.tls['serverName'] or private_tls['caCertificate']!=self.tls['caCertificate']):raise ValueError
                cert=x509.load_pem_x509_certificate(private_tls['certificate'].encode())
                key=serialization.load_pem_private_key(private_tls['privateKey'].encode(),None)
                pub=lambda value:value.public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
                if (cert.fingerprint(hashes.SHA256()).hex()!=self.tls['certificateFingerprint']
                        or pub(key.public_key())!=pub(cert.public_key())):raise ValueError
            except (ValueError,KeyError,TypeError,AttributeError):raise DomainError('conflict','Private TLS does not match immutable relay plan') from None
            configuration['spec']['tls']=deepcopy(private_tls)
        return {'operation':'configure','grant':deepcopy(self.grant),'configuration':configuration}


def assigned_proxy_listener(endpoint, node):
    """Bind the configured node address; hostname endpoints default to its mesh."""
    host=urlsplit(endpoint.url).hostname
    try:address=ipaddress.ip_address(host)
    except ValueError:
        try:
            mesh=ipaddress.ip_address(node.meshAddress)
            if not mesh.is_private or mesh.is_loopback or mesh.is_link_local or mesh.is_unspecified:raise ValueError
            return str(mesh)
        except ValueError:raise DomainError('conflict','Hostname proxy requires an assigned private management address') from None
    assigned=set()
    for value in (node.meshAddress,node.transportHost):
        try:assigned.add(ipaddress.ip_address(value))
        except ValueError:pass
    if address not in assigned:
        raise DomainError('conflict','Proxy endpoint is not an assigned address of its node')
    return str(address)


def project_relay(view,node,role,sequence,*,data_link_id=None,available_links=None,tls=None,expires_at=None,now=None):
    """Compile trusted Platform view, never an HTTP caller-supplied snapshot."""
    view=ControllerConfiguration.model_validate(view);config=view.configuration
    now=time.time() if now is None else now
    if (not re.fullmatch(r'[a-zA-Z0-9_-]{1,70}',node) or role not in ('proxy','exit')
            or type(sequence) is not int or not 1<=sequence<2**32
            or view.issuedAt>now+1 or not now<view.validUntil or not 0<view.validUntil-view.issuedAt<=60):
        raise DomainError('conflict','Fresh exact relay projection coordinates required')
    until=float(view.validUntil if expires_at is None else expires_at)
    if not math.isfinite(until) or not now<until or not 0<until-view.issuedAt<=900:
        raise DomainError('conflict','Bounded current relay permission required')
    nodes={value.vpsId:value for value in view.nodes}
    labels={key:value.labels for key,value in nodes.items() if value.status!='detached'}
    try:topology=compile_topology(config.topology,labels)
    except ValueError:raise DomainError('conflict','Relay assignments require reconciliation') from None
    allocations=[a for a in view.allocations if a.active]
    if (len({(a.gatewayVpsId,a.exitVpsId) for a in allocations})!=len(allocations) or
            {(a.gatewayVpsId,a.exitVpsId) for a in allocations}!={(a.source_vps_id,a.exit_vps_id) for a in topology.links}):
        raise DomainError('conflict','Active transport allocations differ from assigned graph')
    allocated={a.id:a for a in allocations}
    if len(allocated)!=len(allocations):raise DomainError('conflict','Duplicate relay allocation')
    selected=set(allocated) if available_links is None else set(available_links)
    if not selected<=set(allocated):raise DomainError('conflict','Relay cannot use an unassigned data allocation')
    gateways={g.vpsId:g for g in config.topology.gateways};pools={p.id:set(p.exits) for p in config.topology.pools}
    proxy_ids={g.vpsId for g in config.topology.gateways if 'proxy' in g.roles}
    target=nodes.get(node)
    if not target or target.status=='detached' or node in view.retiringNodes:raise DomainError('conflict','Relay node is unavailable')
    if role=='proxy':
        if node not in proxy_ids or data_link_id is not None:raise DomainError('conflict','Exact assigned proxy component required')
        links=[a for a in allocations if a.id in selected and a.gatewayVpsId==node]
        peers={node}
        endpoint=next(p for p in config.proxies if p.vpsId==node)
        listen=[assigned_proxy_listener(endpoint,target)]
    else:
        link=allocated.get(data_link_id)
        if not link or link.id not in selected or link.exitVpsId!=node or link.gatewayVpsId not in proxy_ids or tls is not None:
            raise DomainError('conflict','Exact available HTTP exit link required')
        links=[link];peers={link.gatewayVpsId};listen=sorted((link.exitAddress4,link.exitAddress6))
    listen=sorted(str(ipaddress.ip_address(value)) for value in listen)
    if any(ipaddress.ip_address(value).is_unspecified or ipaddress.ip_address(value).is_multicast or ipaddress.ip_address(value).is_link_local for value in listen):
        raise DomainError('conflict','Assigned numeric relay listeners required')
    keys={}
    try:
        for peer in sorted(peers):
            value=view.verificationKeys[peer]
            if not isinstance(serialization.load_pem_public_key(value.encode()),Ed25519PublicKey):raise ValueError
            keys[peer]=value
    except (ValueError,KeyError,TypeError):raise DomainError('conflict','Exact proxy verification keys required') from None
    clients=config.topology.clients
    addresses={}
    for client in clients:
        source=nodes.get(client.sourceVpsId);values=[]
        if source and source.status!='detached':
            for value in (source.meshAddress,source.transportHost):
                try:
                    address=ipaddress.ip_address(value)
                    if not address.is_unspecified and not address.is_multicast and not address.is_link_local:values.append(str(address))
                except ValueError:pass
        addresses[client.sourceVpsId]=sorted(set(values))
    bindings={}
    for binding in config.bindings:
        exits=pools[binding.poolId]&pools[gateways[node].poolId] if role=='proxy' else pools[binding.poolId]&{node}
        bindings[binding.id]={'enabled':binding.enabled and binding.id not in view.disabledBindingIds,
            'allowedExits':sorted(exits),'sourceVpsIds':sorted(c.sourceVpsId for c in clients if peers&set(c.proxyVpsIds)),
            'destinationProfileId':binding.destinationProfileId,'maxConnections':64}
    destinations={d.id:{'domains':list(d.domains),'ports':list(d.ports),'allowAnyPublicHost':d.allowAnyPublicHost,'healthChecks':[c.model_dump() for c in d.healthChecks]} for d in config.destinations}
    paths={a.exitVpsId:{'host':a.exitAddress4,'port':8443,'interface':'tun'+str(a.entryTunnel),'sourceAddress':a.entryAddress4} for a in links} if role=='proxy' else {}
    snapshot={'nodeId':node,'generation':config.ownerGeneration,'revision':view.revision,'sequence':sequence,
        'issuedAt':float(view.issuedAt),'validUntil':until,'proxyKeys':keys,'bindings':bindings,'destinations':destinations,'links':paths,
        'sourceAddresses':addresses if role=='proxy' else {},
        'proxyPeerAddresses':{links[0].gatewayVpsId:[links[0].entryAddress4]} if role=='exit' else {},
        'revokedSubjects':list(view.revokedSubjects),'maxConnections':1024,'idleSeconds':300,'maxBytes':8589934592}
    public_tls=None
    if role=='proxy':
        endpoint=next(p for p in config.proxies if p.vpsId==node)
        if (not isinstance(tls,dict) or set(tls)!={'nodeId','generation','endpoint','serverName','certificateFingerprint','expiresAt','caCertificate','caFingerprint','credentialRef','credentialVersion'}
                or tls.get('nodeId')!=node or tls.get('generation')!=config.ownerGeneration
                or tls.get('endpoint')!=endpoint.url or type(tls.get('expiresAt')) not in (float,int) or not math.isfinite(tls['expiresAt']) or tls['expiresAt']<=until
                or type(tls.get('credentialVersion')) is not int or tls['credentialVersion']<1
                or any(not isinstance(tls.get(k),str) or not re.fullmatch('[a-f0-9]{64}',tls[k]) for k in ('certificateFingerprint','caFingerprint'))):
            raise DomainError('conflict','Current endpoint-bound public TLS identity required')
        public_tls=deepcopy(tls)
    layout={'role':role,'listen':listen,'port':8443,'tls':public_tls['certificateFingerprint'] if public_tls else None,
        'serverName':public_tls['serverName'] if public_tls else None}
    ident=digest([node,role,data_link_id],sorted_keys=True)[:24]
    grant={'nodeId':node,'componentId':ident,'role':role,'generation':config.ownerGeneration,'revision':view.revision,'sequence':sequence,
        'expiresAt':until,'policyDigest':digest(snapshot),'layoutDigest':digest(layout,sorted_keys=True)}
    return PublicRelayPlan({'spec':{'role':role,'snapshot':snapshot,'listen':listen,'port':8443,'tls':None},
        'dataLinkId':data_link_id,'linkIncarnations':{a.id:a.incarnation for a in links}},grant,public_tls)
