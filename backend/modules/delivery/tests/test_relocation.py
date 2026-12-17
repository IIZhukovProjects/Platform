"""Explicit relocation preserves code and bindings while rolling safe replicas."""

import time
from types import SimpleNamespace

import pytest

from platform_backend.common.errors import DomainError
from platform_backend.modules.delivery.contracts import ActiveEnvironment, Endpoint, Gateway, RuntimeObservation
from platform_backend.modules.delivery.planning import Capacity
from platform_backend.modules.delivery.repository import jobs, releases
from platform_backend.modules.delivery.rollout import Rollout
from platform_backend.modules.delivery.worker import DeliveryWorker
from platform_backend.modules.identity.permissions import Principal

from .test_delivery import api, Dependencies


class Targets(Dependencies):
    free = 2**30
    denied = False
    container_id = 'c' * 64
    safe = True

    def relocation_proofs(self, endpoints):
        return {e.id: RuntimeObservation(id=e.id, containerId=self.container_id, running=True,
            ip=e.ip, ports=[dict(containerPort=e.containerPort, port=e.port)], relocation=dict(safe=self.safe,
                reasons=[] if self.safe else ['volumes'], imageId='sha256:' + 'b' * 64, imageReference=e.image.reference))
                for e in endpoints}

    def inspect(self, actor, app, env, manifest, declared, config, services, **kwargs):
        return self.capacities(config.hosts), self.epoch

    def capacities(self, hosts):
        return [Capacity(h, 'dc-' + h, 'amd64', 2, self.free, 2**30,
            observed_at=time.time(), observed_free=(2, self.free, 2**30)) for h in hosts]

    def relocation_guard(self, app, env, hosts, connection):
        if self.denied:
            raise DomainError('conflict', 'Protected destination')
        return dict(versions=self.epoch, capacity=self.capacities(hosts), hosts=[])

    def relocation_observations(self, hosts, connection):
        return {h: dict(observedAt=time.time(), free=dict(cpu=2, memory=self.free, disk=2**30)) for h in hosts}

    def environment(self, *args, **kwargs):
        assert kwargs.get('provision') is False
        return {'UNCHANGED_BINDING': 'qa-value'}, {}

    def revoke(self, *args):
        pass


