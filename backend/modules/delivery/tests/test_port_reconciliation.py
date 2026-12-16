"""Port drift is repaired through normal leased, authorized delivery operations."""
from types import SimpleNamespace

import pytest

from platform_backend.modules.delivery.contracts import ActiveEnvironment, Endpoint, Gateway, RuntimeObservation
from platform_backend.modules.delivery.reconciliation import PortReconciler
from platform_backend.modules.delivery.repository import jobs
from platform_backend.modules.delivery.worker import DeliveryWorker
from platform_backend.modules.identity.permissions import Principal
from .test_delivery import api, manifest

IDENTITY = 'di_' + 'a' * 32
GATEWAY = 'delivery_' + 'b' * 32


class Agents:
    def __init__(self):
        self.ports = {IDENTITY: 33001, GATEWAY: 33002}
        self.conflict = False
        self.fail_ready = False
        self.repairs = []

    def observe(self, host, ids):
        return {ident: RuntimeObservation(id=ident, containerId='c' * 64,
                running=not (self.conflict and ident == IDENTITY),
                portConflict=self.conflict and ident == IDENTITY, ip='10.77.0.4',
                ports=[{'containerPort': 8080, 'port': self.ports[ident]}]) for ident in ids}

    def ready(self, url, check):
        check()
        if self.fail_ready:
            raise RuntimeError('readiness failure')

    def call(self, operation, identity, host, action, payload, check):
        check()
        self.repairs.append((identity, action, payload))
        self.conflict = False
        self.ports[identity] = 33003
        return {'ip': '10.77.0.4', 'port': 33003}


class Routes:
    def __init__(self, agents):
        self.agents = agents
        self.private, self.public = [], []
        self.fail_public = False
        self.public_port = 33001

    @staticmethod
    def gateway_id(env):
        return GATEWAY

    def gateway(self, operation, env, host, endpoints, check, suffix):
        check()
        self.private.append([e.port for e in endpoints])
        return Gateway(vpsId=host, ip='10.77.0.4', port=self.agents.ports[GATEWAY])

    def reconcile_public(self, env, endpoints, check, *, apply=True):
        endpoints = list(endpoints)
        if not apply:
            return self.public_port != endpoints[0].port
        check()
        if self.fail_public:
            raise RuntimeError('public ingress unavailable')
        self.public.append([e.port for e in endpoints])
        self.public_port = endpoints[0].port
        return True


@pytest.fixture
def setup(api):
    client, delivery, worker, runner, app, env = api
    client.post(app + '/builds', headers={'Idempotency-Key': 'first-build'})
    worker.tick()
    release = client.get(app + '/delivery').json()['releases'][0]
    service = client.get(app + '/services').json()[0]
    active = ActiveEnvironment(releaseId=release['id'], deploymentId='original-deployment',
            instances=[Endpoint(id=IDENTITY, component='frontend', serviceId=service['id'],
                vpsId='one', ip='10.77.0.4', port=33001, containerPort=8080,
                releaseId=release['id'], image=manifest().components['frontend'].image)],
            gateway=Gateway(vpsId='one', ip='10.77.0.4', port=33002))
    with delivery.repository.transaction(write=True) as records:
        state = records.environment(env.rsplit('/', 1)[-1])
        state.update(active=active.model_dump(), revision=3)
        records.save_environment(state)
    agents = Agents()
    routes = Routes(agents)
    reconciler = PortReconciler(delivery, agents, routes)
    run = DeliveryWorker(delivery, worker.identity, None, None, reconciler)
    return client, delivery, app, env, agents, routes, reconciler, run


def state(delivery, env):
    with delivery.repository.transaction() as records:
        return records.environment(env.rsplit('/', 1)[-1])


def test_no_change_does_not_queue_operations_or_write_state(setup):
    _, delivery, _, env, _, routes, reconciler, worker = setup
    reconciler.schedule()
    assert not worker.tick()
    assert state(delivery, env)['revision'] == 3
    assert not routes.private and not routes.public


