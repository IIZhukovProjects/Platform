from types import SimpleNamespace

from platform_backend.modules.delivery.repository import jobs
from platform_backend.modules.delivery.worker import DeliveryWorker
from .test_delivery import api
from platform_backend.modules.identity.permissions import Principal, PERMISSIONS
from platform_backend.modules.delivery.undeploy import enqueue, resume
from platform_backend.common.errors import DomainError
import pytest


def active_environment(api):
    client, service, worker, runner, path, env = api
    app_id, env_id = path.rsplit('/', 1)[1], env.rsplit('/', 1)[1]
    active = {
        'releaseId': 'release_original', 'deploymentId': 'deploy_original',
        'gateway': {'vpsId': 'one', 'ip': '10.77.0.1', 'port': 18080},
        'instances': [{'id': 'di_original', 'component': 'frontend', 'serviceId': 'svc_test',
                       'vpsId': 'one', 'ip': '10.77.0.1', 'port': 19000, 'releaseId': 'release_original',
                       'image': {'reference': 'registry.invalid/app@sha256:' + 'a'*64, 'architecture': 'amd64'}}],
    }
    with service.repository.transaction(write=True) as records:
        operation = records.queue(app_id, 'service:control', 'deploy', {}, 'original', env_id)
        records.connection.execute(jobs.delete().where(jobs.c.id == operation['id']))
        records.add(jobs, 'deploy_original', dict(operation, id='deploy_original', status='succeeded'),
                    application=app_id, environment=env_id, status='succeeded', created=operation['createdAt'])
        state = records.environment(env_id)
        records.save_environment(dict(state, active=active, revision=1))
    return app_id, env_id, active


class Routes:
    gateway_id = staticmethod(lambda env: 'gateway_test')

    def __init__(self):
        self.removed = []

    def removal_pools(self, app, env):
        return ['edge_test']

    def remove_public(self, app, env, check, *, pool_ids=()):
        check()
        assert pool_ids == ['edge_test']
        self.removed.append((app.id, env.id))

    def dns(self, operation, env, gateway, check, suffix):
        assert gateway is None
        check()


class Agents:
    def __init__(self):
        self.stopped = []
        self.fail = False

    def call(self, operation, ident, host, action, payload, check, **kwargs):
        check()
        assert action == 'stop'
        if self.fail:
            self.fail = False
            raise RuntimeError('transient stop failure')
        self.stopped.append(ident)

    def observe(self, host, identities):
        return {ident: SimpleNamespace(running=False, containerId=None) for ident in identities}


def worker_for(service):
    agents, routes, revoked = Agents(), Routes(), []
    service.dependencies.revoke = lambda app, steps: revoked.append(app)
    rollout = SimpleNamespace(delivery=service, agents=agents, routes=routes)
    worker = DeliveryWorker(service, None, None, rollout)
    return worker, agents, routes, revoked


def test_undeploy_fences_revision_idempotency_and_retains_data(api):
    client, service, *_rest, path, env = api
    capability = client.get('/api/v1/application-workflow-capabilities')
    assert capability.status_code == 200 and capability.json()['undeployment']['adminOnly'] is True
    app_id, env_id, active = active_environment(api)
    worker, agents, routes, revoked = worker_for(service)
    endpoint = env + '/undeployments'
    body = {'expectedRevision': 1, 'deploymentId': active['deploymentId']}
    assert client.post(endpoint, json=dict(body, expectedRevision=0), headers={'Idempotency-Key': 'stale'}).status_code == 412
    assert client.post(endpoint, json=dict(body, deploymentId='deploy_wrong'), headers={'Idempotency-Key': 'wrong'}).status_code == 412
    accepted = client.post(endpoint, json=body, headers={'Idempotency-Key': 'remove-one'})
    assert accepted.status_code == 202, accepted.text
    identity = accepted.json()['id']
    assert client.post(endpoint, json=body, headers={'Idempotency-Key': 'remove-one'}).json()['id'] == identity
    assert client.post(endpoint, json=body, headers={'Idempotency-Key': 'different'}).status_code == 409
    assert client.post(endpoint, json=dict(body, deploymentId='other'), headers={'Idempotency-Key': 'remove-one'}).status_code == 409
    assert worker.tick()
    result = client.get(path + '/delivery/operations/' + identity).json()
    assert result['status'] == 'succeeded', result
    assert result['result']['dataRetained'] is True
    state = client.get(path + '/delivery').json()['environments'][0]
    assert state['active'] is None and state['revision'] == 2 and state['operationId'] is None
    assert routes.removed == [(app_id, env_id)]
    assert agents.stopped == ['di_original', 'gateway_test'] and revoked == [app_id]


def test_undeploy_failure_requires_resume_same_operation(api):
    client, service, *_rest, path, env = api
    _app, _env, active = active_environment(api)
    worker, agents, routes, revoked = worker_for(service)
    agents.fail = True
    result = client.post(env + '/undeployments', json={'expectedRevision': 1, 'deploymentId': active['deploymentId']},
                         headers={'Idempotency-Key': 'remove-fail'})
    identity = result.json()['id']
    assert worker.tick()
    current = client.get(path + '/delivery/operations/' + identity).json()
    assert current['status'] == 'needs_attention'
    assert client.get(path + '/delivery').json()['environments'][0]['active'] == active
    resumed = client.post(path + '/undeployments/' + identity + '/resume')
    assert resumed.status_code == 202 and resumed.json()['id'] == identity
    assert worker.tick()
    assert client.get(path + '/delivery/operations/' + identity).json()['status'] == 'succeeded'
    assert client.get(path + '/delivery').json()['environments'][0]['active'] is None


def test_undeploy_is_admin_only_even_with_all_delegated_permissions(api, monkeypatch):
    client, service, *_rest, path, env = api
    app_id, env_id, active = active_environment(api)
    delegated = Principal('non-admin', False, grants=(('platform', None, tuple(PERMISSIONS)),))
    with pytest.raises(DomainError, match='administrator'):
        enqueue(service, delegated, app_id, env_id, 1, active['deploymentId'], 'forbidden')
    with pytest.raises(DomainError, match='administrator'):
        resume(service, delegated, app_id, 'anything')
    assert service.listing(delegated, app_id)['canUndeploy'] is False
    assert client.get(path + '/delivery').json()['canUndeploy'] is True
    monkeypatch.setattr(client.app.state.identity.sessions, 'authenticate', lambda cookie: delegated)
    headers = {'Authorization': '', 'Idempotency-Key': 'http-forbidden'}
    denied = client.post(env + '/undeployments', json={'expectedRevision': 1, 'deploymentId': active['deploymentId']}, headers=headers)
    assert denied.status_code == 403 and 'administrator' in denied.json()['error']['message']