@pytest.fixture
def moving(api, monkeypatch):
    client, delivery, builder, runner, app, env = api
    monkeypatch.setattr('platform_backend.modules.delivery.rollout.time.sleep', lambda _: None)
    build = client.post(app + '/builds', headers={'Idempotency-Key': 'build'}).json()
    assert builder.tick()
    release = client.get(app + '/delivery').json()['releases'][0]
    config = dict(hosts=['one'], resources={'postgres/main': 'existing-db'},
        secrets={'frontend/API_TOKEN': 'existing-secret'}, observabilityZoneId=None)
    assert client.put(env + '/delivery-configuration', json=dict(expectedRevision=0, configuration=config)).status_code == 200
    service_id = client.get(app + '/services').json()[0]['id']
    with delivery.repository.transaction(write=True) as records:
        spec = release['manifest']
        spec['environments']['test']['workloads']['frontend'].update(
            instances=1, placement=dict(machines=1, datacenters=1))
        spec['components']['frontend']['initialize'] = dict(command=['should-never-run'])
        spec['components']['frontend']['resources'] = {'postgres': dict(resource='main', access='read-write',
            environment=[], migrations=dict(command=['should-never-migrate'], directory='migrations', access='schema-owner'))}
        release['manifest'] = spec
        records.save(releases, release['id'], release)
        image = spec['components']['frontend']['image']
        active = ActiveEnvironment(releaseId=release['id'], deploymentId=build['id'],
            configurationRevision=1,
            instances=[Endpoint(id='old-instance', component='frontend', serviceId=service_id, vpsId='one',
                ip='10.77.0.4', port=31000, containerPort=8080, releaseId=release['id'], image=image)],
            gateway=Gateway(vpsId='one', ip='10.77.0.4', port=32000))
        state = records.environment(env.rsplit('/', 1)[-1])
        state.update(active=active.model_dump(), revision=4)
        records.save_environment(state)
    events = []

    class Agents:
        fail_ready = False

        def verify(self, *args, **kwargs):
            events.append(('verify',))

        def docker_payload(self, component, environment, resources):
            assert environment['UNCHANGED_BINDING'] == 'qa-value'
            return dict(image=component.image.reference, env=environment)

        def call(self, operation, identity, host, action, payload, check, **kwargs):
            check()
            if identity == 'old-instance' and payload.get('expectedContainerId') != delivery.dependencies.container_id:
                raise DomainError('conflict', 'Source identity changed')
            events.append((action, identity, host, payload))
            return dict(ip='10.77.0.5' if host == 'two' else '10.77.0.4', port=33000 if action == 'start' else 31000)

        def ready(self, url, check):
            check()
            events.append(('ready', url))
            if self.fail_ready and ':33000/' in url:
                raise RuntimeError('target not ready')

    agents = Agents()
    edge = SimpleNamespace(id='edge', spec=SimpleNamespace(model_dump=lambda: {'qa': True}))

    class Routes:
        traffic = SimpleNamespace(repository=SimpleNamespace(one=lambda _: edge))

        def client_urls(self, *args):
            return {}

        def gateway(self, operation, env, host, endpoints, check, suffix):
            check()
            events.append(('gateway', [(e.vpsId, e.port) for e in endpoints]))
            return active.gateway

        def roll_public(self, edge_id, env, endpoints, check):
            events.append(('public', [(e.vpsId, e.port) for e in endpoints]))

        def candidate(self, edge, app, env, config, declared, services, endpoints):
            return list(endpoints)

        def apply_public(self, edge, endpoints, check):
            events.append(('cutover', [(e.vpsId, e.port) for e in endpoints]))
            return edge

        def probe_public(self, *args):
            pass

        def restore_public(self, edge_id, env, spec, endpoints, check):
            events.append(('restore-public', [(e.vpsId, e.port) for e in endpoints]))

    delivery.dependencies = Targets()
    rollout = Rollout(delivery, agents, Routes())
    worker = DeliveryWorker(delivery, builder.identity, None, rollout)
    return SimpleNamespace(client=client, delivery=delivery, worker=worker, builder=builder, routes=rollout.routes,
        app=app, env=env, release=release, agents=agents, events=events, config=config, runner=runner)


def state(moving):
    with moving.delivery.repository.transaction() as records:
        return records.environment(moving.env.rsplit('/', 1)[-1])


def plan(m):
    response = m.client.post(m.env + '/relocation-plans', json=dict(hosts=['two'], expectedRevision=4))
    assert response.status_code == 201, response.text
    return response.json()


def execute(m, p, key='move'):
    return m.client.post(m.env + '/relocations', json=dict(planId=p['id']), headers={'Idempotency-Key': key})


def test_explicit_relocation_preserves_release_skips_commands_and_switches_after_health(moving):
    m = moving
    p = plan(m)
    assert p['kind'] == 'relocate' and p['releaseId'] == m.release['id']
    assert p['residualGatewayVpsId'] == 'one'
    assert p['candidates'][0]['failureDomain'] == 'dc-two'
    assert p['candidates'][0]['additionalReservation']['memory'] > 0
    assert state(m)['operationId'] is None
    response = execute(m, p)
    assert response.status_code == 202, response.text
    assert execute(m, p).json()['id'] == response.json()['id']
    assert state(m)['pendingReservations']['two']
    assert m.worker.tick()
    after = state(m)
    assert after['active']['releaseId'] == m.release['id']
    assert after['active']['instances'][0]['vpsId'] == 'two'
    assert after['active']['instances'][0]['port'] == 33000
    assert after['active']['gateway']['vpsId'] == 'one'
    assert after['configuration'] == {**m.config, 'hosts': ['two'], 'placementMode': 'manual', 'ingressPoolId': None, 'publicIpIngress': False}
    assert after['configurationRevision'] == 2 and not after['pendingReservations']
    assert m.runner.commits == ['a' * 40]
    operation = m.client.get(m.app + '/delivery/operations/' + response.json()['id']).json()
    assert operation['status'] == 'succeeded', operation
    assert not any(s['name'].startswith(('migrate/', 'initialize/')) for s in operation['steps'])
    names = [e[0] for e in m.events]
    assert names.index('ready') < names.index('gateway') < names.index('stop')
    assert not any(e[0] == 'command' for e in m.events)


