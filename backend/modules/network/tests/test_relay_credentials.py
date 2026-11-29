"""Real PKI/secret store tests; preparation is not a deployed listener ACK."""
from copy import deepcopy
import json,ssl,socket,threading,time
from pathlib import Path
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest
from sqlalchemy import select,delete,update,func
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.secrets.repository import SecretRecords
from platform_backend.modules.secrets.models import Availability
from platform_backend.modules.secrets.protected_credentials import internal_credentials,credential,PROXY_SIGNING,RELAY_CA,RELAY_TLS
from platform_backend.modules.network.relay_credentials import RelayTLSCredentials,authorities,certificates
from platform_backend.modules.network.egress_contracts import ResolveRoute
from platform_backend.modules.network.egress_repository import Records
from platform_backend.modules.vps import repository
from .test_egress_discovery import system,ADMIN
from .test_transport_credentials import broker


def setup(system,*,clock=time.time):
    broker(system)
    return RelayTLSCredentials(system.store,system.service.secrets,clock=clock)


def material(service,public,*,read=False,reference=None,version=None):
    with service.store.engine.begin() as c:
        return service.for_node(c,public['nodeId'],1,public['generation'],reference or public['credentialRef'],
            version if version is not None else public['credentialVersion'],read=read)


def refs(system,public):
    with system.store.engine.connect() as c:
        ca=c.scalar(select(authorities.c.secret_id).where(authorities.c.generation==public['generation']))
    return [system.config['proxies'][0]['signingSecretRef'],ca,public['credentialRef']]


def test_preparation_public_idempotence_private_read_boundary_and_encrypted_storage(system,monkeypatch):
    service=setup(system);first=service.prepare(ADMIN,'ru1',1,1)
    second=service.prepare(ADMIN,'ru1',1,1);assert first==second
    assert 'PRIVATE KEY' not in json.dumps(first)
    raw=material(service,first,read=True)
    assert 'PRIVATE KEY' not in repr(raw) and 'BEGIN PRIVATE KEY' in raw.payload['privateKey']
    def no_read(*args,**kwargs):pytest.fail('Private key read before exact current delivery reference')
    monkeypatch.setattr(service.secrets,'reveal',no_read)
    assert service.prepare(ADMIN,'ru1',1,1)==first and material(service,first)==first
    for reference,version in [('sec_other',1),(first['credentialRef'],2),(first['credentialRef'],True)]:
        with pytest.raises(DomainError):material(service,first,read=True,reference=reference,version=version)
    import sqlite3
    db=sqlite3.connect(system.store.engine.url.database)
    try:dump='\n'.join(db.iterdump())
    finally:db.close()
    assert raw.payload['privateKey'] not in dump
    assert 'BEGIN PRIVATE KEY' not in dump and 'privateKey' not in dump


@pytest.mark.parametrize('hostname',['ru1.vpn.test','192.0.2.1','2001:db8::1'])
def test_actual_tls_verifies_issued_ca_chain_san_and_name_not_merely_pem_shape(system,tmp_path,hostname):
    service=setup(system)
    if hostname!='ru1.vpn.test':
        changed=deepcopy(system.config);host='['+hostname+']' if ':' in hostname else hostname
        changed['proxies'][0]['url']='https://'+host+':8443'
        system.service.configure(ADMIN,changed,1,'tls-endpoint')
        revision=2
    else:revision=1
    public=service.prepare(ADMIN,'ru1',revision,1)
    with system.store.engine.begin() as c:
        bundle=service.for_node(c,'ru1',revision,1,public['credentialRef'],1,read=True).payload
    cert,key=tmp_path/'cert.pem',tmp_path/'key.pem'
    cert.write_text(bundle['certificate']);key.write_text(bundle['privateKey']);key.chmod(0o600)
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(cert,key)
    listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen();listener.settimeout(5);errors=[]
    def server():
        try:
            for _ in range(3):
                connection,_=listener.accept()
                try:
                    with context.wrap_socket(connection,server_side=True) as stream:stream.sendall(b'verified')
                except ssl.SSLError:connection.close()
        except Exception as e:errors.append(e)
        finally:listener.close()
    worker=threading.Thread(target=server);worker.start();port=listener.getsockname()[1]
    try:
        trusted=ssl.create_default_context(cadata=public['caCertificate'])
        with trusted.wrap_socket(socket.create_connection(('127.0.0.1',port)),server_hostname=hostname) as stream:
            assert stream.recv(8)==b'verified'
        for client,name in [(trusted,'wrong.vpn.test'),(ssl.create_default_context(),hostname)]:
            with pytest.raises(ssl.SSLCertVerificationError):
                with client.wrap_socket(socket.create_connection(('127.0.0.1',port)),server_hostname=name):pass
    finally:worker.join(6)
    assert not worker.is_alive() and not errors