@pytest.mark.parametrize('gateway_change', [False, True])
def test_drift_updates_private_public_and_active_ports_without_new_release(setup, gateway_change):
    _, delivery, _, env, agents, routes, reconciler, worker = setup
    agents.ports[GATEWAY if gateway_change else IDENTITY] = 34000
    before = state(delivery, env)['active']
    reconciler.schedule()
    queued = state(delivery, env)['operationId']
    assert queued
    reconciler.schedule()
    assert state(delivery, env)['operationId'] == queued
    assert worker.tick()
    after = state(delivery, env)
    assert after['revision'] == 4 and after['operationId'] is None
    assert after['active']['releaseId'] == before['releaseId']
    assert after['active']['deploymentId'] == before['deploymentId']
    if gateway_change:
        assert after['active']['gateway']['port'] == 34000
    else:
        assert after['active']['instances'][0]['port'] == 34000
        assert routes.private[-1] == routes.public[-1] == [34000]
    reconciler.schedule()
    assert not worker.tick()


def test_port_conflict_is_recovered_by_the_agent_then_routed(setup):
    _, delivery, _, env, agents, routes, reconciler, worker = setup
    agents.conflict = True
    reconciler.schedule()
    assert worker.tick()
    assert agents.repairs[0][1] == 'repair'
    assert state(delivery, env)['active']['instances'][0]['port'] == 33003
    assert routes.public == [[33003]]


@pytest.mark.parametrize('failure', ['readiness', 'public'])
def test_failure_keeps_last_committed_state_and_retries_from_observation(setup, failure):
    _, delivery, _, env, agents, routes, reconciler, worker = setup
    agents.ports[IDENTITY] = 34000
    agents.fail_ready = failure == 'readiness'
    agents.conflict = failure == 'readiness'
    routes.fail_public = failure == 'public'
    reconciler.schedule()
    assert worker.tick()
    after = state(delivery, env)
    assert after['active']['instances'][0]['port'] == 33001
    assert after['revision'] == 3 and after['operationId'] is None


def test_api_idempotency_and_environment_serialization(setup):
    client, delivery, app, env, _, _, _, worker = setup
    headers = {'Idempotency-Key': 'manual-reconcile'}
    first = client.post(env + '/reconciliation', headers=headers)
    assert first.status_code == 202, first.text
    assert first.json()['kind'] == 'reconcile'
    assert client.post(env + '/reconciliation', headers=headers).json()['id'] == first.json()['id']
    assert client.post(env + '/reconciliation', headers={'Idempotency-Key': 'other'}).status_code == 409
    assert worker.tick()


def test_stale_observation_does_not_queue_over_new_state(setup):
    _, delivery, app, env, _, _, _, _ = setup
    assert delivery.reconcile(Principal('service:control', True), app.rsplit('/', 1)[-1],
                              env.rsplit('/', 1)[-1], 'stale', expected_revision=2) is None
    assert state(delivery, env)['operationId'] is None


def test_missing_or_unavailable_workload_does_not_replace_routes(setup, monkeypatch):
    _, delivery, _, env, agents, routes, reconciler, worker = setup
    monkeypatch.setattr(agents, 'observe', lambda *args: {})
    reconciler.schedule()
    assert state(delivery, env)['operationId'] is None
    assert not worker.tick()
    assert not routes.private and not routes.public


def test_expired_reconciliation_releases_environment_without_rolling_back_routes(setup):
    import time
    from sqlalchemy import update
    client, delivery, _, env, _, _, _, worker = setup
    operation = client.post(env + '/reconciliation', headers={'Idempotency-Key': 'expired'}).json()
    claimed = delivery.repository.claim('expired-owner', {'reconcile'})
    assert claimed['id'] == operation['id']
    with delivery.repository.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.id == operation['id']).values(lease=time.time() - 1))
    assert not worker.tick()
    current = state(delivery, env)
    assert current['operationId'] is None and not current['needsAttention']
    assert current['active']['deploymentId'] == 'original-deployment'


def test_reconciliation_requires_application_deploy_permission(setup):
    from platform_backend.common.errors import DomainError
    _, delivery, app, env, _, _, _, _ = setup
    with pytest.raises(DomainError):
        delivery.reconcile(Principal('read-only-user', False), app.rsplit('/', 1)[-1],
                           env.rsplit('/', 1)[-1], 'not-authorized')
    assert state(delivery, env)['operationId'] is None