def test_readiness_failure_keeps_source_running_and_configuration_unchanged(moving):
    m = moving
    before = state(m)
    m.agents.fail_ready = True
    assert execute(m, plan(m)).status_code == 202
    assert m.worker.tick()
    after = state(m)
    assert after['active'] == before['active'] and after['configuration'] == before['configuration']
    assert not after['operationId'] and not after['pendingReservations']
    assert not any(e[0] == 'stop' and e[1] == 'old-instance' for e in m.events)
    assert any(e[0] == 'stop' and e[1] != 'old-instance' for e in m.events)
    assert not any(e[0] in ('gateway', 'cutover', 'public') for e in m.events)


@pytest.mark.parametrize('change', ['capacity', 'policy', 'release', 'config', 'revision'])
def test_execute_refuses_changed_inputs_without_queue_or_side_effects(moving, change):
    m = moving
    p = plan(m)
    if change == 'capacity':
        m.delivery.dependencies.free = 0
    elif change == 'policy':
        m.delivery.dependencies.denied = True
    else:
        with m.delivery.repository.transaction(write=True) as records:
            current = records.environment(p['environmentId'])
            if change == 'release':
                current['active']['releaseId'] = 'another-release'
            elif change == 'config':
                current['configurationRevision'] += 1
            else:
                current['revision'] += 1
            records.save_environment(current)
    assert execute(m, p).status_code in (409, 412)
    assert not state(m)['operationId'] and not m.events


def test_plan_and_execute_require_deploy_permission_and_actor_ownership(moving):
    m = moving
    app_id, env_id = m.app.rsplit('/', 1)[-1], m.env.rsplit('/', 1)[-1]
    viewer = Principal('viewer', False)
    with pytest.raises(DomainError, match='Permission'):
        m.delivery.relocation_plan(viewer, app_id, env_id, ['two'], 4)
    p = plan(m)
    deployer = Principal('other', True)
    with pytest.raises(DomainError, match='another actor'):
        m.delivery.confirm(deployer, app_id, env_id, p['id'], 'key', kind='relocate')
    assert m.client.post(m.env + '/deployments', json=dict(planId=p['id']), headers={'Idempotency-Key': 'wrong-kind'}).status_code == 409


def test_overlap_stale_revision_duplicate_and_missing_safety_provider_fail(moving):
    m = moving
    for hosts, revision, expected in [(['one'], 4, 409), (['two'], 3, 412), (['two', 'two'], 4, 422)]:
        response = m.client.post(m.env + '/relocation-plans', json=dict(hosts=hosts, expectedRevision=revision))
        assert response.status_code == expected, response.text
    m.delivery.dependencies = Dependencies()
    assert m.client.post(m.env + '/relocation-plans', json=dict(hosts=['two'], expectedRevision=4)).status_code == 409


def test_source_proof_refuses_volumes_and_changed_container_before_queue(moving):
    m = moving
    m.delivery.dependencies.safe = False
    assert m.client.post(m.env + '/relocation-plans', json=dict(hosts=['two'], expectedRevision=4)).status_code == 409
    m.delivery.dependencies.safe = True
    p = plan(m)
    m.delivery.dependencies.container_id = 'd' * 64
    assert execute(m, p).status_code == 412
    assert not state(m)['operationId'] and not m.events


def test_missing_agent_capability_never_uses_legacy_observation_as_proof(moving):
    from platform_backend.infrastructure.delivery.agents import Agents
    endpoints = ActiveEnvironment.model_validate(state(moving)['active']).instances
    closed = []
    agents = object.__new__(Agents)
    client = SimpleNamespace(request=lambda *args: {'features': ['delivery-rolling-v1']},
        close=lambda: closed.append(True))
    agents.tasks = SimpleNamespace(client=lambda host: client)
    agents.observe = lambda *a, **kw: pytest.fail('A legacy observation is not a relocation proof')
    with pytest.raises(DomainError, match='Upgrade source agent'):
        agents.relocation_proofs(endpoints)
    assert closed == [True]


