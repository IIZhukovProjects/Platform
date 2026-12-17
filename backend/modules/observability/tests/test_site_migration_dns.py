import base64
import json
from types import SimpleNamespace
import pytest
from sqlalchemy import insert, select, update
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.vps.repository import settings
from platform_backend.modules.vps.state_repository import agents, configs, ensure_agent
from platform_backend.modules.observability import site_migration_dns as dns
from .test_storage_recovery import setup_zone


@pytest.fixture
def fixture(store, monkeypatch):
    _, zone, _, _ = setup_zone(store)
    name = dns.site_dns_name(zone.id, 'primary', {})
    spec = dns.normalized({'hostId': 'vps_two', 'generation': 3,
        'network': {'address': '10.77.0.5/24', 'privateKey': base64.b64encode(b'a' * 32).decode(), 'hub': True},
        'dns': {'serve': True, 'hubIp': '10.77.0.5', 'records': {name: '10.77.0.1', 'unrelated.platform.internal': '10.77.0.8'}},
        'agent': {'bind': '10.77.0.5', 'token': 'fixture-agent-token-long-enough'}})
    ensure_agent(store, 'vps_two')
    with store.engine.begin() as c:
        c.execute(update(agents).where(agents.c.host_id == 'vps_two').values(remote_identity='fixture-hub', status='ready', desired_generation=3, applied_generation=3))
        c.execute(insert(configs).values(id='dns_config', host_id='vps_two', generation=3, public_spec='{}', encrypted_spec=store.encrypt(spec), created_at=1))
    network = store.network()
    network.update(hub_host={'id': 'vps_two'}, mesh_hub_ip='10.77.0.5', dns_records=spec['dns']['records'].copy(), observability_dns_records={name: '10.77.0.1'}, host_specs={'vps_two': spec}, untouched={'vpn': 'fixture'})
    store.save_network(network)
    proof = {'hostId': 'vps_two', 'generation': 3, 'recordsHash': dns.digest(spec['dns']['records']), 'configurationHash': dns.digest(spec), 'fileHash': 'a' * 64}
    client = SimpleNamespace(request=lambda method, path: {'features': [dns.CAPABILITY]} if path.endswith('capabilities') else proof, close=lambda: None)
    monkeypatch.setattr(dns.AgentTasks, 'client', lambda *args: client)
    runtime = SimpleNamespace(store=store, parent_authority=lambda *args: None, check=lambda: None, record=lambda *args: {'site': 'primary'})
    provider = dns.SiteDNS(runtime)
    grant = provider.plan(zone.model_dump(mode='json'), 'vps_one', 'vps_legacy')
    parent = {'id': 'parent', 'sourceVpsId': 'vps_one', 'targetVpsId': 'vps_legacy'}
    return provider, runtime, grant, parent, spec, name


def test_dns_only_desired_and_metadata_are_recoverable_without_unrelated_changes(fixture):
    provider, runtime, grant, parent, original, name = fixture
    desired = provider.prepare(grant, parent)
    assert provider.prepare(grant, parent) == desired
    with provider.store.engine.connect() as c:
        saved = provider.store.decrypt(c.scalar(select(configs.c.encrypted_spec).where(configs.c.host_id == 'vps_two', configs.c.generation == 4)))
        assert c.scalar(select(settings.c.key).where(settings.c.key == dns.PREFIX + 'vps_two'))
    assert {k: v for k, v in saved.items() if k not in ('dns', 'generation')} == {k: v for k, v in original.items() if k not in ('dns', 'generation')}
    assert saved['dns']['records'][name] == '10.77.0.9'
    network = provider.store.network()
    network['unrelated-new-field'] = 'preserve'
    provider.store.save_network(network)
    def task(node, action, payload, *args):
        assert action == 'patch-observability-dns' and payload['desiredConfigurationHash'] == dns.digest(saved)
        assert original['agent']['token'] not in json.dumps(payload)
        return {'hostId': node.vpsId, 'generation': 4, 'configurationHash': dns.digest(saved), 'applied': True}
    runtime.transport = SimpleNamespace(task=task)
    assert provider.advance(grant, parent, {}, 'transfer')
    assert provider.advance(grant, parent, {}, 'transfer')
    result = provider.store.network()
    assert result['dns_records'][name] == result['observability_dns_records'][name] == '10.77.0.9'
    assert result['dns_records']['unrelated.platform.internal'] == '10.77.0.8'
    assert result['untouched'] == {'vpn': 'fixture'} and result['unrelated-new-field'] == 'preserve'
    with provider.store.engine.connect() as c:
        assert c.scalar(select(settings.c.key).where(settings.c.key == dns.PREFIX + 'vps_two')) is None


def test_dns_refuses_busy_hub_before_desired_or_native_effect(fixture):
    provider, runtime, grant, parent, _, _ = fixture
    provider.store.enqueue('vps_two', 'configure', {}, 'foreign-control')
    with pytest.raises(DomainError, match='busy'):
        provider.prepare(grant, parent)
    with provider.store.engine.connect() as c:
        assert c.scalar(select(agents.c.desired_generation).where(agents.c.host_id == 'vps_two')) == 3
        assert c.scalar(select(settings.c.key).where(settings.c.key == dns.PREFIX + 'vps_two')) is None


def test_wrong_native_ack_retains_guard_and_old_metadata(fixture):
    provider, runtime, grant, parent, _, name = fixture
    runtime.transport = SimpleNamespace(task=lambda *args: {'applied': True, 'hostId': 'other', 'generation': 4})
    with pytest.raises(DomainError, match='exact applied receipt'):
        provider.advance(grant, parent, {}, 'transfer')
    assert provider.store.network()['dns_records'][name] == '10.77.0.1'
    with provider.store.engine.connect() as c:
        assert c.scalar(select(settings.c.key).where(settings.c.key == dns.PREFIX + 'vps_two'))
