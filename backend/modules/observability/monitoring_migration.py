"""Lossless central evaluator relocation, sharing the offline site protocol."""
import json
import hashlib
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
from .site_migration_ownership import SiteOwnership, PREFIX, existing_signing_key


class MonitoringMigrationProvider:
    def __init__(self, store, authority):
        self.store, self.authority = store, authority

    def runtime(self, item):
        return MonitoringTransferRuntime(self.store, self.authority, item['payload']['configuration'], item['payload'].get('site', 'primary'))

    def as_site(self, item, parent=None):
        if 'zone' not in item['payload']:
            if parent is not None:
                raise DomainError('conflict', 'Frozen evaluator zone baseline is missing; replan')
            item['payload']['zone'] = ZoneRepository(self.store).one(item['payload']['configuration']['zoneId']).model_dump(mode='json')
        expected = item['payload']['zone']
        if parent is not None:
            current = ZoneRepository(self.store).one(expected['id']).model_dump(mode='json')
            if current != expected:
                self.require_prior_site_adoption(expected, parent)
                # The preceding site step may have adopted the same exact zone.
                # Accept only that planned transform, not another zone edit.
                target = self.store.host(parent['targetVpsId'])
                public = json.loads(target['public'])
                labels = public.get('labels') or {}
                domain = labels.get('datacenter') or labels.get('zone') or (public.get('region') or {}).get('code')
                transformed = json.loads(json.dumps(expected))
                moved = False
                for site in ('primary', 'recovery'):
                    if transformed.get(site) and transformed[site]['vpsId'] == parent['sourceVpsId']:
                        transformed[site] = {'vpsId': parent['targetVpsId'], 'failureDomain': domain}
                        moved = True
                transformed['revision'] = expected.get('revision', 1) + 1
                if not moved or not domain or transformed != current:
                    raise DomainError('revision_mismatch', 'Observability zone changed outside the approved site migration')
                expected = transformed
        return {**item, 'payload': {**item['payload'], 'zone': expected}}

    def require_prior_site_adoption(self, expected, parent):
        with self.store.engine.connect() as c:
            plan = self.authority(c, parent['id'], parent['sourceVpsId'], parent['targetVpsId'])
        if not isinstance(plan, dict) or plan.get('pipeline') != 'infrastructure':
            raise DomainError('conflict', 'Evaluator requires the approved parent site adoption')
        candidates = [part for part in plan['items'] if part.get('kind') == 'observability' and part.get('payload', {}).get('zone') == expected]
        if len(candidates) != 1:
            raise DomainError('conflict', 'Evaluator zone has no exact approved preceding site item')
        part = candidates[0]
        receipts = [step for step in parent.get('steps', []) if step.get('id') == part['id']]
        transfer = 'obs_' + hashlib.sha256((parent['id'] + ':' + part['id']).encode()).hexdigest()[:32]
        sites = [name for name in ('primary', 'recovery') if expected.get(name) and expected[name]['vpsId'] == parent['sourceVpsId']]
        if len(receipts) != 1 or len(sites) != 1:
            raise DomainError('conflict', 'Preceding site adoption receipt is missing or ambiguous')
        receipt = receipts[0]
        snapshot, engine = receipt.get('snapshot'), receipt.get('engineTransfer')
        if not isinstance(snapshot, dict) or not isinstance(engine, dict):
            raise DomainError('conflict', 'Preceding site adoption receipt is malformed')
        if (receipt.get('status') != 'succeeded' or receipt.get('transferPhase') != 'complete'
                or receipt.get('transferId') != transfer or receipt.get('quiesceReceipt') != transfer
                or receipt.get('sourceContainersRetired') is not True or receipt.get('sourceArchiveRetained') is not True
                or engine.get('phase') != 'complete'
                or snapshot.get('snapshotId') != transfer or snapshot.get('sourceInstanceId') != expected['id'] + '-' + sites[0]):
            raise DomainError('conflict', 'Evaluator requires a completed same-parent site adoption receipt')

    def preflight(self, actor, item, source, target):
        value = self.as_site(item)
        runtime = self.runtime(item)
        try:
            estimate = runtime.reservation(value['payload']['zone'], source['id'])
            from .site_migration_capacity import require_new_fence, target_fence
            require_new_fence(estimate['currentFence'], runtime.expected.generation + 1)
            target_fence(self.store, runtime.node(value['payload']['zone'], target['id']), runtime.expected.generation + 1)
        except DomainError as exc:
            return [str(exc)]
        item['payload']['sourceProofs'] = {'imageProof': estimate['imageProof']}
        value['payload']['sourceProofs'] = item['payload']['sourceProofs']
        blockers = ObservabilityMigrationProvider(self.runtime(item)).preflight(actor, value, source, target)
        if 'reservation' in value['payload']:
            item['payload']['reservation'] = value['payload']['reservation']
        return blockers

    def advance(self, actor, item, parent, step):
        runtime = self.runtime(item)
        from .site_migration_images import validate
        runtime.source_image_proof = validate(item['payload'].get('sourceProofs', {}).get('imageProof'))
        return ObservabilityMigrationProvider(runtime).advance(actor, self.as_site(item, parent), parent, step)