def test_guarded_retire_rechecks_new_feature_for_every_mutation(moving):
    from platform_backend.infrastructure.delivery.agents import Agents
    captured = []
    agents = object.__new__(Agents)
    agents.tasks = SimpleNamespace(call=lambda *a, **kw: captured.append(kw['feature']))
    operation = dict(id='operation', sequence=1)
    agents.call(operation, 'source', 'one', 'stop', dict(expectedContainerId='c' * 64, expectedImageId='sha256:' + 'b' * 64), lambda: None)
    assert captured == ['delivery-relocation-proof-v1']


def test_changed_desired_bindings_require_a_normal_deployment_before_move(moving):
    m = moving
    with m.delivery.repository.transaction(write=True) as records:
        current = records.environment(m.env.rsplit('/', 1)[-1])
        current['configurationRevision'] += 1
        records.save_environment(current)
    response = m.client.post(m.env + '/relocation-plans', json=dict(hosts=['two'], expectedRevision=4))
    assert response.status_code == 409 and 'bindings' in response.text


@pytest.mark.parametrize('refresh', [None, True])
def test_reconcile_or_restore_cannot_claim_unapplied_desired_bindings(moving, refresh):
    from platform_backend.modules.delivery.worker import OperationContext
    m = moving
    actor = Principal('service:control', True)
    app_id, env_id = m.app.rsplit('/', 1)[-1], m.env.rsplit('/', 1)[-1]
    with m.delivery.repository.transaction(write=True) as records:
        current = records.environment(env_id)
        previous = ActiveEnvironment.model_validate(current['active'])
        current['configurationRevision'] = 2
        current['configuration']['secrets']['frontend/API_TOKEN'] = 'unapplied-secret-reference'
        records.save_environment(current)
    m.delivery.reconcile(actor, app_id, env_id, 'port-only')
    operation = m.delivery.repository.claim('qa-owner', {'reconcile'})
    context = OperationContext(m.delivery, operation, 'qa-owner')
    context.activate(previous, clients_need_refresh=refresh)
    assert state(m)['active']['configurationRevision'] == 1
    context.finish('succeeded', result={})
    with pytest.raises(DomainError, match='Deploy changed bindings'):
        m.delivery.relocation_plan(actor, app_id, env_id, ['two'], state(m)['revision'])


def test_resource_replacement_with_same_logical_name_is_not_active_binding(moving):
    m = moving
    original = m.delivery.dependencies.inspect
    def different_resource(*args, **kwargs):
        capacity, _ = original(*args, **kwargs)
        return capacity, {'existing-data:frontend/postgres': ['different-resource', 1]}
    m.delivery.dependencies.inspect = different_resource
    response = m.client.post(m.env + '/relocation-plans', json=dict(hosts=['two'], expectedRevision=4))
    assert response.status_code == 409 and 'active deployment binding proof' in response.text


def test_source_runtime_rechecked_after_queue_before_any_mutation(moving):
    m = moving
    assert execute(m, plan(m)).status_code == 202
    m.delivery.dependencies.safe = False
    assert m.worker.tick()
    assert not m.events and state(m)['active']['instances'][0]['vpsId'] == 'one'


@pytest.mark.parametrize('changed', ['configuration', 'active', 'release'])
def test_preflight_fences_exact_inputs_even_without_revision_increment(moving, changed):
    m = moving
    original = m.delivery.dependencies.inspect

    def alter_after_inspection(*args, **kwargs):
        result = original(*args, **kwargs)
        with m.delivery.repository.transaction(write=True) as records:
            if changed == 'release':
                current = records.one(releases, m.release['id'])
                current['commitSha'] = 'f' * 40
                records.save(releases, current['id'], current)
            else:
                current = records.environment(m.env.rsplit('/', 1)[-1])
                if changed == 'configuration':
                    current['configuration']['resources']['postgres/main'] = 'different-binding'
                else:
                    current['active']['instances'][0]['port'] += 1
                records.save_environment(current)
        return result

    m.delivery.dependencies.inspect = alter_after_inspection
    response = m.client.post(m.env + '/relocation-plans', json=dict(hosts=['two'], expectedRevision=4))
    assert response.status_code == 412, response.text
    assert not state(m)['operationId'] and not m.events


def test_source_runtime_rechecked_again_before_retire(moving):
    m = moving
    original_ready = m.agents.ready

    def change_during_target_start(url, check):
        original_ready(url, check)
        m.delivery.dependencies.container_id = 'e' * 64

    m.agents.ready = change_during_target_start
    assert execute(m, plan(m)).status_code == 202
    assert m.worker.tick()
    assert not any(e[0] == 'stop' and e[1] == 'old-instance' for e in m.events)
    assert state(m)['active']['instances'][0]['vpsId'] == 'one'


