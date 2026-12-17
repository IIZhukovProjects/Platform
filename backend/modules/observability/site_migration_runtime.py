"""Concrete site adapter. Unsupported placement policies fail during planning."""
import json
import time
from urllib.parse import urlsplit, urlunsplit
from types import SimpleNamespace
from platform_backend.common.errors import DomainError
from .repository import ZoneRepository, CollectorRepository, grafana_port, ingestion_port
from .site_migration_native import NativeSiteTransfer
from .site_migration_ownership import SiteOwnership
from . import recovery_staging


class SiteTransferRuntime:
    def __init__(self, store, parent_authority):
        self.store = store
        self.parent_authority = parent_authority
        self.ownership = SiteOwnership(store, parent_authority)
        self.repository = ZoneRepository(store)
        self.transport = NativeSiteTransfer(store, self.check)
        self.parent = None

    def reservation(self, zone, source):
        from .site_migration_capacity import reservation
        record = self.record(zone, source)
        return reservation(self.store, SimpleNamespace(instanceId=zone['id'] + '-' + record['site'], vpsId=source))

    def capacity(self, zone, parent, planned):
        from .site_migration_capacity import check_capacity
        if planned is None:
            raise DomainError('conflict', 'Observability migration reservation is missing; replan')
        current = self.reservation(zone, parent['sourceVpsId'])
        if (any(current[k] > planned[k] for k in ('cpu', 'memory'))
                or current['dataBytes'] * 3 + 64 * 1024**2 > planned['disk']):
            raise DomainError('revision_mismatch', 'Observability storage or resource footprint grew; replan')
        check_capacity(self.store, parent['targetVpsId'], planned)

    def check(self):
        if self.parent is None:
            raise DomainError('conflict', 'Migration authority was not established')
        with self.store.engine.begin() as c:
            self.parent_authority(c, self.parent['id'], self.parent['sourceVpsId'], self.parent['targetVpsId'])

    def authority(self, parent, zone, step):
        self.parent = parent
        self.check()
        self.record(zone, parent['sourceVpsId'], adopted=True)

    def record(self, zone, source, adopted=False):
        records = self.repository.deployment_records(zone['id'])
        matches = [r for r in records if r['host_id'] == source]
        if not matches and adopted:
            matches = [r for r in records if r['host_id'] == self.parent['targetVpsId']]
        if len(matches) != 1:
            raise DomainError('conflict', 'Migration requires exactly one deployed observability site on source')
        return matches[0]

    def capabilities(self, host):
        # Planning is read-only and has no parent operation yet.
        previous = self.transport.check
        self.transport.check = lambda: None
        try:
            return self.transport.capabilities(host)
        finally:
            self.transport.check = previous

    def preflight(self, zone, source, target):
        from platform_vps_worker.observability_host import read_metrics_policy
        from platform_vps_worker.observability_profile import collector_policy
        from platform_vps_worker.observability_bundle import journal_policy
        from .reconcile import allows_host
        blockers = []
        if not allows_host(self.store, source['id']) or not allows_host(self.store, target['id']):
            blockers.append('Observability VPS is outside reconciliation scope')
        try:
            record = self.record(zone, source['id'])
        except DomainError as exc:
            return [str(exc)]
        if not target.get('mesh_ip') or target.get('status') != 'ready':
            blockers.append('Observability destination must be ready on the mesh')
        if any(r['host_id'] == target['id'] for r in self.repository.deployment_records(zone['id'])):
            blockers.append('Destination already owns a site in this observability zone')
        if CollectorRepository(self.store).get(source['id']):
            blockers.append('Source standalone collector requires a separate queue transfer')
        public = json.loads(target['public'])
        if not self.failure_domain(public):
            blockers.append('Destination requires a configured datacenter or zone label')
        if CollectorRepository(self.store).get(target['id']):
            blockers.append('Destination already owns a standalone collector queue')
        if collector_policy(self.store.state_dir, zone['id'], source['id']) or collector_policy(self.store.state_dir, zone['id'], target['id']):
            blockers.append('Scoped collector policy requires an explicit policy transfer')
        if journal_policy(self.store.state_dir, zone['id'], record['site'], source['id']):
            blockers.append('Scoped journal policy requires an explicit policy transfer')
        if read_metrics_policy(self.store.state_dir, {'zone_id': zone['id'], 'host_id': source['id']}):
            blockers.append('Direct metrics policy requires an explicit scoped policy transfer')
        with self.store.engine.connect() as c:
            if recovery_staging.storage_recovery_only(c, zone['id']):
                blockers.append('Observability zone is already held for recovery or migration')
            if recovery_staging.admission_blockers(c):
                blockers.append('Settle existing observability native operations before migration')
        # Site identities, Grafana DB, queues and signing credentials are copied;
        # external exporters continue retrying while the site is stopped.
        return blockers

    def node(self, zone, host):
        site = next((name for name in ('primary', 'recovery') if zone.get(name) and zone[name]['vpsId'] == self.parent['sourceVpsId']), None)
        if site is None:
            raise DomainError('conflict', 'Original zone has no source placement')
        return SimpleNamespace(instanceId=zone['id'] + '-' + site, vpsId=host)

    def generation(self, zone):
        # Use original deployment generation captured by the hold; until adoption
        # runtime reads source, after adoption reads the destination generation.
        r = self.record(zone, self.parent['sourceVpsId'], adopted=True)
        return r['generation'] + (r['host_id'] == self.parent['sourceVpsId'])

    def bundle(self, zone, target):
        from platform_vps_worker.observability_bundle import render_bundle, VOLUMES, JOURNAL_VOLUME, journal_policy
        from platform_vps_worker.observability_collector import VOLUME
        from platform_vps_worker.observability_profile import collector_policy
        r = self.record(zone, self.parent['sourceVpsId'], adopted=True)
        host = self.store.host(target)
        records = self.repository.deployment_records(zone['id'])
        replica = next((row for row in records if row['site'] != r['site']), None)
        peer = (replica['mesh_ip'], ingestion_port(replica['id'])) if replica else None
        endpoints = self.repository.fanout_endpoints(zone['id'], applying_site=r['site'])
        old = self.store.host(self.parent['sourceVpsId'])['mesh_ip']
        # Fanout endpoints are JSON values containing mesh addresses and auth
        # references. Replacement is scoped to the exact known source address.
        endpoints = [urlunsplit((u.scheme, host['mesh_ip'] + ':' + str(u.port), u.path, u.query, u.fragment)) if u.hostname == old else value
                     for value in endpoints for u in [urlsplit(value)]]
        files = render_bundle(host['mesh_ip'], grafana_port(r['id']), self.store.decrypt(r['credential'])['password'],
            ingestion_port(r['id']), self.repository.signing_key(zone['id']), peer=peer,
            host_id=target, grafana_url=self.store.config.grafana_url if zone['name'] == self.store.config.grafana_zone_name else None,
            ingestion_mode=zone['ingestionMode'], endpoints=endpoints, resource_profile=r['site'],
            signal_limits=journal_policy(self.store.state_dir, zone['id'], r['site'], self.parent['sourceVpsId']),
            collector_profile=collector_policy(self.store.state_dir, zone['id'], self.parent['sourceVpsId']))
        return {'files': files, 'directories': [*VOLUMES, JOURNAL_VOLUME, VOLUME], 'groupWritableDirectories': [VOLUME]}

    def stage(self, zone, source, target, transfer):
        return self.transport.task(self.node(zone, target), 'stage-observability-site', self.bundle(zone, target), transfer, self.generation(zone))

    def quiesce(self, zone, parent, transfer):
        self.ownership.acquire(parent, zone)
        return {'quiesced': True, 'id': transfer}

    def stop(self, zone, source, transfer):
        result = self.transport.task(self.node(zone, source), 'stop', {}, transfer, self.generation(zone))
        return None if result is None else {'stopped': True}

    def snapshot(self, zone, source, transfer):
        return self.transport.task(self.node(zone, source), 'snapshot-observability-site', {'snapshotId': transfer}, transfer, self.generation(zone))

    def relay(self, zone, source, target, snapshot, progress):
        return self.transport.relay(self.node(zone, source), self.node(zone, target), snapshot, progress)

    def restore(self, zone, target, snapshot):
        return self.transport.task(self.node(zone, target), 'restore-observability-site',
            {'snapshotId': snapshot['snapshotId'], 'sha256': snapshot['sha256']}, snapshot['snapshotId'], self.generation(zone))

    def probe(self, zone, target, transfer):
        return self.transport.task(self.node(zone, target), 'probe-observability-site', {}, transfer, self.generation(zone))

    @staticmethod
    def failure_domain(public):
        labels = public.get('labels') or {}
        return labels.get('datacenter') or labels.get('zone') or (public.get('region') or {}).get('code')

    def adopt(self, zone, parent, transfer, step):
        site = self.node(zone, parent['targetVpsId']).instanceId.rsplit('-', 1)[1]
        host = self.store.host(parent['targetVpsId'])
        public = json.loads(host['public'])
        domain = self.failure_domain(public)
        if not domain:
            raise DomainError('conflict', 'Destination failure domain must be explicitly configured')
        self.ownership.adopt_site(parent, zone, site, host['mesh_ip'], domain,
            {'ready': True, 'ingestionStarted': False})

    def publish(self, zone, parent, transfer):
        from sqlalchemy import update
        from .repository import deployments
        record = self.record(zone, parent['sourceVpsId'], adopted=True)
        prior = self.store.get_job(record['job_id']) if record['job_id'] else None
        owned = prior and json.loads(prior['input']).get('migrationId') == transfer
        if not owned:
            result = self.transport.task(self.node(zone, parent['targetVpsId']), 'apply', self.bundle(zone, parent['targetVpsId']), transfer, self.generation(zone))
            if result is None:
                return None
            observed = self.transport.task(self.node(zone, parent['targetVpsId']), 'inspect', {},
                transfer + ':readiness:' + str(int(time.time() // 3)), self.generation(zone))
            from platform_vps_worker.observability_bundle import SERVICES
            running = {r.get('service') for r in (observed or {}).get('services', []) if r.get('state') == 'running'}
            if observed is None or not (SERVICES | {'host-collector'}) <= running or any(
                    row.get('state') != 'running' or row.get('health') not in (None, '', 'healthy')
                    for row in observed['services']):
                return None
            self.ownership.release(parent, zone['id'])
        # Re-render BOTH sites: the remaining site's peer and fanout endpoints
        # must follow the moved site. Stable enqueue keys recover a crash before
        # the parent can checkpoint this phase without increasing generations.
        with self.store.engine.begin() as c:
            recovery_staging.lock_placement(c)
            self.parent_authority(c, parent['id'], parent['sourceVpsId'], parent['targetVpsId'])
            from sqlalchemy import select
            rows = list(c.execute(select(deployments).where(deployments.c.zone_id == zone['id'])).mappings())
            for row in rows:
                old = self.store.get_job(row['job_id']) if row['job_id'] else None
                if old and json.loads(old['input']).get('migrationId') == transfer:
                    continue
                request = {'zoneId': zone['id'], 'site': row['site'], 'migrationId': transfer}
                job = self.store.enqueue(row['host_id'], 'observability.deploy', request,
                    zone['id'] + ':' + row['site'] + ':migration:' + transfer, connection=c)
                c.execute(update(deployments).where(deployments.c.id == row['id']).values(
                    generation=row['generation'] + 1, job_id=job['id']))
        for row in self.repository.deployment_records(zone['id']):
            job = self.store.get_job(row['job_id'])
            if not job or job['status'] in ('failed', 'needs_attention', 'cancelled'):
                raise DomainError('conflict', 'Destination or peer deployment requires recovery')
            if job['status'] != 'succeeded':
                return None
        collectors = CollectorRepository(self.store)
        with self.store.engine.begin() as c:
            for row in collectors.list(zone['id']):
                if row['enabled']:
                    collectors.relay_handoff(row['host_id'], c)
        return {'published': True}
