import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agent.src.modules.public_proxy import render
from agent.src.tasks.public_proxy import Backend as AgentBackend
from agent.tests.test_public_proxy import spec as agent_spec
from platform_backend.modules.traffic.models import BackendPool, Replica
from platform_backend.common.errors import DomainError
from .test_control import setup, store, ADMIN


def test_backup_requires_a_ready_primary_on_both_wire_sides():
    primary = dict(id='one', vpsId='vps_one', port=8080)
    backup = dict(id='two', vpsId='vps_one', port=8081, backup=True)
    base = dict(id='api', projectId='p', applicationId='a', environmentId='e', serviceId='s')
    assert BackendPool(**base, replicas=[primary, backup])
    for replicas in ([backup], [{**primary, 'state': 'disabled'}, backup], [{**backup, 'backup': 'true'}]):
        with pytest.raises(ValidationError): BackendPool(**base, replicas=replicas)
    with pytest.raises(ValidationError):
        AgentBackend(id='api', algorithm='round_robin', endpoints=[dict(ip='10.77.0.2', port=8080, weight=1, backup=True)])


def test_nginx_backup_is_an_explicit_server_option():
    spec = agent_spec()
    baseline = render(spec, 'qa')
    assert ' backup;' not in baseline
    spec.backends[0].endpoints[1].backup = True
    current = render(spec, 'qa')
    assert 'server 10.77.0.3:8080 weight=1 max_fails=2 fail_timeout=10s;' in current
    assert 'server 10.77.0.4:8080 weight=2 max_fails=2 fail_timeout=10s backup;' in current


@pytest.mark.parametrize('supported', [False, True])
def test_backup_wire_default_omission_and_capability_before_listener_handoff(setup, store, monkeypatch, supported):
    from platform_vps_worker import traffic
    service, spec = setup
    pool = service.create(ADMIN, spec)
    assert all('backup' not in e for b in traffic.configuration(service.repository, pool, spec.nodes[0])['backends'] for e in b['endpoints'])
    spec.backends[0].replicas.append(Replica(id='backup', vpsId='vps_one', port=8082, backup=True))
    pool = service.update(ADMIN, pool.id, spec, pool.revision)
    wire = traffic.configuration(service.repository, pool, spec.nodes[0])
    assert wire['backends'][0]['endpoints'][-1]['backup'] is True
    job = store.get_job(service.repository.assignment('vps_one')['job_id'])
    job['input'] = json.dumps({**json.loads(job['input']), 'oldPoolId': 'edge_' + 'a'*32, 'oldRevision': 1})
    calls = []
    class Agents:
        def __init__(self, _): pass
        def client(self, host):
            return SimpleNamespace(request=lambda *args: dict(version=1, features=['public-proxy-v1', *(['public-proxy-failover-v1'] if supported else [])]), close=lambda: None)
        def call(self, *args, **kwargs):
            calls.append(kwargs['feature']); return {}
    monkeypatch.setattr(traffic, 'AgentTasks', Agents)
    if not supported:
        with pytest.raises(DomainError, match='Upgrade proxy agent'): traffic.apply_proxy(store, job)
        assert not calls
    else:
        traffic.apply_proxy(store, job)
        assert calls == ['public-proxy-v1', ('public-proxy-failover-v1', 'public-proxy-v1')]