def test_source_replaced_during_drain_is_never_stopped_or_restored(moving, monkeypatch):
    m = moving
    def replace_during_drain(seconds):
        assert seconds == 3
        m.delivery.dependencies.container_id = 'e' * 64
    monkeypatch.setattr('platform_backend.modules.delivery.rollout.time.sleep', replace_during_drain)
    assert execute(m, plan(m)).status_code == 202
    assert m.worker.tick()
    assert not any(e[0] in ('stop', 'restore') and e[1] == 'old-instance' for e in m.events)
    assert state(m)['needsAttention']


def test_plan_read_requires_application_scope_and_rejects_other_environment(moving):
    m = moving
    p = plan(m)
    response = m.client.get(m.env + '/relocation-plans/' + p['id'])
    assert response.status_code == 200 and response.json()['id'] == p['id']
    with pytest.raises(DomainError, match='Permission'):
        m.delivery.relocation_plan_detail(Principal('unrelated', False), p['applicationId'], p['environmentId'], p['id'])


def test_worker_rechecks_capacity_after_queue_before_any_agent_calls(moving):
    m = moving
    assert execute(m, plan(m)).status_code == 202
    m.delivery.dependencies.free = 0
    assert m.worker.tick()
    assert not m.events and state(m)['active']['instances'][0]['vpsId'] == 'one'
    assert not state(m)['pendingReservations']


def test_capacity_is_refreshed_inside_writer_after_external_inspection(moving):
    m = moving
    original = m.delivery.dependencies.inspect

    def consume_capacity_after_preflight(*args, **kwargs):
        result = original(*args, **kwargs)
        m.delivery.dependencies.free = 0
        return result

    m.delivery.dependencies.inspect = consume_capacity_after_preflight
    response = m.client.post(m.env + '/relocation-plans', json=dict(hosts=['two'], expectedRevision=4))
    assert response.status_code == 409, response.text
    assert not state(m)['operationId'] and not m.events


def test_public_cutover_failure_restores_source_routes_and_old_port(moving):
    m = moving
    with m.delivery.repository.transaction(write=True) as records:
        current = records.environment(m.env.rsplit('/', 1)[-1])
        current['configuration']['ingressPoolId'] = 'edge'
        records.save_environment(current)

    def fail(*args):
        raise RuntimeError('upstream cutover failed')

    m.routes.apply_public = fail
    assert execute(m, plan(m)).status_code == 202
    assert m.worker.tick()
    after = state(m)
    assert after['active']['releaseId'] == m.release['id']
    assert [(e['vpsId'], e['port']) for e in after['active']['instances']] == [('one', 31000)]
    assert after['configuration']['hosts'] == ['one']
    assert after['configurationRevision'] == 1
    assert ('restore-public', [('one', 31000)]) in m.events
    assert any(e[0] == 'restore' and e[1] == 'old-instance' for e in m.events)
    assert not after['needsAttention'] and not after['operationId']


@pytest.fixture
def safety(moving):
    import json
    from sqlalchemy import insert
    from platform_backend.infrastructure.delivery.dependencies import Dependencies as RealDependencies
    from platform_backend.modules.observability.monitoring_repository import monitoring
    from platform_backend.modules.observability.models import MonitoringConfiguration

    m = moving
    host = dict(id='two', status='ready', mesh_ip='10.77.0.5', public=json.dumps(dict(labels={'type': 'app', 'datacenter': 'dc'})),
        observation=json.dumps(dict(observedAt=time.time(), runtime=dict(dockerVersion='27'), architecture='amd64',
            cpu=dict(cores=2, usageRatio=.2), memory=dict(availableBytes=2**30, totalBytes=2**31),
            disk=dict(freeBytes=2**30, totalBytes=2**31))))
    deps = object.__new__(RealDependencies)
    deps.store = SimpleNamespace(host=lambda ident, **kw: host, network=lambda **kw: {'hub_host': {'id': 'two'}})
    app_id = m.app.rsplit('/', 1)[-1]
    app = m.delivery.catalog.one('applications', app_id)
    env = m.delivery.catalog.one('environments', m.env.rsplit('/', 1)[-1])
    with m.delivery.repository.transaction(write=True) as records:
        config = MonitoringConfiguration(zoneId='qa-zone', vpsId='two', platformApiVpsIds=['two'],
            platformProjectId='control-project', generation=1)
        records.connection.execute(insert(monitoring).values(zone_id='qa-zone', payload=config.model_dump_json(), credential='qa-unused'))
    return m, deps, host, app, env


