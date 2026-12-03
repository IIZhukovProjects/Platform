"""Platform-only per-link data keys, endpoint separation and withdrawal fences."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import pytest
from sqlalchemy import select, update, func
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.network.egress_repository import Records
from platform_backend.modules.network.transport_credentials import TransportCredentials, host_credentials, link_credentials, deliveries
from platform_backend.modules.secrets.repository import SecretRecords, secrets as secrets_table
from platform_backend.modules.vps import repository
from platform_backend.modules.vps.models import AGENT_VERSION
from .test_egress_discovery import system, ADMIN
from .test_agent_control_routes import seed


def broker(system):
    seed(system)
    for index, node in enumerate(('ru1','ru2','de','nl'), 1):
        repository.update_agent(system.store,node,status='ready',observed_version=AGENT_VERSION,
            remote_identity='agent_'+str(index)*32)
    service = TransportCredentials(system.store, system.service.secrets)
    with system.store.engine.connect() as connection:
        allocations = Records(connection).allocations()
    return service, {(a['gatewayVpsId'],a['exitVpsId']):a for a in allocations}


def prepare(service, allocation, actor=ADMIN):
    return service.prepare(actor, allocation['id'], allocation['incarnation'])


def endpoint(service, allocation, node):
    with service.store.engine.connect() as connection:
        revision, config = Records(connection).config()
        generation = config['ownerGeneration']
        sequence = connection.scalar(select(deliveries.c.sequence).where(deliveries.c.link_id==allocation['id'],
            deliveries.c.generation==generation).order_by(deliveries.c.sequence.desc()).limit(1)) or 0
    key = (allocation['id'], allocation['incarnation'], generation, revision)
    cache = getattr(service, '_test_delivery_cache', {})
    if key not in cache:
        issued = service.issue(ADMIN, allocation['id'], allocation['incarnation'], expected_sequence=sequence,
            idempotency_key='test-'+str(key))
        cache[key] = issued['deliveryId']
        service._test_delivery_cache = cache
    return service.for_node(ADMIN, cache[key], node)


def test_prepare_is_atomic_idempotent_and_endpoint_private_keys_are_separated(system):
    service, allocations = broker(system);a=allocations['ru1','de']
    first=prepare(service,a)
    assert prepare(service,a)==first and first['status']=='prepared'
    assert 'PRIVATE' not in json.dumps(first) and not any('secret' in key.lower() for key in first)
    entry,exit=endpoint(service,a,'ru1'),endpoint(service,a,'de')
    assert entry.payload['carrierKey']==exit.payload['carrierKey']
    assert entry.payload['clientPrivateKey'] and entry.payload['hostPrivateKey'] is None
    assert exit.payload['hostPrivateKey'] and exit.payload['clientPrivateKey'] is None
    assert entry.payload['hostPublicKey']==exit.payload['hostPublicKey']==first['hostPublicKey']
    assert entry.payload['clientPublicKey']==exit.payload['clientPublicKey']==first['clientPublicKey']
    assert entry.payload['peerAddress']=='192.0.2.3' and exit.payload['peerAddress']=='192.0.2.1'
    assert 'PRIVATE' not in repr(entry) and entry.payload['carrierKey'] not in json.dumps(entry.public())
    public_view=entry.public();public_view['allocation']['entryTunnel']=123
    assert entry.payload['allocation']['entryTunnel']==a['entryTunnel']
    with system.store.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(link_credentials))==1
        assert connection.scalar(select(func.count()).select_from(host_credentials))==1
    with pytest.raises(DomainError):endpoint(service,a,'unassigned')
    import sqlite3
    database=sqlite3.connect(system.store.engine.url.database)
    try:dump='\n'.join(database.iterdump())
    finally:database.close()
    for secret in (entry.payload['carrierKey'],entry.payload['clientPrivateKey'],exit.payload['hostPrivateKey']):
        assert secret not in dump


def test_same_foreign_host_identity_is_shared_but_link_secrets_are_distinct(system):
    service, allocations=broker(system);one=allocations['ru1','de'];two=allocations['ru2','de']
    prepare(service,one);prepare(service,two)
    first,second=endpoint(service,one,'ru1').payload,endpoint(service,two,'ru2').payload
    assert first['hostPublicKey']==second['hostPublicKey']
    assert first['carrierKey']!=second['carrierKey'] and first['clientPrivateKey']!=second['clientPrivateKey']
    with system.store.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(host_credentials))==1


def test_missing_endpoint_identity_cannot_select_private_exit_keys(system):
    service,allocations=broker(system);a=allocations['ru1','de']
    prepare(service,a)
    with pytest.raises(DomainError):endpoint(service,a,None)


@pytest.mark.parametrize('change',['revoked','unobserved','version','pin','address','identity','label'])
def test_data_credentials_cannot_be_issued_after_host_authority_changes(system,change):
    service, allocations=broker(system);a=allocations['ru1','de'];prepare(service,a)
    if change=='revoked':repository.update_agent(system.store,'de',desired_status='revoked')
    elif change=='unobserved':repository.update_agent(system.store,'de',status='pending')
    elif change=='version':repository.update_agent(system.store,'de',observed_version='0.2.0')
    elif change=='identity':repository.update_agent(system.store,'de',remote_identity='agent_'+'f'*32)
    else:
        host=system.store.host('de');public=json.loads(host['public'])
        if change=='pin':public['hostKeyFingerprint']='SHA256:other-pin'
        elif change=='address':public['sshHost']='192.0.2.99'
        else:public['labels']['vpn.exit']='false'
        system.store.save_host('de',public=json.dumps(public))
    with pytest.raises(DomainError):endpoint(service,a,'ru1')
    with pytest.raises(DomainError):prepare(service,a)


@pytest.mark.parametrize('change',['archive','bind','version'])
def test_data_secret_archive_rebinding_and_version_replacement_fail_closed(system,change):
    service, allocations=broker(system);a=allocations['ru1','de'];prepare(service,a)
    with system.store.engine.begin() as connection:
        row=connection.execute(select(link_credentials)).mappings().one()
        records=SecretRecords(connection);secret=records.one(row['client_id'])
        if change=='archive':secret=secret.model_copy(update={'status':'archived'})
        elif change=='version':secret=secret.model_copy(update={'currentVersion':secret.currentVersion+1})
        else:
            from platform_backend.modules.secrets.models import Availability
            secret=secret.model_copy(update={'bindings':[Availability(projectId='project')]})
        records.save(secret)
    # Even the exit, which never receives the client private key, must honor its revocation.
    with pytest.raises(DomainError):endpoint(service,a,'de')
    with pytest.raises(DomainError):prepare(service,a)


def test_withdrawal_and_reactivation_rotate_link_credentials_and_preserve_exit_identity(system):
    service, allocations=broker(system);a=allocations['ru1','de'];prepare(service,a)
    before=endpoint(service,a,'ru1').payload
    removed=deepcopy(system.config);removed['topology']['pools'][0]['exits']=['nl']
    system.service.configure(ADMIN,removed,1,'remove-data-link')
    with pytest.raises(DomainError):endpoint(service,a,'ru1')
    with pytest.raises(DomainError):prepare(service,a)
    system.service.configure(ADMIN,system.config,2,'reactivate-data-link')
    with system.store.engine.connect() as connection:
        restored=next(value for value in Records(connection).allocations() if value['id']==a['id'])
    assert restored['incarnation']==a['incarnation']+1
    with pytest.raises(DomainError):prepare(service,a)
    prepare(service,restored);after=endpoint(service,restored,'ru1').payload
    assert after['carrierKey']!=before['carrierKey'] and after['clientPrivateKey']!=before['clientPrivateKey']
    assert after['hostPublicKey']==before['hostPublicKey']


def test_owner_generation_migration_requires_fresh_credentials(system):
    service, allocations=broker(system);a=allocations['ru1','de'];prepare(service,a)
    before=endpoint(service,a,'ru1').payload
    migrated={**system.config,'ownerGeneration':2}
    system.service.configure(ADMIN,migrated,1,'new-owner-generation')
    with pytest.raises(DomainError):endpoint(service,a,'ru1')
    prepare(service,a);after=endpoint(service,a,'ru1').payload
    assert after['generation']==2 and after['carrierKey']!=before['carrierKey']
    assert after['hostPublicKey']!=before['hostPublicKey']


def test_prepare_replicas_serialize_and_do_not_duplicate_secrets(system):
    service, allocations=broker(system);a=allocations['ru1','de']
    with ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(lambda _:prepare(service,a),range(4)))
    assert all(result==results[0] for result in results)
    with system.store.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(link_credentials))==1
        assert connection.scalar(select(func.count()).select_from(host_credentials))==1
        assert connection.scalar(select(func.count()).select_from(secrets_table))==4 # Existing signing + 3 data credentials.


def test_preparation_failure_rolls_back_all_secret_references(system,monkeypatch):
    service, allocations=broker(system);a=allocations['ru1','de']
    original=service.create;calls=[]
    def broken(connection,name,value):
        calls.append(name)
        if len(calls)==3:raise RuntimeError('fixture storage outage')
        return original(connection,name,value)
    monkeypatch.setattr(service,'create',broken)
    with pytest.raises(RuntimeError):prepare(service,a)
    with system.store.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(link_credentials))==0
        assert connection.scalar(select(func.count()).select_from(host_credentials))==0
        assert connection.scalar(select(func.count()).select_from(secrets_table))==1


def test_credentials_require_platform_authority_and_bounded_sequences(system):
    service, allocations=broker(system);a=allocations['ru1','de']
    with pytest.raises(DomainError):prepare(service,a,Principal('workload:application',False))
    with pytest.raises(DomainError):service.prepare(ADMIN,a['id'],True)
    prepare(service,a)
    for args in ({'expected_sequence':True},{'expected_sequence':-1},{'ttl_seconds':59},{'ttl_seconds':86401}):
        with pytest.raises(DomainError):
            service.issue(ADMIN,a['id'],a['incarnation'],idempotency_key='bounded',**({'expected_sequence':0}|args))



def test_delivery_is_immutable_idempotent_and_replay_does_not_extend_authority(system):
    service, allocations=broker(system);a=allocations['ru1','de'];prepare(service,a)
    clock=[int(service.clock())];service.clock=lambda:clock[0]
    first=service.issue(ADMIN,a['id'],a['incarnation'],expected_sequence=0,idempotency_key='paired',ttl_seconds=60)
    raw=service.for_node(ADMIN,first['deliveryId'],'ru1').payload
    clock[0]+=10
    assert service.issue(ADMIN,a['id'],a['incarnation'],expected_sequence=0,idempotency_key='paired',ttl_seconds=60)==first
    assert service.for_node(ADMIN,first['deliveryId'],'ru1').payload==raw
    with pytest.raises(DomainError):service.issue(ADMIN,a['id'],a['incarnation'],expected_sequence=0,idempotency_key='paired',ttl_seconds=61)
    with pytest.raises(DomainError):service.issue(ADMIN,a['id'],a['incarnation'],expected_sequence=0,idempotency_key='wrong-sequence')
    clock[0]=raw['expiresAt']
    with pytest.raises(DomainError):service.for_node(ADMIN,first['deliveryId'],'ru1')


def test_new_sequence_supersedes_old_root_envelope_with_same_stable_data_identity(system):
    service, allocations=broker(system);a=allocations['ru1','de'];prepare(service,a)
    old=service.issue(ADMIN,a['id'],a['incarnation'],expected_sequence=0,idempotency_key='first')
    before=service.for_node(ADMIN,old['deliveryId'],'ru1').payload
    new=service.issue(ADMIN,a['id'],a['incarnation'],expected_sequence=1,idempotency_key='renew')
    assert new['sequence']==2
    with pytest.raises(DomainError):service.for_node(ADMIN,old['deliveryId'],'ru1')
    after=service.for_node(ADMIN,new['deliveryId'],'ru1').payload
    assert after['carrierKey']==before['carrierKey'] and after['clientPrivateKey']==before['clientPrivateKey']
    assert after['hostPublicKey']==before['hostPublicKey']
    with system.store.engine.connect() as connection:
        rows=connection.execute(select(deliveries)).mappings().all()
    assert all('PRIVATE' not in row['intent'] and before['carrierKey'] not in row['intent'] for row in rows)


def test_config_revision_change_blocks_old_delivery_even_if_allocation_identity_stays(system):
    service, allocations=broker(system);a=allocations['ru1','de'];prepare(service,a)
    issued=service.issue(ADMIN,a['id'],a['incarnation'],expected_sequence=0,idempotency_key='old-config')
    changed=deepcopy(system.config);changed['bindings'][0]['leaseSeconds']=60
    system.service.configure(ADMIN,changed,1,'configuration-revision')
    with pytest.raises(DomainError):service.for_node(ADMIN,issued['deliveryId'],'ru1')


def test_migration34_preserves_existing_configuration_keys_and_queue(system):
    from platform_backend.modules.vps.schema import initialize, versions
    from platform_backend.modules.vps.repository import jobs
    from sqlalchemy import delete, inspect
    from platform_backend.modules.network.egress_repository import transport_links
    with system.store.engine.begin() as connection:
        before_jobs=[tuple(row) for row in connection.execute(select(jobs))]
        before_links=[tuple(row) for row in connection.execute(select(transport_links))]
        before_config=Records(connection).config()
        for table in (deliveries,link_credentials,host_credentials):table.drop(connection)
        connection.execute(delete(versions).where(versions.c.version==34))
    initialize(system.store.engine);initialize(system.store.engine)
    with system.store.engine.connect() as connection:
        assert before_jobs==[tuple(row) for row in connection.execute(select(jobs))]
        assert before_links==[tuple(row) for row in connection.execute(select(transport_links))]
        assert before_config==Records(connection).config()
        assert connection.scalar(select(func.max(versions.c.version)))==38
        assert all(inspect(connection).has_table(table.name) for table in (deliveries,link_credentials,host_credentials))



def test_native_bearer_rotation_preserves_the_issued_data_channel_identity(system):
    service, allocations=broker(system);a=allocations['ru1','de'];prepare(service,a)
    issued=service.issue(ADMIN,a['id'],a['incarnation'],expected_sequence=0,idempotency_key='data-survives-management-rotation')
    before=service.for_node(ADMIN,issued['deliveryId'],'ru1').payload
    for node in ('ru1','de'):
        host=system.store.host(node);credential=system.store.decrypt(host['credential'])
        credential['agent_token']='rotated-management-token-'+node
        system.store.save_host(node,credential=system.store.encrypt(credential))
        repository.update_agent(system.store,node,credential_generation=2)
    assert service.for_node(ADMIN,issued['deliveryId'],'ru1').payload==before
