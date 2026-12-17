"""Exact approved DNS-only publication; no generic host/network apply."""
import hashlib
import json
import time
from types import SimpleNamespace
from sqlalchemy import select, insert, update, delete
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.modules.vps.repository import settings, hosts, jobs, identifier, audit
from platform_backend.modules.vps.state_repository import agents, configs
from platform_backend.modules.vps.projections import public_spec
from .dns import RECORDS_KEY, site_dns_name

PREFIX = 'observability-dns-migration:'
CAPABILITY = 'observability-dns-patch-v1'


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def normalized(spec):
    from agent.src.modules.configuration import HostConfiguration
    return HostConfiguration.model_validate(spec).model_dump(mode='json')


def busy(connection, hub):
    return connection.scalar(select(jobs.c.id).where(jobs.c.host_id == hub,
        jobs.c.status.in_(('queued', 'running', 'needs_attention'))).limit(1))


class SiteDNS:
    def __init__(self, runtime):
        self.runtime, self.store = runtime, runtime.store

    def plan(self, zone, source, target):
        network = self.store.network()
        name = site_dns_name(zone['id'], self.runtime.record(zone, source)['site'], network)
        owned, records = network.get(RECORDS_KEY, {}), network.get('dns_records', {})
        if name not in owned and name not in records:
            return None
        old, new = self.store.host(source)['mesh_ip'], self.store.host(target)['mesh_ip']
        if owned.get(name) != old or records.get(name) != old or name in network.get('dns_record_owners', {}):
            raise DomainError('conflict', 'Observability DNS source ownership is ambiguous')
        hub = (network.get('hub_host') or {}).get('id')
        host = self.store.host(hub) if hub else None
        with self.store.engine.connect() as c:
            agent = c.execute(select(agents).where(agents.c.host_id == hub)).mappings().first()
            version = c.execute(select(configs).where(configs.c.host_id == hub).order_by(configs.c.generation.desc()).limit(1)).mappings().first()
            if busy(c, hub) or c.scalar(select(settings.c.key).where(settings.c.key == PREFIX + str(hub))):
                raise DomainError('conflict', 'Settle existing DNS hub control operations before migration')
        if (not host or host['status'] != 'ready' or host['mesh_ip'] != network.get('mesh_hub_ip')
                or not agent or agent['status'] != 'ready' or agent['desired_status'] == 'revoked'
                or not agent['remote_identity'] or agent['desired_generation'] != agent['applied_generation'] or not version):
            raise DomainError('conflict', 'Observability DNS needs a configured ready hub identity')
        client = AgentTasks(self.store).client(hub)
        try:
            caps = client.request('GET', '/v1/data/capabilities')
            if CAPABILITY not in caps.get('features', ()):
                raise DomainError('unavailable', 'Upgrade DNS hub for narrow observability publication')
            proof = client.request('GET', '/v1/data/observability-dns-proof')
        finally:
            client.close()
        spec = normalized(self.store.decrypt(version['encrypted_spec']))
        if (proof.get('hostId') != hub or proof.get('generation') != version['generation']
                or proof.get('configurationHash') != digest(spec) or proof.get('recordsHash') != digest(spec['dns']['records'])
                or spec['dns']['records'] != records):
            raise DomainError('revision_mismatch', 'DNS hub source configuration differs from controller')
        return {'hubId': hub, 'agentIdentity': agent['remote_identity'], 'hubMeshIp': host['mesh_ip'],
            'zoneId': zone['id'], 'expectedRecordsHash': proof['recordsHash'], 'expectedProof': proof,
            'changes': [{'name': name, 'old': old, 'new': new}]}

    def authority(self, connection, grant, parent):
        plan = self.runtime.parent_authority(connection, parent['id'], parent['sourceVpsId'], parent['targetVpsId'])
        if plan is not None and not any(item.get('kind') == 'observability' and item.get('payload', {}).get('dnsPublication') == grant for item in plan['items']):
            raise DomainError('forbidden', 'DNS publication differs from the original approved plan')

    def prepare(self, grant, parent):
        with self.store.engine.begin() as c:
            self.authority(c, grant, parent)
            hub = grant['hubId']
            node = c.execute(select(hosts).where(hosts.c.id == hub).with_for_update()).mappings().one()
            if node['status'] != 'ready' or node['mesh_ip'] != grant['hubMeshIp'] or busy(c, hub):
                raise DomainError('conflict', 'Approved DNS hub is busy or changed')
            agent = c.execute(select(agents).where(agents.c.host_id == hub).with_for_update()).mappings().one()
            version = c.execute(select(configs).where(configs.c.host_id == hub).order_by(configs.c.generation.desc()).limit(1)).mappings().one()
            marker = c.scalar(select(settings.c.value).where(settings.c.key == PREFIX + hub).with_for_update())
            if agent['remote_identity'] != grant['agentIdentity'] or agent['status'] != 'ready' or agent['desired_status'] == 'revoked':
                raise DomainError('revision_mismatch', 'DNS hub identity changed')
            spec = normalized(self.store.decrypt(version['encrypted_spec']))
            if marker:
                value = json.loads(marker)
                if value['parent'] != parent['id'] or value['grantHash'] != digest(grant) or value['configurationHash'] != digest(spec):
                    raise DomainError('conflict', 'DNS configuration is owned by another operation')
                return value
            if digest(spec) != grant['expectedProof']['configurationHash'] or agent['desired_generation'] != grant['expectedProof']['generation'] or agent['applied_generation'] != agent['desired_generation']:
                raise DomainError('revision_mismatch', 'DNS hub generation changed after planning')
            for change in grant['changes']:
                if spec['dns']['records'].get(change['name']) != change['old']:
                    raise DomainError('revision_mismatch', 'Approved DNS record changed')
                spec['dns']['records'][change['name']] = change['new']
            spec['generation'] = version['generation'] + 1
            value = {'parent': parent['id'], 'zoneId': grant['zoneId'], 'grantHash': digest(grant),
                'generation': spec['generation'], 'configurationHash': digest(spec)}
            c.execute(insert(settings).values(key=PREFIX + hub, value=json.dumps(value)))
            c.execute(insert(configs).values(id=identifier('vcfg'), host_id=hub, generation=spec['generation'],
                public_spec=json.dumps(public_spec(spec)), encrypted_spec=self.store.encrypt(spec), created_at=time.time()))
            c.execute(update(agents).where(agents.c.host_id == hub).values(desired_generation=spec['generation'], revision=agent['revision'] + 1))
            return value

    def advance(self, grant, parent, step, transfer):
        if grant is None or step.get('dnsPublished') is True:
            return True
        self.runtime.check()
        receipt_key = 'observability-dns-receipt:' + parent['id'] + ':' + grant['zoneId']
        with self.store.engine.connect() as c:
            saved = c.scalar(select(settings.c.value).where(settings.c.key == receipt_key))
        if saved and json.loads(saved)['grantHash'] == digest(grant):
            network = self.store.network()
            if any(network.get(key, {}).get(change['name']) != change['new'] for change in grant['changes'] for key in ('dns_records', RECORDS_KEY)):
                raise DomainError('revision_mismatch', 'Published DNS metadata changed after acknowledgement')
            step['dnsPublished'] = True
            return True
        desired = self.prepare(grant, parent)
        receipt = self.runtime.transport.task(SimpleNamespace(vpsId=grant['hubId'], instanceId='obs-dns-' + grant['zoneId']),
            'patch-observability-dns', {'expectedProof': grant['expectedProof'], 'changes': grant['changes'],
                'zoneId': grant['zoneId'], 'desiredGeneration': desired['generation'], 'desiredConfigurationHash': desired['configurationHash']},
            transfer + ':dns', desired['generation'])
        if receipt is None:
            return False
        if (receipt.get('applied') is not True or receipt.get('hostId') != grant['hubId'] or receipt.get('generation') != desired['generation']
                or receipt.get('configurationHash') != desired['configurationHash']):
            raise DomainError('conflict', 'DNS-only publication lacks an exact applied receipt')
        with self.store.engine.begin() as c:
            self.authority(c, grant, parent)
            c.execute(select(hosts.c.id).where(hosts.c.id == grant['hubId']).with_for_update()).one()
            row = c.execute(select(settings).where(settings.c.key == 'network').with_for_update()).mappings().one()
            network = self.store.decrypt(row['value'])
            for change in grant['changes']:
                for key in ('dns_records', RECORDS_KEY):
                    if network.get(key, {}).get(change['name']) not in (change['old'], change['new']):
                        raise DomainError('revision_mismatch', 'DNS metadata changed during publication')
                    network[key][change['name']] = change['new']
            spec = self.store.decrypt(c.scalar(select(configs.c.encrypted_spec).where(configs.c.host_id == grant['hubId'], configs.c.generation == desired['generation'])))
            if digest(spec) != desired['configurationHash']:
                raise DomainError('revision_mismatch', 'DNS desired proof changed')
            network.setdefault('host_specs', {})[grant['hubId']] = spec
            network.setdefault('host_generations', {})[grant['hubId']] = desired['generation']
            changed = c.execute(update(settings).where(settings.c.key == 'network', settings.c.revision == row['revision']).values(value=self.store.encrypt(network), revision=row['revision'] + 1))
            if changed.rowcount != 1:
                raise DomainError('revision_mismatch', 'DNS metadata CAS failed')
            c.execute(update(agents).where(agents.c.host_id == grant['hubId'], agents.c.desired_generation == desired['generation']).values(applied_generation=desired['generation']))
            c.execute(delete(settings).where(settings.c.key == PREFIX + grant['hubId']))
            c.execute(insert(settings).values(key=receipt_key, value=json.dumps({'grantHash': digest(grant), 'configurationHash': desired['configurationHash']})))
            audit(self.store, grant['hubId'], 'observability.dns.migrated', operation_id=parent['id'], details={'zoneId': grant['zoneId']}, connection=c)
        step['dnsPublished'] = True
        return True