def test_safety_allows_unrelated_app_on_explicit_app_network_cohost(safety):
    m, deps, host, app, env = safety
    with m.delivery.repository.transaction() as records:
        assert deps.relocation_guard(app, env, ['two'], records.connection)


@pytest.mark.parametrize('protection', ['vpn-host', 'unclassified-network-cohost', 'control-project', 'vpn-controller'])
def test_authoritative_safety_protection(safety, protection):
    import json
    from sqlalchemy import update
    from platform_backend.modules.network.egress_repository import Records as NetworkRecords
    from platform_backend.modules.network.egress_contracts import InternetConfiguration
    from platform_backend.modules.observability.monitoring_repository import monitoring

    m, deps, host, app, env = safety
    with m.delivery.repository.transaction(write=True) as records:
        if protection in ('vpn-host', 'unclassified-network-cohost'):
            public = json.loads(host['public'])
            public['labels']['type'] = 'vpn' if protection == 'vpn-host' else 'unknown'
            host['public'] = json.dumps(public)
        elif protection == 'control-project':
            raw = dict(zoneId='qa-zone', vpsId='two', platformProjectId=app.projectId, generation=1)
            records.connection.execute(update(monitoring).values(payload=json.dumps(raw)))
        else:
            config = InternetConfiguration(controller=dict(projectId=app.projectId, applicationId=app.id,
                environmentId=env.id, serviceId='controller-service', vpsId='one'))
            NetworkRecords(records.connection).save_config(1, config.model_dump(), new=True)
        with pytest.raises(DomainError, match='dedicated|VPN'):
            deps.relocation_guard(app, env, ['two'], records.connection)


@pytest.mark.parametrize('timestamp', [None, -1, True, float('nan'), float('inf'), 'yesterday', 0])
def test_invalid_and_stale_observations_fail_closed(safety, timestamp):
    import json
    m, deps, host, app, env = safety
    observed = json.loads(host['observation'])
    observed['observedAt'] = timestamp
    host['observation'] = json.dumps(observed)
    with m.delivery.repository.transaction() as records:
        with pytest.raises(DomainError):
            deps.relocation_observations(['two'], records.connection)


