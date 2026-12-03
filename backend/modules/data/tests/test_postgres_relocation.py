"""Catalog transaction tests; PG identity proof is tested separately on real PG."""
from uuid import uuid4
import pytest
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.data.models import NodeAssignment,Scope
from platform_backend.modules.data.repository import now,Records,infra_jobs,audit
from platform_backend.modules.data import postgres_relocation as relocation
from .test_infrastructure import setup,ADMIN
from platform_backend.modules.vps.tests import support


@pytest.fixture
def store(tmp_path,monkeypatch):
    import os
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    target=os.environ.get('PLATFORM_PROMOTED_QA_DATABASE_URL')
    if not target:
        yield from support.store.__wrapped__(tmp_path)
        return
    url=make_url(target)
    assert url.host=='qa-promoted' and url.database=='postgres', 'Only the isolated promoted QA alias is allowed'
    admin=create_engine(url);schema='relocation_qa_'+uuid4().hex
    with admin.begin() as c:c.exec_driver_sql('CREATE SCHEMA '+schema)
    real_store=support.Store
    monkeypatch.setattr(support,'Store',lambda _url,key,state:real_store(url.update_query_dict({'options':'-csearch_path='+schema}),key,state))
    generator=support.store.__wrapped__(tmp_path)
    try:yield next(generator)
    finally:
        generator.close()
        with admin.begin() as c:c.exec_driver_sql('DROP SCHEMA '+schema+' CASCADE')
        admin.dispose()


@pytest.fixture
def prepared(setup,monkeypatch):
    service,data,_,target,_,project,store=setup
    cluster=data.create_cluster(ADMIN,dict(name='Control',kind='postgresql',engine='postgresql',management='managed',profile='single',bindings=[Scope(projectId=project.id)]))
    database='control';system='7708026981054193700'
    if store.engine.dialect.name=='postgresql':
        with store.engine.connect() as c:
            row=c.exec_driver_sql('SELECT current_database(),system_identifier::text,timeline_id FROM pg_control_system(),pg_control_checkpoint()').one()
            database,system,timeline=row;assert timeline==2,'Test requires the promoted QA database'
    connections=[]
    for purpose in ('administration','browsing-read'):
        connections.append(data.create_connection(ADMIN,dict(clusterId=cluster.id,name=purpose,purpose=purpose,
            host='10.77.0.1',port=28600,database=database,credentialRef='sec_fixture',tlsMode='disable')))
    resource=data.create_resource(ADMIN,cluster.id,dict(kind='postgresql-database',name=database,readConnectionId=connections[1].id,bindings=[]))
    stamp=now();node=NodeAssignment(id='dn_'+uuid4().hex,revision=1,createdAt=stamp,updatedAt=stamp,
        clusterId=cluster.id,vpsId='vps_one',address='10.77.0.1',instanceId=cluster.id+'-0',zone='zone-1',
        port=28600,cpu=1,memoryBytes=1024**3,diskBytes=2*1024**3,state='running',healthy=True)
    with service.repository.transaction() as records:
        cluster=cluster.model_copy(update=dict(phase='ready',generation=3,adminConnectionId=connections[0].id))
        records.catalog.save('clusters',cluster)
        records.catalog.save('resources',resource.model_copy(update={'platformInternal':True}))
        records.save('nodes',node,new=True)
    service.set_policy(ADMIN,cluster.id,dict(enabled=False,hour=3,timezone='UTC',keepLast=3,targetIds=[target.id]))
    plan=relocation.RetainedPostgresMove(operationId='dij_'+uuid4().hex,clusterId=cluster.id,
        clusterRevision=cluster.revision,clusterGeneration=cluster.generation,nodeId=node.id,instanceId=node.instanceId,
        nodeHash=relocation.digest(node),connectionHashes={c.id:relocation.digest(c) for c in connections},
        targetVpsId='vps_2',targetAddress='10.77.0.2',targetPort=28000,
        systemIdentifier=system,sourceTimeline=1,promotedTimeline=2)
    if store.engine.dialect.name!='postgresql':monkeypatch.setattr(relocation,'_verify_target',lambda c,p:database)
    return service,data,store,plan


def snapshot(service):
    with service.repository.transaction() as r:
        return {'clusters':{x.id:relocation.digest(x) for x in r.catalog.all('clusters')},
                'clusterScopes':{x.id:[v.model_dump(mode='json') for v in x.bindings] for x in r.catalog.all('clusters')},'nodes':{x.id:relocation.digest(x) for x in r.all('nodes')},
                'connections':{x.id:relocation.digest(x) for x in r.catalog.all('connections')},
                'resources':{x.id:relocation.digest(x) for x in r.catalog.all('resources')},
                'policies':{x.id:relocation.digest(x) for x in r.all('policies')},
                'jobs':r.jobs()}


