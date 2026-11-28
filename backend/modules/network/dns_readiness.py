"""DNS readiness requires the current successful durable WG job, not a report."""
import json
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.repository import jobs
from .dns_receipt import validate_receipt,requirement
from .egress_contracts import NodeApplyRequest,NodeApplyReceipt


def confirm(service,records,node):
    try:
        job=records.connection.execute(select(jobs).where(jobs.c.host_id==node.vpsId,
            jobs.c.kind=='internet.node.apply').order_by(jobs.c.created_at.desc(),jobs.c.id.desc()).limit(1)).mappings().first()
        if not job or job['id']!=node.gatewayDNSOperationId or job['status']!='succeeded':raise ValueError()
        stored=json.loads(job['input']);request=NodeApplyRequest.model_validate(stored['request'])
        if job['actor_user_id']!='service:internet:'+stored['workloadId']:raise ValueError()
        service._node_authority(records,{'id':stored['workloadId']},request)
        labels=service._labels().get(node.vpsId,{})
        if labels.get('region')!='RU' or labels.get('vpn.ingress')!='true':raise ValueError()
        receipt=NodeApplyReceipt.model_validate(json.loads(job['result'])['receipt'])
        envelope=records.dispatch(job['id']);ingress=requirement(envelope) if envelope else None
        if (ingress is None or receipt.gatewayDNS!=node.gatewayDNS
                or receipt.deviceRevision!=node.deviceRevision or receipt.devicePolicyHash!=node.devicePolicyHash
                or node.deviceValidUntil>receipt.validUntil):raise ValueError()
        validate_receipt(node.gatewayDNS,node=node.vpsId,generation=node.generation,revision=node.revision,
            sequence=request.sequence,interface=ingress['interface'],request=envelope,now=service.clock(),
            bound_sockets=2*len(ingress['serverAddresses']))
    except (KeyError,TypeError,ValueError):
        raise DomainError('unavailable','Current confirmed gateway DNS operation is required') from None
