"""Lossless central evaluator relocation, sharing the offline site protocol."""
import json
import time
from types import SimpleNamespace
from sqlalchemy import select, update
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.repository import settings
from . import recovery_staging
from .repository import ZoneRepository, ingestion_port
from .monitoring_repository import MonitoringRepository, monitoring, monitoring_payload, telegram_pause_confirmed
from .models import MonitoringConfiguration
from .site_migration import ObservabilityMigrationProvider
from .site_migration_native import NativeSiteTransfer
from .site_migration_ownership import SiteOwnership, PREFIX


class MonitoringMigrationProvider:
    def __init__(self, store, authority):
        self.store, self.authority = store, authority

    def runtime(self, item):
        return MonitoringTransferRuntime(self.store, self.authority, item['payload']['configuration'])

    def as_site(self, item):
        if 'zone' not in item['payload']:
            item['payload']['zone'] = ZoneRepository(self.store).one(item['payload']['configuration']['zoneId']).model_dump(mode='json')
        return {**item, 'payload': {**item['payload'], 'zone': item['payload']['zone']}}

    def preflight(self, actor, item, source, target):
        value = self.as_site(item)
        blockers = ObservabilityMigrationProvider(self.runtime(item)).preflight(actor, value, source, target)
        if 'reservation' in value['payload']:
            item['payload']['reservation'] = value['payload']['reservation']
        return blockers

    def advance(self, actor, item, parent, step):
        return ObservabilityMigrationProvider(self.runtime(item)).advance(actor, self.as_site(item), parent, step)