def test_atomic_adoption_keeps_credentials_resources_backups_and_records_completed_receipt(prepared):
    service,data,store,plan=prepared;before=snapshot(service)
    out=relocation.adopt(service,ADMIN,plan)
    assert out['current'] and not out['alreadyApplied'] and out['operation'].status=='succeeded'
    with service.repository.transaction() as r:
        node=r.one('nodes',plan.nodeId);cluster=r.catalog.one('clusters',plan.clusterId)
        assert (node.vpsId,node.address,node.port,node.instanceId)==('vps_2','10.77.0.2',28000,plan.instanceId)
        assert (node.cpu,node.memoryBytes,node.diskBytes)==(1,1024**3,2*1024**3)
        assert cluster.generation==4
        for ident in plan.connectionHashes:
            c=r.catalog.one('connections',ident)
            assert c.host=='10.77.0.2' and c.port==28000 and c.credentialRef=='sec_fixture'
            assert c.database==(store.engine.url.database if store.engine.dialect.name=='postgresql' else 'control')
        events=r.connection.execute(select(audit.c.payload)).scalars().all()
        assert sum('infra.storage-relocated' in value for value in events)==1
    after=snapshot(service)
    assert before['resources']==after['resources'] and before['policies']==after['policies']
    assert before['clusterScopes']==after['clusterScopes']
    again=relocation.adopt(service,ADMIN,plan)
    assert again['alreadyApplied'] and again['current'] and snapshot(service)==after
    assert service.repository.claim('worker') is None # Never queue a data-initializing apply.


def test_duplicate_operation_with_changed_plan_is_rejected(prepared):
    service,_,_,plan=prepared;relocation.adopt(service,ADMIN,plan)
    with pytest.raises(DomainError):relocation.adopt(service,ADMIN,plan.model_copy(update={'targetPort':28032}))


@pytest.mark.parametrize('change',['generation','node','connection','extra-connection','internal-resource','target'])
def test_stale_catalog_or_target_never_partially_rewrites(prepared,change):
    service,data,store,plan=prepared
    with service.repository.transaction() as r:
        if change=='generation':
            c=r.catalog.one('clusters',plan.clusterId);r.catalog.save('clusters',c.model_copy(update={'generation':c.generation+1}))
        elif change=='node':
            n=r.one('nodes',plan.nodeId);r.save('nodes',n.model_copy(update={'memoryBytes':n.memoryBytes*2}))
        elif change=='connection':
            c=r.catalog.one('connections',next(iter(plan.connectionHashes)));r.catalog.save('connections',c.model_copy(update={'credentialRef':'sec_changed'}))
        elif change=='extra-connection':
            c=r.catalog.one('connections',next(iter(plan.connectionHashes)));r.catalog.save('connections',c.model_copy(update={'id':'conn_'+uuid4().hex}),new=True)
        elif change=='internal-resource':
            resource=next(x for x in r.catalog.all('resources') if x.clusterId==plan.clusterId);r.catalog.save('resources',resource.model_copy(update={'platformInternal':False}))
    if change=='target':store.save_host('vps_2',status='detached')
    before=snapshot(service)
    with pytest.raises(DomainError):relocation.adopt(service,ADMIN,plan)
    assert snapshot(service)==before


def test_failure_after_first_connection_update_rolls_back_node_and_all_connections(prepared,monkeypatch):
    service,_,_,plan=prepared;before=snapshot(service);original=Records.save
    def fail(self,kind,model,new=False):
        value=original(self,kind,model,new)
        if kind=='connections':raise RuntimeError('Injected failure mid transaction')
        return value
    monkeypatch.setattr(Records,'save',fail)
    with pytest.raises(RuntimeError):relocation.adopt(service,ADMIN,plan)
    assert snapshot(service)==before


def test_user_without_placement_approval_cannot_probe_or_mutate(prepared,monkeypatch):
    service,_,_,plan=prepared;calls=[];before=snapshot(service)
    monkeypatch.setattr(relocation,'_verify_target',lambda *args:calls.append(1))
    with pytest.raises(DomainError):relocation.adopt(service,Principal('user',False),plan)
    assert not calls and snapshot(service)==before


def test_receipt_does_not_authorize_republishing_a_subsequently_changed_placement(prepared):
    service,_,_,plan=prepared;relocation.adopt(service,ADMIN,plan)
    with service.repository.transaction() as r:
        n=r.one('nodes',plan.nodeId);r.save('nodes',n.model_copy(update={'port':28032}))
    before=snapshot(service);out=relocation.adopt(service,ADMIN,plan)
    assert out['alreadyApplied'] and not out['current'] and snapshot(service)==before



def test_concurrent_duplicate_adoption_has_one_receipt(prepared):
    from concurrent.futures import ThreadPoolExecutor
    service,_,_,plan=prepared
    with ThreadPoolExecutor(max_workers=2) as pool:
        out=list(pool.map(lambda _:relocation.adopt(service,ADMIN,plan),range(2)))
    assert sorted(x['alreadyApplied'] for x in out)==[False,True]
    assert {x['operation'].id for x in out}=={plan.operationId}
    with service.repository.transaction() as r:
        assert len([j for j in r.jobs() if j['id']==plan.operationId])==1


