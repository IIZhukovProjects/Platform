"""Copy only validated, exact-host observability policies for an owned move."""
import hashlib
import json
import os
import tempfile
from dataclasses import replace
from pathlib import Path
from platform_backend.common.errors import DomainError


class MigrationPolicies:
    def __init__(self, store, zone, site, source, target):
        from platform_vps_worker.observability_profile import collector_policy, PROFILE
        from platform_vps_worker.observability_bundle import journal_policy
        from platform_vps_worker.observability_host import read_metrics_policy, scoped_metrics_policy
        self.store, self.zone, self.site, self.source, self.target = store, zone, site, source, target
        self.files = {}
        self.collector = collector_policy(store.state_dir, zone, source)
        self.journal = journal_policy(store.state_dir, zone, site, source)
        self.metrics = scoped_metrics_policy({'zone_id': zone, 'host_id': source}, read_metrics_policy(store.state_dir, {'zone_id': zone, 'host_id': source}))
        original = {'collector': self.collector.project_ids if self.collector else None, 'journal': self.journal, 'metrics': self.metrics}
        self.proof = hashlib.sha256(json.dumps(original, sort_keys=True).encode()).hexdigest()
        if self.collector:
            self.collector = replace(self.collector, host_id=target)
            self.files[f'observability-collector-{zone}-{target}.json'] = dict(zoneId=zone, vpsId=target, profile=PROFILE, projectIds=list(self.collector.project_ids))
        if self.journal:
            self.files[f'observability-journal-{zone}-{site}-{target}.json'] = dict(zoneId=zone, vpsId=target, site=site, limitsMiB=self.journal)
        if self.metrics:
            self.metrics = {**self.metrics, 'vpsId': target}
            self.files[f'observability-host-metrics-{zone}-{target}.json'] = self.metrics
        target_collector = collector_policy(store.state_dir, zone, target)
        target_journal = journal_policy(store.state_dir, zone, site, target)
        target_metrics = scoped_metrics_policy({'zone_id': zone, 'host_id': target}, read_metrics_policy(store.state_dir, {'zone_id': zone, 'host_id': target}))
        if ((target_collector is not None and target_collector != self.collector)
                or (target_journal is not None and target_journal != self.journal)
                or (target_metrics is not None and target_metrics != self.metrics)):
            raise DomainError('conflict', 'Destination has a different scoped observability policy')

    def persist(self):
        # Publishing a new file uses link(O_EXCL), never replaces an existing
        # policy. Source policy files remain unchanged for recovery and audit.
        directory = Path(self.store.state_dir)
        for name, value in self.files.items():
            target = directory / name
            if target.exists():
                MigrationPolicies(self.store, self.zone, self.site, self.source, self.target)
                continue  # Constructor has validated the existing target value.
            descriptor, path = tempfile.mkstemp(prefix='.observability-migration-', dir=directory)
            try:
                with os.fdopen(descriptor, 'w') as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    json.dump(value, stream, sort_keys=True)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(path, target)
                except FileExistsError:
                    # A concurrent creator must be checked through the same
                    # strict loaders, not overwritten with a migration value.
                    MigrationPolicies(self.store, self.zone, self.site, self.source, self.target)
            finally:
                os.unlink(path)
                handle = os.open(directory, os.O_DIRECTORY)
                try:
                    os.fsync(handle)
                finally:
                    os.close(handle)
