import json
from sqlalchemy import event
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.delivery.repository import jobs, releases
from .test_delivery import api


def test_overview_is_compact_and_project_scoped(api):
    client, service, _, _, path, env_path = api
    app_id, env_id = path.rsplit('/',1)[1], env_path.rsplit('/',1)[1]
    app = service.catalog.one('applications', app_id)
    with service.repository.transaction(write=True) as records:
        for i in range(8):
            job = records.queue(app_id, 'admin', 'build', {'private':'secret-marker'}, 'build-'+str(i))
            job.update(status='succeeded', result={'releaseId':'rel', 'private':'secret-marker'})
            records.save(jobs, job['id'], job, status='succeeded')
        records.add(releases, 'rel', {'id':'rel','commitSha':'a'*40,'manifest':{'private':'secret-marker'}}, application=app_id)
        state=records.environment(env_id)
        state.update(active={'releaseId':'rel','instances':[{'component':'api','private':'secret-marker'}]},configuration={'private':'secret-marker'})
        records.save_environment(state)
    response=client.get('/api/v1/deployments')
    assert response.status_code==200,response.text
    result=response.json();summary=result['deliveries'][app_id]
    assert len(summary['operations'])==1
    assert summary['releases']==[{'id':'rel','commitSha':'a'*40}]
    assert 'secret-marker' not in json.dumps(result)
    actor=Principal('viewer',False,(('project',app.projectId,('application.read',)),))
    assert service.overview(actor)['applications'][0].id==app_id
    assert service.overview(Principal('revoked',False))['applications']==[]
    statements=[]
    def capture(c,cursor,sql,params,context,many):
        if sql.startswith('SELECT'):statements.append(sql)
    event.listen(service.repository.engine,'before_cursor_execute',capture)
    try:service.overview(actor)
    finally:event.remove(service.repository.engine,'before_cursor_execute',capture)
    assert len(statements)<=6,statements


def add_application(client, project_id, name):
    response = client.post('/api/v1/projects/'+project_id+'/applications', json={
        'name':name, 'repository':{'provider':'github','url':'https://github.com/example/'+name},
        'environments':['prod']})
    assert response.status_code == 201, response.text
    app = response.json()
    env = client.get('/api/v1/applications/'+app['id']+'/environments').json()[0]
    return app, env


def seed_active(service, app_id, env_id, ident, instances):
    with service.repository.transaction(write=True) as records:
        records.add(releases, ident, {'id':ident,'commitSha':'b'*40,
            'manifest':{'private':'must-not-leak'}}, application=app_id)
        state = records.environment(env_id)
        state.update(active={'releaseId':ident, 'deploymentId':'deployment-'+ident, 'instances':instances},
            configuration={'private':'must-not-leak'})
        records.save_environment(state)


def test_overview_filtered_application_and_host_preserve_scope_and_public_instance_fields(api):
    from fastapi.testclient import TestClient
    from platform_backend.common.errors import DomainError
    import pytest
    client, service, _, _, path, env_path = api
    app_id, env_id = path.rsplit('/',1)[1], env_path.rsplit('/',1)[1]
    app = service.catalog.one('applications', app_id)
    other_project = client.post('/api/v1/projects', json={'name':'Hidden project'}).json()
    other, other_env = add_application(client, other_project['id'], 'hidden-app')
    quota = {'cpuCores':1,'memoryMiB':256,'diskMiB':1024}
    public = dict(id='instance-a', component='frontend', serviceId='service-a', vpsId='vps-a',
        ip='10.1.0.1', port=8081, resources=quota)
    seed_active(service, app_id, env_id, 'release-a', [
        {**public,'private':'must-not-leak','image':{'reference':'must-not-leak'}},
        {**public,'id':'instance-b','vpsId':'vps-b','ip':'10.1.0.2'}])
    seed_active(service, other['id'], other_env['id'], 'release-hidden', [{**public,'id':'hidden-instance'}])
    actor = Principal('application-reader',False,(('project',app.projectId,('application.read',)),))
    result = service.overview(actor, application_id=app_id, vps_id='vps-a')
    assert [a.id for a in result['applications']] == [app_id]
    assert [e.id for e in result['environments']] == [env_id]
    assert result['projects'] == [], 'application.read alone must not disclose project names'
    assert set(result['deliveries']) == {app_id}
    active = result['deliveries'][app_id]['environments'][0]['active']
    assert active['instances'] == [public]
    assert active['deploymentId'] == 'deployment-release-a'
    assert 'must-not-leak' not in json.dumps(result, default=lambda v:v.model_dump(mode='json'))
    assert service.overview(actor, vps_id='unknown-host')['applications'] == []
    with pytest.raises(DomainError) as error:
        service.overview(actor, application_id=other['id'])
    assert error.value.code == 'forbidden'
    with pytest.raises(DomainError) as error:
        service.overview(Principal('admin',True), project_id=other_project['id'], application_id=app_id)
    assert error.value.code == 'not_found'
    with TestClient(client.app) as anonymous:
        assert anonymous.get('/api/v1/deployments').status_code == 401


def test_application_overview_does_not_decode_unrelated_environments_and_budget_is_six(api, monkeypatch):
    from platform_backend.modules.projects.models import Environment
    client, service, _, _, path, env_path = api
    app_id, env_id = path.rsplit('/',1)[1], env_path.rsplit('/',1)[1]
    app = service.catalog.one('applications', app_id)
    add_application(client, app.projectId, 'unrelated-app')
    seen = []
    original = Environment.model_validate_json
    def parse(cls, raw, *args, **kwargs):
        result = original(raw, *args, **kwargs)
        seen.append(result.id)
        return result
    monkeypatch.setattr(Environment, 'model_validate_json', classmethod(parse))
    actor = Principal('viewer',False,(('project',app.projectId,('application.read','project.read')),))
    statements=[]
    def capture(c,cursor,sql,params,context,many):
        if sql.startswith('SELECT'):statements.append(sql)
    event.listen(service.repository.engine,'before_cursor_execute',capture)
    try:
        result = service.overview(actor, project_id=app.projectId, application_id=app_id)
    finally:
        event.remove(service.repository.engine,'before_cursor_execute',capture)
    assert [a.id for a in result['applications']] == [app_id]
    assert seen == [env_id], 'Application filtering must happen before environment decoding'
    assert len(statements) <= 6, statements
    assert result['projects'] == [{'id':app.projectId,'name':'Delivery'}]