def test_proof_failure_does_not_change_any_metadata(prepared,monkeypatch):
    service,_,_,plan=prepared;before=snapshot(service)
    def fail(*args):raise DomainError('conflict','wrong physical PostgreSQL')
    monkeypatch.setattr(relocation,'_verify_target',fail)
    with pytest.raises(DomainError):relocation.adopt(service,ADMIN,plan)
    assert snapshot(service)==before



@pytest.mark.parametrize('status',['queued','running','outcome-unknown'])
def test_old_observation_cannot_acknowledge_after_adoption(prepared,status):
    service,data,store,plan=prepared
    job=service.request(ADMIN,plan.clusterId,'observe',{},'before-freeze')
    claim=None
    if status=='running':claim=service.repository.claim('old-worker')
    elif status=='outcome-unknown':
        with service.repository.transaction() as r:
            value=r.job(job.id);value['status']='outcome-unknown';r.save_job(value)
    with service.repository.transaction() as r:current=r.catalog.one('clusters',plan.clusterId)
    plan=plan.model_copy(update={'clusterGeneration':current.generation})
    result=relocation.adopt(service,ADMIN,plan)
    assert result['current'] and service.job(ADMIN,job.id).status=='cancelled'
    assert service.repository.claim('new-worker') is None
    if claim:
        assert not service.repository.heartbeat(claim)
        assert not service.repository.finish(claim,'succeeded')
        with pytest.raises(DomainError):service.repository.checkpoint(claim,store.encrypt({'jobId':job.id}))



@pytest.mark.parametrize('bad_pending',['mutation','future-observe'])
def test_pending_mutation_or_unexpected_future_observation_is_not_cancelled(prepared,bad_pending):
    service,_,_,plan=prepared;job=service.request(ADMIN,plan.clusterId,'observe',{},'pending')
    with service.repository.transaction() as r:
        value=r.job(job.id)
        if bad_pending=='mutation':value['action']='apply'
        else:value['generation']+=100
        r.save_job(value);generation=r.catalog.one('clusters',plan.clusterId).generation
    plan=plan.model_copy(update={'clusterGeneration':generation});before=snapshot(service)
    with pytest.raises(DomainError):relocation.adopt(service,ADMIN,plan)
    assert snapshot(service)==before


def test_cancelling_old_observations_requires_its_own_permission(prepared):
    service,_,_,plan=prepared;service.request(ADMIN,plan.clusterId,'observe',{},'pending')
    with service.repository.transaction() as r:generation=r.catalog.one('clusters',plan.clusterId).generation
    plan=plan.model_copy(update={'clusterGeneration':generation});before=snapshot(service)
    actor=Principal('limited',False,(('platform',None,('data.placement.approve','data.cluster.manage')),))
    with pytest.raises(DomainError):relocation.adopt(service,actor,plan)
    assert snapshot(service)==before



@pytest.mark.parametrize('offset',[0,16])
def test_other_retained_instance_reserves_its_entire_target_port_block(prepared,offset):
    service,_,_,plan=prepared
    with service.repository.transaction() as r:
        source=r.one('nodes',plan.nodeId);other=next(c for c in r.catalog.all('clusters') if c.id!=plan.clusterId)
        n=source.model_copy(update=dict(id='dn_'+uuid4().hex,clusterId=other.id,instanceId=other.id+'-0',
            vpsId=plan.targetVpsId,address=plan.targetAddress,port=plan.targetPort+offset,state='stopped'))
        r.save('nodes',n,new=True)
    before=snapshot(service)
    with pytest.raises(DomainError,match='port block'):relocation.adopt(service,ADMIN,plan)
    assert snapshot(service)==before


def test_neighbouring_nonoverlapping_block_does_not_prevent_adoption(prepared):
    service,_,_,plan=prepared
    with service.repository.transaction() as r:
        source=r.one('nodes',plan.nodeId);other=next(c for c in r.catalog.all('clusters') if c.id!=plan.clusterId)
        r.save('nodes',source.model_copy(update=dict(id='dn_'+uuid4().hex,clusterId=other.id,instanceId=other.id+'-0',
            vpsId=plan.targetVpsId,address=plan.targetAddress,port=plan.targetPort+32,state='stopped')),new=True)
    assert relocation.adopt(service,ADMIN,plan)['current']


@pytest.mark.parametrize('port',[8443,28001])
def test_model_copy_cannot_bypass_managed_port_validation(prepared,port):
    from pydantic import ValidationError
    service,_,_,plan=prepared;before=snapshot(service)
    with pytest.raises(ValidationError):relocation.adopt(service,ADMIN,plan.model_copy(update={'targetPort':port}))
    assert snapshot(service)==before
