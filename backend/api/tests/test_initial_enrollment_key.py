"""Explicit fresh-enrollment host key confirmation, without network inspection."""
import base64
import hashlib
import json
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from platform_backend.api.tests.test_manual_enrollment import api, store, register
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.enrollment import confirm_initial_host_key
from platform_backend.modules.identity.permissions import Principal
from platform_backend.common.errors import DomainError


def body():
    key = Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode().split()
    return dict(sshHost='192.0.2.99',sshPort=22,keyType=key[0],keyData=key[1],
        fingerprint='SHA256:'+base64.b64encode(hashlib.sha256(base64.b64decode(key[1])).digest()).decode().rstrip('='))


def confirm(api, host, value, revision='"1"'):
    return api.post('/api/v1/vps/'+host['id']+'/enrollment/host-key',json=value,headers={'If-Match':revision})


def test_initial_console_key_is_audited_bound_and_never_inspects_network(api, store, monkeypatch):
    monkeypatch.setattr('platform_backend.modules.vps.connections.inspect_key',lambda *a,**k:pytest.fail('Out-of-band assertion does not perform a network probe'))
    host, _, _ = register(api, store)
    value=body()
    before=store.decrypt(host['credential'])['agent_token']
    reply=confirm(api,host,value)
    assert reply.status_code==200,reply.text
    assert reply.json()['verificationSource']=='operator-supplied' and reply.headers['Cache-Control']=='no-store'
    current=store.host(host['id']);public=json.loads(current['public']);credential=store.decrypt(current['credential'])
    assert public['hostKeyFingerprint']==credential['expected_fingerprint']==value['fingerprint']
    assert credential['agent_token']==before and current['status']=='preparing'
    assert repository.ensure_agent(store,host['id'])['remote_identity'] is None
    assert public['hostKeyVerification']['source']=='operator-supplied'
    assert value['keyData'] not in reply.text and before not in reply.text
    with store.engine.connect() as c:
        from sqlalchemy import select
        from platform_backend.modules.vps.state_repository import audit_events
        audit=c.execute(select(audit_events).where(audit_events.c.host_id==host['id'])).mappings().one()
    assert audit['action']=='host-key.initial-console-confirmed'
    assert confirm(api,host,value).status_code==412
    repeated=confirm(api,host,value,revision='"2"')
    assert repeated.status_code==200 and repeated.json()['revision']==2
    assert confirm(api,host,body(),revision='"2"').status_code==409


@pytest.mark.parametrize('alteration',[{'sshHost':'192.0.2.7'},{'sshPort':23},{'keyData':'invalid'},
    {'fingerprint':'SHA256:'+'A'*43},{'keyType':'ssh-dss'},{'sshPort':True}])
def test_initial_console_confirmation_refuses_wrong_endpoint_key_and_fingerprint(api,store,alteration):
    host,_,_=register(api,store)
    value={**body(),**alteration}
    assert confirm(api,host,value).status_code in (409,422)
    assert not json.loads(store.host(host['id'])['public']).get('hostKeyFingerprint')


@pytest.mark.parametrize('state',['ready','detached','revoked','observed','applied','expected-pin'])
def test_initial_console_confirmation_cannot_change_existing_lifecycle_or_pin(api,store,state):
    host,_,_=register(api,store);value=body()
    repository.ensure_agent(store,host['id'])
    if state in ('ready','detached'):store.save_host(host['id'],status=state)
    elif state=='revoked':repository.update_agent(store,host['id'],desired_status='revoked')
    elif state=='observed':repository.update_agent(store,host['id'],remote_identity='existing_agent')
    elif state=='applied':repository.update_agent(store,host['id'],applied_generation=1)
    else:
        credential=store.decrypt(host['credential']);credential['expected_fingerprint']=body()['fingerprint']
        store.save_host(host['id'],credential=store.encrypt(credential))
    assert confirm(api,host,value).status_code==409


def test_initial_console_confirmation_requires_privileged_actor(api,store):
    host,_,_=register(api,store)
    with pytest.raises(DomainError,match='Permission denied'):
        confirm_initial_host_key(store,Principal('reader',False),host['id'],body(),'"1"')
    assert api.post('/api/v1/vps/'+host['id']+'/enrollment/host-key',json=body(),
        headers={'Authorization':'','If-Match':'"1"'}).status_code==401