def test_public_port_repair_preserves_manual_routes_weights_and_states():
    from platform_backend.infrastructure.delivery.routes import Routes as RealRoutes
    from platform_backend.modules.traffic.models import PoolSpec, ProxyPool
    from copy import deepcopy
    backend = {'id': 'delivery_' + 'a' * 32, 'projectId': 'project', 'applicationId': 'app',
               'environmentId': 'environment', 'serviceId': 'service',
               'replicas': [{'id': IDENTITY, 'vpsId': 'one', 'port': 33001, 'weight': 3, 'state': 'draining'}]}
    manual = deepcopy(backend)
    manual['id'] = 'manual'
    spec = PoolSpec(name='pool', acmeEmail='admin@example.com', nodes=[{'vpsId': 'one', 'bindAddress': '203.0.113.8'}], backends=[backend, manual])
    pool = ProxyPool(id='edge_' + 'c' * 32, revision=2, spec=spec)
    traffic = SimpleNamespace(repository=SimpleNamespace(all=lambda: [pool], deployments=lambda _: []))
    routes = RealRoutes(None, traffic, None)
    applied = []
    routes.apply_public = lambda old, new, check: applied.append(new)
    endpoint = SimpleNamespace(id=IDENTITY, serviceId='service', vpsId='one', port=34000)
    assert routes.reconcile_public(SimpleNamespace(id='environment'), [endpoint], lambda: None, apply=False)
    assert not applied
    routes.reconcile_public(SimpleNamespace(id='environment'), [endpoint], lambda: None)
    assert applied[0].backends[0].replicas[0].port == 34000
    assert applied[0].backends[0].replicas[0].weight == 3
    assert applied[0].backends[0].replicas[0].state == 'draining'
    assert applied[0].backends[1].replicas[0].port == 33001
    assert pool.spec.backends[0].replicas[0].port == 33001


def test_changed_gateway_durably_requests_client_refresh_even_when_capacity_is_unavailable(setup):
    client, delivery, app, env, agents, routes, reconciler, worker = setup
    with delivery.repository.transaction(write=True) as records:
        current = records.environment(env.rsplit('/', 1)[-1])
        from platform_backend.modules.delivery.repository import releases
        release = records.one(releases, current['active']['releaseId'])
        release['manifest']['components']['frontend']['clients'] = {'self': 'frontend'}
        records.save(releases, release['id'], release)
    agents.ports[GATEWAY] = 34000
    reconciler.schedule()
    assert worker.tick()
    current = state(delivery, env)
    assert current['active']['gateway']['port'] == 34000
    assert current['clientsNeedRefresh']
    assert current['operationId'] is None
    assert current['active']['deploymentId'] == 'original-deployment'


def test_normal_rollout_activation_clears_durable_client_refresh_marker(setup):
    from platform_backend.modules.delivery.worker import OperationContext
    client, delivery, _, env, _, _, _, _ = setup
    response = client.post(env + '/reconciliation', headers={'Idempotency-Key': 'refresh'})
    operation = delivery.repository.claim('test-owner', {'reconcile'})
    assert response.json()['id'] == operation['id']
    with delivery.repository.transaction(write=True) as records:
        current = records.environment(env.rsplit('/', 1)[-1])
        current['clientsNeedRefresh'] = True
        records.save_environment(current)
    context = OperationContext(delivery, operation, 'test-owner')
    active = ActiveEnvironment.model_validate(state(delivery, env)['active'])
    context.activate(active.model_copy(update={'deploymentId': operation['id']}))
    assert state(delivery, env)['clientsNeedRefresh'] is False


@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_gateway_change_uses_quota_aware_plan_and_same_release_rollout(setup, mode):
    from platform_backend.modules.delivery.repository import releases, plans
    client, delivery, app, env, agents, routes, reconciler, worker = setup
    response = client.put(env + '/delivery-configuration', json={
        'expectedRevision': 0, 'configuration': ({'hosts': ['one', 'two']} if mode == 'manual' else {})})
    assert response.status_code == 200, response.text
    if mode == 'auto':
        delivery.dependencies.resolve_hosts = lambda actor, app, config, connection, frozen=None: (
            config.model_copy(update={'hosts': frozen if frozen is not None else ['one', 'two']}), [])
    with delivery.repository.transaction(write=True) as records:
        current = records.environment(env.rsplit('/', 1)[-1])
        release = records.one(releases, current['active']['releaseId'])
        release['manifest']['components']['frontend']['clients'] = {'self': 'frontend'}
        records.save(releases, release['id'], release)
    class Rollout:
        calls = 0
        def execute(self, actor, context):
            self.calls += 1
            with delivery.repository.transaction() as records:
                plan = records.one(plans, context.operation['request']['planId'])
                current = records.environment(env.rsplit('/', 1)[-1])
            assert plan['releaseId'] == release['id']
            assert plan['placementMode'] == mode
            assert plan['autoHosts'] == (['one', 'two'] if mode == 'auto' else None)
            assert plan['previous']['gateway']['port'] == 34000
            assert plan['reservations'] and current['pendingReservations']
            active = ActiveEnvironment.model_validate(current['active']).model_copy(update={'deploymentId': context.operation['id']})
            context.activate(active)
            return active.model_dump()
    reconciler.rollout = Rollout()
    agents.ports[GATEWAY] = 34000
    reconciler.schedule()
    assert worker.tick()
    current = state(delivery, env)
    assert current['clientsNeedRefresh'] is False
    assert current['active']['releaseId'] == release['id']
    assert reconciler.rollout.calls == 1