class MonitoringTransferRuntime:
    def __init__(self, store, authority, expected):
        self.store, self.authority_check = store, authority
        self.expected = MonitoringConfiguration.model_validate(expected)
        self.repository = MonitoringRepository(store)
        self.zones = ZoneRepository(store)
        self.ownership = SiteOwnership(store, authority)
        self.parent = None
        self.transport = NativeSiteTransfer(store, self.check)

    def reservation(self, zone, source):
        from .site_migration_capacity import reservation
        return reservation(self.store, self.node(zone, source))

    def capacity(self, zone, parent, planned):
        from .site_migration_capacity import check_capacity
        if planned is None:
            raise DomainError('conflict', 'Monitoring migration reservation is missing; replan')
        current = self.reservation(zone, parent['sourceVpsId'])
        if (any(current[k] > planned[k] for k in ('cpu', 'memory'))
                or current['dataBytes'] * 3 + 64 * 1024**2 > planned['disk']):
            raise DomainError('revision_mismatch', 'Monitoring footprint grew; replan')
        check_capacity(self.store, parent['targetVpsId'], planned)

    def check(self):
        with self.store.engine.begin() as c:
            self.authority_check(c, self.parent['id'], self.parent['sourceVpsId'], self.parent['targetVpsId'])

    def authority(self, parent, zone, step):
        self.parent = parent
        self.check()
        current = self.repository.get(zone['id'])
        candidates = [self.expected]
        if parent['sourceVpsId'] in self.expected.platformApiVpsIds:
            candidates.append(self.expected.model_copy(update={
                'platformApiVpsIds': list(dict.fromkeys(parent['targetVpsId'] if h == parent['sourceVpsId'] else h for h in self.expected.platformApiVpsIds)),
                'generation': self.expected.generation + 1, 'hostCollectorGeneration': None,
            }))
        for baseline in candidates:
            adopted = baseline.model_copy(update={'vpsId': parent['targetVpsId'], 'generation': baseline.generation + 1})
            if current in (baseline, adopted):
                self.expected = baseline
                break
        else:
            raise DomainError('revision_mismatch', 'Monitoring changed after planning')

    def capabilities(self, host):
        old = self.transport.check
        self.transport.check = lambda: None
        try:
            return self.transport.capabilities(host)
        finally:
            self.transport.check = old

    def preflight(self, zone, source, target):
        from .reconcile import allows_host
        blockers = []
        if self.expected.vpsId != source['id']:
            blockers.append('Monitoring host collector transfer is required separately from central evaluator')
        if self.expected.telegramEnabled:
            blockers.append('Pause Telegram delivery before evaluator migration')
        if not allows_host(self.store, source['id']) or not allows_host(self.store, target['id']):
            blockers.append('Monitoring VPS is outside reconciliation scope')
        if target.get('status') != 'ready' or not target.get('mesh_ip'):
            blockers.append('Monitoring destination must be ready on the mesh')
        catalog = self.repository.catalog(zone['id'])
        if any(s['vpsId'] == target['id'] for s in catalog.get('centralSites', [])):
            blockers.append('Destination already owns a monitoring evaluator site')
        with self.store.engine.connect() as c:
            if not telegram_pause_confirmed(c, self.expected):
                blockers.append('Monitoring Telegram pause requires committed native acknowledgements')
            if recovery_staging.admission_blockers(c):
                blockers.append('Settle existing monitoring native operations before migration')
        return blockers

    def adopted_config(self, parent):
        return self.expected.model_copy(update={
            'vpsId': parent['targetVpsId'], 'generation': self.expected.generation + 1,
        })

    def node(self, zone, host):
        return SimpleNamespace(instanceId='obs-mon-' + zone['id'], vpsId=host)

    def bundle(self, zone, target):
        from platform_vps_worker.monitoring_bundle import render_monitoring, DIRECTORIES
        host = self.store.host(target)
        primary = next(r for r in self.zones.deployment_records(zone['id']) if r['site'] == 'primary')
        catalog = self.repository.catalog(zone['id'])
        catalog['fanoutEndpoints'] = self.zones.fanout_endpoints(zone['id'])
        credentials = self.repository.credentials(zone['id'])
        # Never reveal or enable a secret reference while the delivery pause is
        # active. Existing encrypted backend credentials remain unchanged.
        credentials['token'] = ''
        files = render_monitoring(host['mesh_ip'], f"http://{primary['mesh_ip']}:{ingestion_port(primary['id'])}",
            self.zones.signing_key(zone['id']), self.adopted_config(self.parent), credentials,
            catalog, site='primary', host_id=target, telegram_enabled=False)
        return {'files': files, 'directories': list(DIRECTORIES), 'groupWritableDirectories': list(DIRECTORIES)}

    def task(self, zone, host, action, payload, transfer):
        return self.transport.task(self.node(zone, host), action, payload, transfer, self.expected.generation + 1)

    def stage(self, zone, source, target, transfer):
        return self.task(zone, target, 'stage-observability-site', self.bundle(zone, target), transfer)

    def quiesce(self, zone, parent, transfer):
        self.ownership.acquire(parent, zone)
        return {'quiesced': True, 'id': transfer}

    def stop(self, zone, source, transfer):
        receipt = self.task(zone, source, 'stop', {}, transfer)
        return None if receipt is None else {'stopped': True}

    def snapshot(self, zone, source, transfer):
        return self.task(zone, source, 'snapshot-observability-site', {'snapshotId': transfer}, transfer)

    def relay(self, zone, source, target, snapshot, progress):
        return self.transport.relay(self.node(zone, source), self.node(zone, target), snapshot, progress)

    def restore(self, zone, target, snapshot):
        return self.task(zone, target, 'restore-observability-site', {'snapshotId': snapshot['snapshotId'], 'sha256': snapshot['sha256']}, snapshot['snapshotId'])

    def probe(self, zone, target, transfer):
        return self.task(zone, target, 'probe-observability-site', {}, transfer)

    def adopt(self, zone, parent, transfer, step):
        with self.store.engine.begin() as c:
            recovery_staging.lock_placement(c)
            self.authority_check(c, parent['id'], parent['sourceVpsId'], parent['targetVpsId'])
            raw = c.scalar(select(settings.c.value).where(settings.c.key == PREFIX + zone['id']))
            hold = json.loads(raw) if raw else None
            if not hold or hold['parent'] != parent['id']:
                raise DomainError('conflict', 'Monitoring migration hold is missing')
            current = self.repository.get(zone['id'], connection=c)
            adopted = self.adopted_config(parent)
            if hold['adopted'] and current == adopted:
                return
            if current != self.expected:
                raise DomainError('revision_mismatch', 'Monitoring changed before ownership adoption')
            c.execute(update(monitoring).where(monitoring.c.zone_id == zone['id']).values(payload=monitoring_payload(adopted)))
            hold['adopted'] = True
            c.execute(update(settings).where(settings.c.key == PREFIX + zone['id']).values(value=json.dumps(hold)))

    def publish(self, zone, parent, transfer):
        receipt = self.task(zone, parent['targetVpsId'], 'apply', self.bundle(zone, parent['targetVpsId']), transfer)
        if receipt is None:
            return None
        observed = self.task(zone, parent['targetVpsId'], 'inspect', {}, transfer + ':ready:' + str(int(time.time() // 3)))
        rows = (observed or {}).get('services', [])
        if not {'prometheus', 'alertmanager', 'blackbox'} <= {r.get('service') for r in rows if r.get('state') == 'running'}:
            return None
        if any(r.get('health') not in (None, '', 'healthy') for r in rows):
            return None
        self.ownership.release(parent, zone['id'])
        return {'published': True}
