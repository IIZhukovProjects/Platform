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
    assert len(statements)<=5,statements