def test_existing_unhealthy_container_does_not_block_port_correction(setup):
    _, delivery, _, env, agents, routes, reconciler, worker = setup
    agents.ports[IDENTITY] = 34000
    agents.fail_ready = True
    reconciler.schedule()
    assert worker.tick()
    assert state(delivery, env)['active']['instances'][0]['port'] == 34000
    assert routes.public == [[34000]]


def test_failed_maintenance_backs_off_without_queuing_operations_every_poll(setup):
    _, delivery, _, env, agents, routes, reconciler, worker = setup
    agents.ports[IDENTITY] = 34000
    routes.fail_public = True
    reconciler.schedule()
    assert worker.tick()
    current = state(delivery, env)
    assert current['reconcileRetryAfter'] > __import__('time').time()
    reconciler.schedule()
    assert state(delivery, env)['operationId'] is None
    assert not worker.tick()


def test_failed_public_ack_is_retried_even_if_desired_ports_already_match():
    from platform_backend.infrastructure.delivery.routes import Routes as RealRoutes
    from platform_backend.modules.traffic.models import PoolSpec, ProxyPool
    backend = {'id': 'delivery_' + 'a' * 32, 'projectId': 'project', 'applicationId': 'app',
               'environmentId': 'environment', 'serviceId': 'service',
               'replicas': [{'id': IDENTITY, 'vpsId': 'one', 'port': 34000}]}
    spec = PoolSpec(name='pool', acmeEmail='admin@example.com',
                    nodes=[{'vpsId': 'one', 'bindAddress': '203.0.113.8'}], backends=[backend])
    pool = ProxyPool(id='edge_' + 'c' * 32, revision=2, spec=spec)
    retried, applied = [], []
    traffic = SimpleNamespace(repository=SimpleNamespace(all=lambda: [pool],
                deployments=lambda _: [SimpleNamespace(enabled=True, status='failed', appliedRevision=1)]),
                reconcile=lambda actor, identity: retried.append(identity))
    routes = RealRoutes(None, traffic, None)
    routes.apply_public = lambda old, new, check: applied.append(new)
    endpoint = SimpleNamespace(id=IDENTITY, serviceId='service', vpsId='one', port=34000)
    assert routes.reconcile_public(SimpleNamespace(id='environment'), [endpoint], lambda: None, apply=False)
    assert not retried
    assert routes.reconcile_public(SimpleNamespace(id='environment'), [endpoint], lambda: None)
    assert retried == [pool.id] and applied == [spec]


def test_unchanged_public_ports_still_wait_for_pending_node_acknowledgement():
    from platform_backend.infrastructure.delivery.routes import Routes as RealRoutes
    from platform_backend.modules.traffic.models import PoolSpec, ProxyPool
    backend = {'id': 'delivery_' + 'a' * 32, 'projectId': 'project', 'applicationId': 'app',
               'environmentId': 'environment', 'serviceId': 'service',
               'replicas': [{'id': IDENTITY, 'vpsId': 'one', 'port': 34000}]}
    spec = PoolSpec(name='pool', acmeEmail='admin@example.com',
                    nodes=[{'vpsId': 'one', 'bindAddress': '203.0.113.8'}], backends=[backend])
    pool = ProxyPool(id='edge_' + 'c' * 32, revision=2, spec=spec)
    traffic = SimpleNamespace(repository=SimpleNamespace(all=lambda: [pool],
                deployments=lambda _: [SimpleNamespace(enabled=True, status='queued', appliedRevision=1)]))
    routes = RealRoutes(None, traffic, None)
    applied = []
    routes.apply_public = lambda old, new, check: applied.append(new)
    endpoint = SimpleNamespace(id=IDENTITY, serviceId='service', vpsId='one', port=34000)
    assert not routes.reconcile_public(SimpleNamespace(id='environment'), [endpoint], lambda: None, apply=False)
    assert not applied
    routes.reconcile_public(SimpleNamespace(id='environment'), [endpoint], lambda: None)
    assert applied == [spec]