def test_real_postgres_single_checkout_plan_execute_and_rolling_worker(moving, tmp_path):
    import os
    import json
    from pathlib import Path
    from uuid import uuid4
    from cryptography.fernet import Fernet
    from sqlalchemy import create_engine, insert, select
    from platform_backend.infrastructure.database import metadata
    from platform_backend.infrastructure.encryption import create_cipher
    from platform_backend.infrastructure.delivery.dependencies import Dependencies as RealDependencies
    from platform_backend.modules.delivery.repository import DeliveryRepository
    from platform_backend.modules.projects.repository import ProjectRepository
    from platform_backend.modules.vps.repository import Store, hosts

    url = os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not url:
        pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for isolated PostgreSQL relocation checks')
    admin = create_engine(url)
    assert admin.url.host in ('localhost', '127.0.0.1') and not set(admin.url.query) - {'options'}
    schema = 'delivery_relocation_' + uuid4().hex
    with admin.begin() as c:
        assert c.dialect.server_version_info[0] == 17
        c.exec_driver_sql('CREATE SCHEMA ' + schema)
    engine = create_engine(admin.url.update_query_dict({'options': '-csearch_path=' + schema}),
        pool_size=1, max_overflow=0, pool_timeout=.05)
    m = moving
    original_repository, original_catalog, original_dependencies = m.delivery.repository, m.delivery.catalog, m.delivery.dependencies
    try:
        metadata.create_all(engine)
        # Only synthetic catalog/delivery fixture rows. Never identity, audit or secrets.
        assert original_repository.engine.dialect.name == 'sqlite'
        assert Path(original_repository.engine.url.database).resolve().is_relative_to(tmp_path.resolve())
        fixture_tables = ('catalog_projects', 'catalog_repositories', 'catalog_applications',
            'catalog_environments', 'catalog_services', 'delivery_snapshots', 'delivery_releases',
            'delivery_environments', 'delivery_jobs')
        with original_repository.engine.connect() as source, engine.begin() as target:
            for name in fixture_tables:
                table = metadata.tables[name]
                rows = [dict(row) for row in source.execute(select(table)).mappings()]
                if rows:
                    target.execute(insert(table), rows)
        store = object.__new__(Store)
        store.engine, store.state_dir = engine, tmp_path
        store.cipher = create_cipher(Fernet.generate_key())
        store.config = SimpleNamespace(public_url='https://qa.example.invalid')
        observed = dict(observedAt=time.time(), runtime=dict(dockerVersion='27'), architecture='amd64',
            cpu=dict(cores=2, usageRatio=.2), memory=dict(availableBytes=2**30, totalBytes=2**31),
            disk=dict(freeBytes=2**30, totalBytes=2**31))
        with engine.begin() as c:
            for ident, address in [('one', '10.77.0.4'), ('two', '10.77.0.5')]:
                c.execute(insert(hosts).values(id=ident, name=ident, mesh_ip=address, status='ready', credential=store.encrypt({}),
                    public=json.dumps(dict(labels={'type': 'app', 'datacenter': 'dc-' + ident})),
                    observation=json.dumps(observed), updated_at=time.time()))
        store.save_network(dict(mesh_hub_ip='10.77.0.4', hub_host={'id': 'one'}))
        m.delivery.repository, m.delivery.catalog = DeliveryRepository(engine), ProjectRepository(engine)
        with m.delivery.catalog.transaction() as records:
            app = records.one('applications', m.app.rsplit('/', 1)[-1])
            records.save('applications', app.model_copy(update={'labels': {'delivery.relocation': 'stateless'}}))
        with m.delivery.repository.transaction(write=True) as records:
            release = records.one(releases, m.release['id'])
            release['manifest']['components']['frontend']['resources'] = {}
            records.save(releases, release['id'], release)
            current = records.environment(m.env.rsplit('/', 1)[-1])
            current['configuration']['resources'] = {}
            current['configuration']['secrets'] = {}
            records.save_environment(current)
        deps = object.__new__(RealDependencies)
        deps.store = store
        deps.environment = original_dependencies.environment
        deps.revoke = original_dependencies.revoke
        def proofs(endpoints):
            assert engine.pool.checkedout() == 0
            return original_dependencies.relocation_proofs(endpoints)
        deps.relocation_proofs = proofs
        deps.container_id = original_dependencies.container_id
        m.delivery.dependencies = deps
        actor = Principal('service:control', True)
        app_id, env_id = m.app.rsplit('/', 1)[-1], m.env.rsplit('/', 1)[-1]
        planned = m.delivery.relocation_plan(actor, app_id, env_id, ['two'], 4)
        queued = m.delivery.confirm(actor, app_id, env_id, planned.id, 'pg-relocate', kind='relocate')
        assert m.worker.tick()
        with m.delivery.repository.transaction() as records:
            assert records.one(jobs, queued['id'])['status'] == 'succeeded'
            assert records.environment(env_id)['active']['instances'][0]['vpsId'] == 'two'
        assert engine.pool.checkedout() == 0
    finally:
        m.delivery.repository, m.delivery.catalog, m.delivery.dependencies = original_repository, original_catalog, original_dependencies
        engine.dispose()
        with admin.begin() as c:
            c.exec_driver_sql('DROP SCHEMA ' + schema + ' CASCADE')
        admin.dispose()