@pytest.mark.parametrize('missing',['network.internet.manage','vps.agent.manage','vps.prepare'])
def test_prepare_requires_all_infrastructure_permissions_before_secret_read(system,missing,monkeypatch):
    service=setup(system);actor=Principal('limited',False,grants=(('platform',None,tuple(
        p for p in ('network.internet.manage','vps.agent.manage','vps.prepare') if p!=missing)),))
    monkeypatch.setattr(service.secrets,'reveal',lambda *a,**k:pytest.fail('Unauthorized raw read'))
    with pytest.raises(DomainError):service.prepare(actor,'ru1',1,1)


@pytest.mark.parametrize('change',['revoked','pending','version','identity','pin','address','label','endpoint','revision','generation'])
def test_identity_assignment_or_endpoint_change_cannot_reuse_old_private_delivery(system,change,monkeypatch):
    service=setup(system);public=service.prepare(ADMIN,'ru1',1,1)
    if change=='revoked':repository.update_agent(system.store,'ru1',desired_status='revoked')
    elif change=='pending':repository.update_agent(system.store,'ru1',status='pending')
    elif change=='version':repository.update_agent(system.store,'ru1',observed_version='0.0.1')
    elif change=='identity':repository.update_agent(system.store,'ru1',remote_identity='agent_'+'f'*32)
    elif change in ('pin','address','label'):
        host=system.store.host('ru1');raw=json.loads(host['public'])
        if change=='pin':raw['hostKeyFingerprint']='SHA256:changed'
        elif change=='address':raw['sshHost']='192.0.2.99'
        else:raw['labels']['vpn.proxy']='false'
        system.store.save_host('ru1',public=json.dumps(raw))
    else:
        config=deepcopy(system.config)
        if change=='endpoint':config['proxies'][0]['url']='https://new.vpn.test:8443'
        elif change=='generation':config['ownerGeneration']=2
        else:config['bindings'][0]['leaseSeconds']=60
        system.service.configure(ADMIN,config,1,'changed')
    monkeypatch.setattr(service.secrets,'reveal',lambda *a,**k:pytest.fail('Stale private read'))
    with pytest.raises(DomainError):material(service,public,read=True)


@pytest.mark.parametrize('change',['archive','version','binding'])
def test_secret_metadata_invalidates_tls_and_signing_even_for_injected_legacy_bindings(system,change):
    service=setup(system);public=service.prepare(ADMIN,'ru1',1,1)
    for reference in refs(system,public):
        with service.secrets.repository.transaction() as records:
            old=records.one(reference)
            if change=='archive':new=old.model_copy(update={'status':'archived'})
            elif change=='version':new=old.model_copy(update={'currentVersion':old.currentVersion+1})
            else:new=old.model_copy(update={'bindings':[Availability(projectId='project',applicationId='app',environmentId='prod',serviceId='svc-ai',runtime=True)]})
            records.save(new)
        with pytest.raises(DomainError):
            if reference==refs(system,public)[0]:system.service.resolve(system.workload,ResolveRoute(bindingId='vpn-ai'))
            else:material(service,public,read=True)
        with pytest.raises(DomainError):service.secrets.reveal_workload(ADMIN,system.workload,reference,read_value=False)
        with service.secrets.repository.transaction() as records:records.save(old)