class MonitoringTransferRuntime:
    def __init__(self, store, authority, expected, site="primary"):
        self.store, self.authority_check = store, authority
        if site not in ('primary', 'recovery'):
            raise DomainError('conflict', 'Unknown evaluator migration site')
        self.site = site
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

    def transfer_engines(self, zone, parent, step, transfer):
        from .site_migration_images import advance
        return advance(self, zone, parent, step, transfer, self.source_image_proof)

    def configure_migration(self, item, parent, step):
        self.migration_step = step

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
            adopted = baseline.model_copy(update={'generation': baseline.generation + 1, **({'vpsId': parent['targetVpsId']} if self.site == 'primary' else {})})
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
        blockers = []
        try:
            existing_signing_key(self.store, zone['id'])
        except DomainError as exc:
            blockers.append(str(exc))
        placement = self.expected.vpsId if self.site == 'primary' else (zone.get('recovery') or {}).get('vpsId')
        if placement != source['id']:
            blockers.append('Monitoring host collector transfer is required separately from central evaluator')
        if self.expected.telegramEnabled:
            blockers.append('Pause Telegram delivery before evaluator migration')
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
            **({'vpsId': parent['targetVpsId']} if self.site == 'primary' else {}), 'generation': self.expected.generation + 1,
        })

    def node(self, zone, host):
        return SimpleNamespace(instanceId='obs-mon-' + zone['id'] + ('-recovery' if self.site == 'recovery' else ''), vpsId=host)

    def bundle(self, zone, target):
        from platform_vps_worker.monitoring_bundle import render_monitoring, DIRECTORIES
        host = self.store.host(target)
        primary = next(r for r in self.zones.deployment_records(zone['id']) if r['site'] == self.site)
        catalog = self.repository.catalog(zone['id'])
        catalog['fanoutEndpoints'] = self.zones.fanout_endpoints(zone['id'])
        credentials = self.repository.credentials(zone['id'])
        # Never reveal or enable a secret reference while the delivery pause is
        # active. Existing encrypted backend credentials remain unchanged.
        credentials['token'] = ''
        files = render_monitoring(host['mesh_ip'], f"http://{primary['mesh_ip']}:{ingestion_port(primary['id'])}",
            existing_signing_key(self.store, zone['id']), self.adopted_config(self.parent), credentials,
            catalog, site=self.site, host_id=target, telegram_enabled=False)
        bundle = {'files': files, 'directories': list(DIRECTORIES), 'groupWritableDirectories': list(DIRECTORIES)}
        if getattr(self, 'source_image_proof', None) is not None:
            from .site_migration_images import pin
            return pin(bundle, self.source_image_proof)
        return bundle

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
        if not self.expected.enabled:
            receipt = self.task(zone, parent['targetVpsId'], 'stop', {}, transfer + ':disabled')
            if receipt is None:
                return None
            return {'published': True}
        receipt = self.task(zone, parent['targetVpsId'], 'apply', self.bundle(zone, parent['targetVpsId']), transfer)
        if receipt is None:
            return None
        observed = self.task(zone, parent['targetVpsId'], 'inspect', {}, transfer + ':ready:' + str(int(time.time() // 3)))
        rows = (observed or {}).get('services', [])
        if not {'prometheus', 'alertmanager', 'blackbox'} <= {r.get('service') for r in rows if r.get('state') == 'running'}:
            return None
        if any(r.get('health') not in (None, '', 'healthy') for r in rows):
            return None
        return {'published': True}

    def finish(self, zone, parent):
        from sqlalchemy import insert
        self.ownership.release(parent, zone['id'])
        key = 'observability-retired-evaluator:' + zone['id'] + ':' + self.site + ':' + parent['sourceVpsId']
        native = self.node(zone, parent['sourceVpsId']).instanceId
        value = {'sourceStopped': True, 'targetReady': True, 'instanceId': native, 'archive': {**self.migration_step['snapshot'],
            'instanceId': native, 'targetVpsId': parent['targetVpsId'], 'retiredAt': time.time()}}
        with self.store.engine.begin() as c:
            self.authority_check(c, parent['id'], parent['sourceVpsId'], parent['targetVpsId'])
            if c.scalar(select(settings.c.key).where(settings.c.key == key)):
                c.execute(update(settings).where(settings.c.key == key).values(value=json.dumps(value)))
            else:
                c.execute(insert(settings).values(key=key, value=json.dumps(value)))

    def retire_source(self, zone, parent, transfer, snapshot):
        node = self.node(zone, parent['sourceVpsId'])
        if snapshot['sourceInstanceId'] != node.instanceId:
            raise DomainError('conflict', 'Source evaluator retirement proof belongs to another instance')
        return self.task(zone, parent['sourceVpsId'], 'retire-observability-source', {'containers': snapshot['sourceContainers']}, transfer + ':source-retire')

    def finish_migration(self, zone, parent, step):
        self.finish(zone, parent)