def test_failed_relocation_from_auto_restores_auto_configuration(moving, monkeypatch):
    m = moving
    with m.delivery.repository.transaction(write=True) as records:
        current = records.environment(m.env.rsplit('/', 1)[-1])
        current['configuration'].update(hosts=[], placementMode='auto')
        records.save_environment(current)
    original = state(m)['configuration']
    p = plan(m)
    assert p['originalPlacementMode'] == 'auto' and p['originalHosts'] == []
    from platform_backend.modules.delivery.worker import OperationContext
    real_activate = OperationContext.activate

    def fail_after_cutover(context, active, **kwargs):
        real_activate(context, active, **kwargs)
        if active.deploymentId == context.operation['id']:
            raise RuntimeError('fixture failure after cutover')

    monkeypatch.setattr('platform_backend.modules.delivery.worker.OperationContext.activate', fail_after_cutover)
    assert execute(m, p).status_code == 202
    assert m.worker.tick()
    after = state(m)
    assert after['configuration'] == original
    assert after['configuration']['placementMode'] == 'auto'
    assert after['configuration']['hosts'] == []
    assert not after['needsAttention'] and not after['operationId']



def full_gateway_plan(m, monkeypatch):
    from platform_backend.infrastructure.delivery.routes import gateway_identity
    gateway = state(m)['active']['gateway']
    proof = RuntimeObservation(id='gateway', containerId='d' * 64, running=True,
        ip=gateway['ip'], ports=[dict(containerPort=8080, port=gateway['port'])],
        relocation=dict(safe=False, reasons=['managed-config-mount'],
            imageId='sha256:' + 'e' * 64, imageReference='nginx:1.30.4-alpine'))
    monkeypatch.setattr(m.delivery.dependencies, 'gateway_relocation_proof', lambda *args: proof, raising=False)
    monkeypatch.setattr('platform_backend.modules.delivery.rollout.drain_gateway_dns', lambda check: check())
    monkeypatch.setattr(m.routes, 'gateway_id', gateway_identity, raising=False)
    def route(operation, env, host, endpoints, check, suffix, **kwargs):
        if kwargs:
            assert kwargs == {'publication_port': 32000}
        m.events.append(('gateway-full', host, suffix))
        return Gateway(vpsId=host, ip='10.77.0.5' if host == 'two' else '10.77.0.4', port=32000)
    monkeypatch.setattr(m.routes, 'gateway', route)
    monkeypatch.setattr(m.routes, 'dns', lambda op, env, g, check, suffix: m.events.append(('dns', g.vpsId)), raising=False)
    return m.delivery.relocation_plan(Principal('service:control', True), m.app.rsplit('/',1)[-1],
        m.env.rsplit('/',1)[-1], ['two'], 4, gateway_target='two').model_dump()


def test_full_relocation_moves_gateway_preserves_port_and_cleans_source(moving, monkeypatch):
    p = full_gateway_plan(moving, monkeypatch)
    assert p['gatewayTargetVpsId'] == 'two'
    assert p['residualGatewayVpsId'] is None
    response = execute(moving, p)
    assert response.status_code == 202, response.text
    assert moving.worker.tick()
    current = state(moving)
    assert current['active']['gateway'] == dict(vpsId='two', ip='10.77.0.5', port=32000)
    assert ('dns', 'two') in moving.events
    removed = [event for event in moving.events if event[0] == 'stop' and event[2] == 'one']
    assert any(event[3].get('expectedContainerId') == 'd' * 64 for event in removed)


def test_full_relocation_failure_restores_source_dns(moving, monkeypatch):
    p = full_gateway_plan(moving, monkeypatch)
    moving.agents.fail_ready = True
    response = execute(moving, p)
    assert response.status_code == 202, response.text
    assert moving.worker.tick()
    assert ('dns', 'one') in moving.events
    assert state(moving)['active']['gateway']['vpsId'] == 'one'



def test_full_relocation_rejects_gateway_replacement_after_plan(moving, monkeypatch):
    p = full_gateway_plan(moving, monkeypatch)
    original = moving.delivery.dependencies.gateway_relocation_proof(None, None)
    monkeypatch.setattr(moving.delivery.dependencies, 'gateway_relocation_proof',
        lambda *args: original.model_copy(update={'containerId': 'f' * 64}))
    response = execute(moving, p)
    assert response.status_code == 412, response.text
    assert state(moving)['operationId'] is None


def test_full_gateway_reserves_additional_peak_capacity(moving, monkeypatch):
    normal = plan(moving)
    full = full_gateway_plan(moving, monkeypatch)
    assert full['reservations']['two']['memory'] == normal['reservations']['two']['memory'] + 128 * 1024**2
    assert full['reservations']['two']['cpu'] == normal['reservations']['two']['cpu'] + 0.25
