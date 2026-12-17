import json
from sqlalchemy import update
from dataclasses import replace
from types import SimpleNamespace
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.vps.repository import hosts
from platform_backend.modules.observability.site_migration import ObservabilityMigrationProvider
from platform_backend.modules.observability.site_migration_runtime import SiteTransferRuntime
from platform_vps_worker.observability_bundle import SERVICES
from .test_storage_recovery import setup_zone, LEGACY_HOST, succeeded


def test_concrete_runtime_success_preserves_site_and_retains_source_archive(store, monkeypatch):
    repo, zone, _, _ = setup_zone(store)
    repo.signing_key(zone.id)
    store.config = replace(store.config, observability_reconcile_vps_ids=None)
    with store.engine.begin() as c:
        host = store.host(LEGACY_HOST)
        public = json.loads(host['public'])
        public['labels'] = {'datacenter': 'dc-c'}
        c.execute(update(hosts).where(hosts.c.id == LEGACY_HOST).values(public=json.dumps(public)))
    runtime = SiteTransferRuntime(store, lambda *args: None)
    calls = []
    def task(node, action, payload, transfer, generation):
        calls.append((node.vpsId, action))
        if action == 'stage-observability-site':
            assert payload['files']['compose.json']
            return {'staged': True}
        if action == 'export-observability-images':
            return {'snapshotId': payload['snapshotId'], 'size': 7, 'sha256': 'a' * 64}
        if action == 'import-observability-images':
            return {'loaded': True, 'images': payload['expectedImages']}
        if action == 'snapshot-observability-site':
            return {'snapshotId': payload['snapshotId'], 'size': 7, 'sha256': 'a' * 64, 'sourceInstanceId': node.instanceId, 'sourceContainers': [{'id': 'c' * 64, 'image': 'sha256:' + 'd' * 64}]}
        if action == 'retire-observability-source':
            assert payload['containers'] == [{'id': 'c' * 64, 'image': 'sha256:' + 'd' * 64}]
            return {'retired': True}
        if action == 'restore-observability-site':
            return {'restored': True, 'sha256': 'a' * 64}
        if action == 'probe-observability-site':
            return {'ready': True, 'ingestionStarted': False}
        if action == 'inspect':
            return {'services': [{'service': service, 'state': 'running', 'health': 'healthy'} for service in SERVICES | {'host-collector'}]}
        return {'changed': True}
    monkeypatch.setattr(SiteTransferRuntime, 'fork', lambda self: self)
    monkeypatch.setattr(SiteTransferRuntime, 'capacity', lambda *args: None)
    runtime.transport.task = task
    runtime.transport.relay = lambda *args: {'size': 7, 'sha256': 'a' * 64}
    provider = ObservabilityMigrationProvider(runtime)
    actor = SimpleNamespace(require=lambda *args: None)
    item = {'id': 'site', 'payload': {'zone': zone.model_dump(mode='json'), 'dnsPublication': None, 'collectorProofs': [], 'sourceProofs': {'imageProof': {'services': {name: 'sha256:' + 'b' * 64 for name in SERVICES | {'host-collector'}}, 'imageBytes': 100, 'archiveMaxBytes': 1000}}}}
    parent = {'id': 'parent', 'sourceVpsId': 'vps_one', 'targetVpsId': LEGACY_HOST}
    step = {}
    restarted = False
    for _ in range(25):
        done = provider.advance(actor, item, parent, step)
        if step.get('transferPhase') == 'publish' and not restarted:
            restarted = True
            fresh = SiteTransferRuntime(store, lambda *args: None)
            fresh.transport.task = task
            fresh.transport.relay = runtime.transport.relay
            provider = ObservabilityMigrationProvider(fresh)
        # Execute the standard deployment readiness receipt in this fixture.
        for job in store.list_jobs():
            if job['status'] == 'queued':
                succeeded(store, job['id'], bundleVersion=26, ingestionMode=zone.ingestionMode)
        if done:
            break
    assert done and restarted
    assert step['sourceContainersRetired']
    assert calls.count(('vps_one', 'stop')) == 1
    assert calls[-1] == ('vps_one', 'retire-observability-source')
    assert repo.one(zone.id).primary.vpsId == LEGACY_HOST
    assert step['sourceArchiveRetained']
    assert ('vps_one', 'stop') in calls
    assert not any(host == 'vps_one' and action in ('start', 'apply') for host, action in calls)
