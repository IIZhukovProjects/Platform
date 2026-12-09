"""Short shared sampling leases; telemetry reads do not create user operations."""

from uuid import uuid4
from sqlalchemy import Column, Table, String, Float, Integer, ForeignKey, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from platform_backend.infrastructure.database import metadata
from platform_backend.modules.vps.repository import metrics_relay_hosts, metrics_agent_authority

relays = Table('observability_host_relays', metadata,
    Column('host_id', ForeignKey('control_hosts.id', ondelete='CASCADE'), primary_key=True),
    Column('zone_id', ForeignKey('observability_zones.id'), nullable=False),
    Column('next_at', Float, nullable=False), Column('lease_until', Float, nullable=False),
    Column('token', String), Column('active', Integer, nullable=False, default=0),
    Column('observed_at', Float), Column('accepted_at', Float),
    Column('gateway_id', String), Column('last_error', String))

INTERVAL, LEASE = 30, 90


class HostRelayRepository:
    def __init__(self, store):
        self.store = store

    def claim(self):
        from .repository import collectors
        from .monitoring_repository import monitoring
        from .models import MonitoringConfiguration
        with self.store.engine.begin() as c:
            if c.dialect.name == 'sqlite':
                c.exec_driver_sql('BEGIN IMMEDIATE')
            now = self.store.lease_time(c)
            config = next((v for raw in c.scalars(select(monitoring.c.payload))
                           if (v := MonitoringConfiguration.model_validate_json(raw)).enabled), None)
            if config is None:
                return None
            old = {r['host_id']: dict(r) for r in c.execute(select(relays)).mappings()}
            configured = {r['host_id']: r for r in c.execute(select(collectors)).mappings()}
            targets = sorted(metrics_relay_hosts(self.store, c),
                             key=lambda h: old.get(h['id'], {}).get('next_at', 0))
            for host in targets:
                row = old.get(host['id'])
                collector = configured.get(host['id'])
                if collector and not collector['enabled']:
                    continue
                if row and (row['next_at'] > now or row['lease_until'] > now):
                    continue
                authority = metrics_agent_authority(self.store, host['id'], c)
                if authority is None:
                    continue
                zone = collector['zone_id'] if collector else config.zoneId
                insert = sqlite_insert if c.dialect.name == 'sqlite' else pg_insert
                c.execute(insert(relays).values(host_id=host['id'], zone_id=zone,
                    next_at=0, lease_until=0, active=0).on_conflict_do_nothing())
                token = uuid4().hex
                claimed = c.execute(update(relays).where(relays.c.host_id == host['id'],
                    relays.c.next_at <= now, relays.c.lease_until <= now)
                    .values(token=token, zone_id=zone, lease_until=now + LEASE, next_at=now + LEASE))
                if claimed.rowcount:
                    return dict(host=host, zone=zone, token=token, authority=authority, started=now)
        return None

    def check(self, lease):
        from platform_backend.modules.vps.repository import hosts
        from .repository import collectors
        from .monitoring_repository import MonitoringRepository
        with self.store.engine.connect() as c:
            now = self.store.lease_time(c)
            row = c.execute(select(relays).where(relays.c.host_id == lease['host']['id'])).mappings().first()
            host = c.execute(select(hosts).where(hosts.c.id == lease['host']['id'])).mappings().first()
            collector = c.execute(select(collectors).where(collectors.c.host_id == lease['host']['id'])).mappings().first()
            if (row is None or row['token'] != lease['token'] or row['lease_until'] <= now
                    or host is None or host['status'] != 'ready'
                    or host['credential'] != lease['host']['credential']
                    or host['public'] != lease['host']['public']
                    or metrics_agent_authority(self.store, host['id'], c) != lease['authority']
                    or collector and (not collector['enabled'] or collector['zone_id'] != lease['zone'])):
                raise ValueError('Host metrics authority or lease changed')
        # Release the DB connection before this independent repository read.
        config = MonitoringRepository(self.store).get(lease['zone'])
        if config is None or not config.enabled:
            raise ValueError('Monitoring collection was disabled')

    def finish(self, lease, *, observed=None, gateway=None, error=None):
        with self.store.engine.begin() as c:
            now = self.store.lease_time(c)
            active = c.scalar(select(relays.c.active).where(relays.c.host_id == lease['host']['id']))
            values = dict(token=None, lease_until=0, next_at=now + INTERVAL, last_error=error)
            if error is None:
                values.update(active=1, observed_at=observed, accepted_at=now, gateway_id=gateway)
            result = c.execute(update(relays).where(relays.c.host_id == lease['host']['id'],
                relays.c.token == lease['token'], relays.c.lease_until > now).values(**values))
            if result.rowcount and error is None and not active:
                from .repository import CollectorRepository
                CollectorRepository(self.store).relay_handoff(lease['host']['id'], c)
            return bool(result.rowcount)

    def active_hosts(self):
        with self.store.engine.connect() as c:
            assigned = {h['id'] for h in metrics_relay_hosts(self.store, c)}
            return set(c.scalars(select(relays.c.host_id).where(relays.c.active == 1))) & assigned

    def status(self, host_id):
        with self.store.engine.connect() as c:
            row = c.execute(select(relays).where(relays.c.host_id == host_id)).mappings().first()
        return {key: row[key] for key in ('active', 'observed_at', 'accepted_at', 'gateway_id', 'last_error')} if row else None
