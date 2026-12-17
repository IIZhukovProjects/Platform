import json
import hashlib
from copy import deepcopy
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.observability.repository import zones
from types import SimpleNamespace
from sqlalchemy import insert, select, update
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.vps.repository import hosts
from platform_backend.modules.observability.monitoring_repository import monitoring
from platform_backend.modules.observability.monitoring_migration import MonitoringMigrationProvider, MonitoringTransferRuntime
from platform_backend.modules.observability.site_migration import ObservabilityMigrationProvider
from platform_backend.modules.observability.site_migration_runtime import SiteTransferRuntime
from platform_backend.modules.observability.site_migration_native import NativeSiteTransfer
from platform_vps_worker.observability_bundle import SERVICES
from .test_storage_recovery import setup_zone, succeeded


def test_site_then_central_evaluator_share_source_and_exact_prior_adoption(store, monkeypatch):
    repo, zone, _, monitor = setup_zone(store)
    key = repo.signing_key(zone.id)
    original = monitor.get(zone.id).model_copy(update={'vpsId': 'vps_one', 'platformApiVpsIds': ['vps_one']})
    transformed = original.model_copy(update={'platformApiVpsIds': ['vps_new'], 'generation': original.generation + 1, 'hostCollectorGeneration': None})
    with store.engine.begin() as c:
        public = json.loads(store.host('vps_one')['public'])
        public['labels'] = {'datacenter': 'dc-c'}
        c.execute(insert(hosts).values({**store.host('vps_one'), 'id': 'vps_new', 'name': 'Target', 'mesh_ip': '10.77.0.10', 'public': json.dumps(public)}))
        c.execute(update(monitoring).where(monitoring.c.zone_id == zone.id).values(payload=transformed.model_dump_json()))
        encrypted = c.scalar(select(monitoring.c.credential).where(monitoring.c.zone_id == zone.id))
    def proof(names):
        return {'services': {name: 'sha256:' + 'b' * 64 for name in names}, 'imageBytes': 100, 'archiveMaxBytes': 1000}
    site = {'id': 'observability:' + zone.id, 'kind': 'observability', 'payload': {'zone': zone.model_dump(mode='json'), 'sourceProofs': {'site': 'primary', 'imageProof': proof(SERVICES | {'host-collector'})}, 'dnsPublication': None, 'collectorProofs': []}}
    evaluator = {'id': 'monitoring:' + zone.id + ':primary', 'kind': 'monitoring', 'payload': {'zone': zone.model_dump(mode='json'), 'configuration': original.model_dump(mode='json'), 'site': 'primary', 'sourceProofs': {'imageProof': proof(('prometheus', 'alertmanager', 'blackbox'))}}}
    plan = {'pipeline': 'infrastructure', 'items': [site, evaluator]}
    parent = {'id': 'parent', 'sourceVpsId': 'vps_one', 'targetVpsId': 'vps_new', 'steps': []}
    retired, calls = set(), []
    def task(self, node, action, payload, *args):
        identity = (node.vpsId, node.instanceId)
        assert identity not in retired, 'Retired source must never be read or started again'
        calls.append((node.vpsId, node.instanceId, action))
        if action == 'stage-observability-site':
            return {'staged': True}
        names = SERVICES | {'host-collector'} if node.instanceId == zone.id + '-primary' else {'prometheus', 'alertmanager', 'blackbox'}
        containers = [{'id': hashlib.sha256((node.instanceId + ':' + name).encode()).hexdigest(), 'image': 'sha256:' + 'b' * 64} for name in sorted(names)]
        if action in ('snapshot-observability-site', 'export-observability-images'):
            return {'snapshotId': payload['snapshotId'], 'size': 7, 'sha256': 'a' * 64, 'sourceInstanceId': node.instanceId, 'sourceContainers': containers}
        if action == 'import-observability-images':
            return {'loaded': True, 'images': payload['expectedImages']}
        if action == 'restore-observability-site':
            return {'restored': True, 'sha256': 'a' * 64}
        if action == 'probe-observability-site':
            return {'ready': True, 'ingestionStarted': False}
        if action == 'inspect':
            return {'services': [{'service': service, 'state': 'running', 'health': 'healthy'} for service in names]}
        if action == 'retire-observability-source':
            assert payload['containers'] == containers
            retired.add(identity)
            return {'retired': True}
        return {'changed': True}
    monkeypatch.setattr(NativeSiteTransfer, 'task', task)
    monkeypatch.setattr(NativeSiteTransfer, 'relay', lambda *args: {'size': 7, 'sha256': 'a' * 64})
    monkeypatch.setattr(SiteTransferRuntime, 'capacity', lambda *args: None)
    monkeypatch.setattr(MonitoringTransferRuntime, 'capacity', lambda *args: None)
    authority = lambda *args: plan
    actor = SimpleNamespace(require=lambda *args: None)
    for item, provider in ((site, ObservabilityMigrationProvider(SiteTransferRuntime(store, authority))), (evaluator, MonitoringMigrationProvider(store, authority))):
        if item['kind'] == 'monitoring':
            previous = parent['steps'][0]
            saved = deepcopy(previous)
            count = len(calls)
            for change in ({'status': 'running'}, {'transferId': 'foreign'}, {'sourceContainersRetired': False}, {'engineTransfer': {'phase': 'relay'}}, {'engineTransfer': None}, {'snapshot': None}):
                previous.clear()
                previous.update(deepcopy(saved))
                previous.update(change)
                with pytest.raises(DomainError):
                    provider.as_site(evaluator, parent)
            previous.clear()
            previous.update(saved)
            with pytest.raises(DomainError):
                provider.as_site(evaluator, {**parent, 'id': 'foreign-parent'})
            other = MonitoringMigrationProvider(store, lambda *args: {'pipeline': 'infrastructure', 'items': []})
            with pytest.raises(DomainError):
                other.as_site(evaluator, parent)
            actual_zone = repo.one(zone.id).model_dump(mode='json')
            with store.engine.begin() as c:
                c.execute(update(zones).where(zones.c.id == zone.id).values(payload=json.dumps({**actual_zone, 'name': 'Unrelated edit'})))
            with pytest.raises(DomainError):
                provider.as_site(evaluator, parent)
            with store.engine.begin() as c:
                c.execute(update(zones).where(zones.c.id == zone.id).values(payload=json.dumps(actual_zone)))
            assert len(calls) == count
        step = {'id': item['id'], 'status': 'running'}
        parent['steps'].append(step)
        for _ in range(30):
            done = provider.advance(actor, item, parent, step)
            for job in store.list_jobs():
                if job['status'] == 'queued':
                    succeeded(store, job['id'], bundleVersion=26, ingestionMode=zone.ingestionMode)
            if done:
                step['status'] = 'succeeded'
                break
        assert done and step['sourceContainersRetired']
    assert repo.one(zone.id).primary.vpsId == monitor.get(zone.id).vpsId == 'vps_new'
    current = monitor.get(zone.id)
    assert current.generation == original.generation + 2 and current.platformApiVpsIds == ['vps_new']
    assert evaluator['payload']['configuration'] == original.model_dump(mode='json')
    assert evaluator['payload']['zone'] == zone.model_dump(mode='json')
    assert current.telegramRevision == original.telegramRevision and not current.telegramEnabled
    assert repo.signing_key(zone.id) == key
    with store.engine.connect() as c:
        assert c.scalar(select(monitoring.c.credential).where(monitoring.c.zone_id == zone.id)) == encrypted
    assert retired == {('vps_one', zone.id + '-primary'), ('vps_one', 'obs-mon-' + zone.id)}
