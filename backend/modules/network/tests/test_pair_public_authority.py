"""One public envelope validates both endpoint identities, not only its nodeId."""
import json
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.control_routes import transaction
from .test_egress_discovery import system
from .test_transport_delivery import setup,CONTROL,Native,apply_all
from .test_relay_delivery import setup as relay_setup


@pytest.mark.parametrize('kind',['transport-health','relay-link'])
@pytest.mark.parametrize('node',['ru1','de'])
@pytest.mark.parametrize('change',['agent-revoked','agent-identity','ssh-pin'])
def test_changed_endpoint_invalidates_paired_public_authority(system,kind,node,change):
    if kind=='transport-health':
        service,a=setup(system);issued=service.issue(CONTROL,a['id'],1,0,'paired')
        native=Native(service);apply_all(system,service,issued,native)
        probe=service.probe(CONTROL,issued['id'],'healthy');apply_all(system,service,probe,native,True)
        assert service.get(CONTROL,issued['id'])['healthyUntil']
    else:
        service,a,_=relay_setup(system)
        with transaction(system.store) as c:assert service.link_context(c,a['id'],1)
    if change=='agent-revoked':repository.update_agent(system.store,node,desired_status='revoked')
    elif change=='agent-identity':repository.update_agent(system.store,node,remote_identity='agent_'+'f'*32)
    else:
        host=system.store.host(node);public=json.loads(host['public']);public['hostKeyFingerprint']='SHA256:changed'
        system.store.save_host(node,public=json.dumps(public))
    if kind=='transport-health':assert service.get(CONTROL,issued['id'])['healthyUntil'] is None
    else:
        with pytest.raises(DomainError):
            with transaction(system.store) as c:service.link_context(c,a['id'],1)


@pytest.mark.parametrize('kind',['transport-health','relay-link'])
@pytest.mark.parametrize('credential',['carrier','client','foreign-host'])
def test_any_archived_pair_credential_invalidates_public_authority(system,kind,credential):
    from sqlalchemy import select
    from platform_backend.modules.network.transport_credentials import link_credentials,host_credentials
    if kind=='transport-health':
        service,a=setup(system);issued=service.issue(CONTROL,a['id'],1,0,'paired-keys')
        native=Native(service);apply_all(system,service,issued,native)
        probe=service.probe(CONTROL,issued['id'],'healthy');apply_all(system,service,probe,native,True)
        assert service.get(CONTROL,issued['id'])['healthyUntil']
    else:
        service,a,_=relay_setup(system)
        with transaction(system.store) as c:assert service.link_context(c,a['id'],1)
    with system.store.engine.connect() as c:
        if credential=='foreign-host':reference=c.scalar(select(host_credentials.c.secret_id).where(host_credentials.c.node_id=='de'))
        else:reference=c.scalar(select(link_credentials.c.carrier_id if credential=='carrier' else link_credentials.c.client_id).where(link_credentials.c.link_id==a['id']))
    secret=service.secrets.get(CONTROL,reference);service.secrets.archive(CONTROL,reference,secret.revision)
    if kind=='transport-health':assert service.get(CONTROL,issued['id'])['healthyUntil'] is None
    else:
        with pytest.raises(DomainError):
            with transaction(system.store) as c:service.link_context(c,a['id'],1)