def test_all_internal_purposes_reject_application_bindings_connections_and_cross_purpose(system):
    service=setup(system);public=service.prepare(ADMIN,'ru1',1,1)
    for reference in refs(system,public):
        secret=service.secrets.get(ADMIN,reference)
        with pytest.raises(DomainError):service.secrets.update(ADMIN,reference,secret.revision,{'bindings':[Availability(projectId='project')]})
        with pytest.raises(DomainError):service.secrets.authorize_reference(ADMIN,reference)
        with system.store.engine.begin() as c:
            with pytest.raises(DomainError):credential(c,reference,1,'other-internal-purpose',reserve=True)


def test_signing_key_reserved_at_creation_and_after_configuration_replacement(system):
    old=system.config['proxies'][0]['signingSecretRef'];key=system.service.create_proxy_key(ADMIN,'ru1')
    changed=deepcopy(system.config)
    for proxy in changed['proxies']:proxy['signingSecretRef']=key['signingSecretRef']
    system.service.configure(ADMIN,changed,1,'replace-signing')
    for reference in (old,key['signingSecretRef']):
        with pytest.raises(DomainError):system.service.secrets.authorize_reference(ADMIN,reference)
    created=system.service.create_proxy_key(ADMIN,'ru1')
    with pytest.raises(DomainError):system.service.secrets.authorize_reference(ADMIN,created['signingSecretRef'])


def test_leaf_renewal_keeps_ca_and_retires_old_private_delivery_without_rebinding_old_secret(system):
    clock=[time.time()];service=setup(system,clock=lambda:clock[0]);first=service.prepare(ADMIN,'ru1',1,1)
    clock[0]+=6.5*86400
    second=service.prepare(ADMIN,'ru1',1,1)
    assert first['credentialRef']!=second['credentialRef'] and first['caCertificate']==second['caCertificate']
    assert second['expiresAt']>first['expiresAt']
    with pytest.raises(DomainError):material(service,first,read=True)
    with pytest.raises(DomainError):service.secrets.authorize_reference(ADMIN,first['credentialRef'])
    assert material(service,second,read=True).payload['caCertificate']==first['caCertificate']


def test_schema36_upgrade_preserves_configuration_jobs_and_backfills_legacy_signing_protection(system):
    from platform_backend.modules.vps.schema import initialize,versions
    with system.store.engine.begin() as c:
        before_config=Records(c).config();before_jobs=[tuple(r) for r in c.execute(select(repository.jobs))]
        certificates.drop(c);authorities.drop(c);internal_credentials.drop(c)
        c.execute(delete(versions).where(versions.c.version==36))
    initialize(system.store.engine);initialize(system.store.engine)
    with system.store.engine.connect() as c:
        assert Records(c).config()==before_config and before_jobs==[tuple(r) for r in c.execute(select(repository.jobs))]
        assert c.scalar(select(func.max(versions.c.version)))==38
        assert c.scalar(select(internal_credentials.c.purpose))==PROXY_SIGNING
    with pytest.raises(DomainError):system.service.secrets.authorize_reference(ADMIN,system.config['proxies'][0]['signingSecretRef'])


def test_parallel_prepare_has_one_ca_and_one_current_leaf(system):
    from concurrent.futures import ThreadPoolExecutor
    service=setup(system)
    with ThreadPoolExecutor(max_workers=2) as pool:
        values=list(pool.map(lambda _:service.prepare(ADMIN,'ru1',1,1),range(2)))
    assert values[0]==values[1]
    with system.store.engine.connect() as c:
        assert c.scalar(select(func.count()).select_from(authorities))==1
        assert c.scalar(select(func.count()).select_from(certificates))==1


def test_failed_leaf_creation_rolls_back_ca_secret_registry_and_public_rows(system,monkeypatch):
    from platform_backend.modules.secrets.repository import secrets as table
    service=setup(system)
    with system.store.engine.connect() as c:before=c.scalar(select(func.count()).select_from(table))
    original=service.secrets.create;calls=[]
    def fail(*args,**kwargs):
        calls.append(1)
        if len(calls)==2:raise RuntimeError('controlled leaf failure')
        return original(*args,**kwargs)
    monkeypatch.setattr(service.secrets,'create',fail)
    with pytest.raises(RuntimeError):service.prepare(ADMIN,'ru1',1,1)
    with system.store.engine.connect() as c:
        assert c.scalar(select(func.count()).select_from(table))==before
        assert c.scalar(select(func.count()).select_from(authorities))==0
        assert c.scalar(select(func.count()).select_from(certificates))==0
        assert set(c.execute(select(internal_credentials.c.purpose)).scalars())=={PROXY_SIGNING}


def test_owner_generation_rotation_changes_ca_and_keeps_old_secrets_reserved(system):
    service=setup(system);first=service.prepare(ADMIN,'ru1',1,1);old_refs=refs(system,first)
    changed=deepcopy(system.config);changed['ownerGeneration']=2
    system.service.configure(ADMIN,changed,1,'new-owner')
    second=service.prepare(ADMIN,'ru1',2,2)
    assert second['caCertificate']!=first['caCertificate'] and second['credentialRef']!=first['credentialRef']
    with pytest.raises(DomainError):material(service,first,read=True)
    for reference in old_refs:
        with pytest.raises(DomainError):service.secrets.authorize_reference(ADMIN,reference)


@pytest.mark.skipif(not __import__('os').environ.get('PLATFORM_TEST_POSTGRES_URL'),reason='Set PLATFORM_TEST_POSTGRES_URL')
def test_postgres_parallel_tls_prepare_and_archive_linearizes_with_private_read(tmp_path,monkeypatch):
    import importlib,os
    from uuid import uuid4
    from concurrent.futures import ThreadPoolExecutor,TimeoutError
    from platform_backend.modules.vps.repository import Store
    builder=importlib.import_module('platform_backend.modules.network.tests.test_egress_discovery')
    from sqlalchemy import create_engine
    admin=create_engine(os.environ['PLATFORM_TEST_POSTGRES_URL']);schema='relay_tls_'+uuid4().hex
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    url=admin.url.update_query_dict({'options':'-csearch_path='+schema})
    monkeypatch.setattr(builder,'Store',lambda _url,key,state_dir:Store(url,key,state_dir))
    fixture=builder.system.__wrapped__(tmp_path);release=threading.Event()
    try:
        system=next(fixture);service=setup(system)
        with ThreadPoolExecutor(max_workers=2) as pool:
            values=list(pool.map(lambda _:service.prepare(ADMIN,'ru1',1,1),range(2)))
        assert values[0]==values[1];public=values[0]
        started=threading.Event();archiving=threading.Event();original=service.secrets.reveal
        def delayed(actor,ident,*args,**kwargs):
            if ident==public['credentialRef']:
                started.set();assert release.wait(5)
            return original(actor,ident,*args,**kwargs)
        monkeypatch.setattr(service.secrets,'reveal',delayed)
        secret=service.secrets.get(ADMIN,public['credentialRef'])
        def archive():
            archiving.set();service.secrets.archive(ADMIN,secret.id,secret.revision)
        with ThreadPoolExecutor(max_workers=2) as pool:
            reading=pool.submit(material,service,public,read=True)
            assert started.wait(5)
            writing=pool.submit(archive);assert archiving.wait(5)
            with pytest.raises(TimeoutError):writing.result(.2)
            release.set();assert 'BEGIN PRIVATE KEY' in reading.result(5).payload['privateKey'];writing.result(5)
        with pytest.raises(DomainError):material(service,public,read=True)
    finally:
        release.set()
        fixture.close()
        with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()


@pytest.mark.parametrize('endpoint',['https://bad..vpn.test:8443','https://ru1.vpn.test:443'])
def test_tls_rejects_invalid_name_or_unmanaged_port_before_ca_creation(system,endpoint):
    service=setup(system);changed=deepcopy(system.config);changed['proxies'][0]['url']=endpoint
    with pytest.raises(DomainError):
        system.service.configure(ADMIN,changed,1,'invalid-endpoint')
        service.prepare(ADMIN,'ru1',2,1)
    with system.store.engine.connect() as c:assert c.scalar(select(func.count()).select_from(authorities))==0
