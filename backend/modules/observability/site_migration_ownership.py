"""Observability evacuation admission and placement CAS under parent authority.

Holds survive failures. Only their owning migration may release them; failed
migration recovery never resumes a second writer implicitly.
"""
import hashlib
import json
from sqlalchemy import select, insert, update, delete, and_, or_, not_
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.repository import settings
from . import recovery_staging
from .repository import zones, deployments, signing_keys

PREFIX = 'observability-site-migration:'


def held(connection, zone=None):
    from .migration_fence import zone_frozen
    if zone_frozen(connection, zone):
        return True
    query = select(settings.c.key, settings.c.value).where(settings.c.key == PREFIX + zone) if zone else select(settings.c.key, settings.c.value).where(settings.c.key.startswith(PREFIX, autoescape=True))
    rows = list(connection.execute(query).mappings())
    if not rows:
        return False
    from importlib.util import find_spec
    owner = None
    if find_spec('platform_backend.modules.vps.migration_authority') is not None:
        from platform_backend.modules.vps.migration_authority import current_migration
        owner = current_migration()
    for row in rows:
        try:
            parent = json.loads(row['value'])['parent']
        except (ValueError, KeyError, TypeError):
            return True
        if owner is None or parent != owner:
            return True
    return False


def reject(connection, zone=None):
    if held(connection, zone):
        raise DomainError('conflict', 'Observability placement is held by a VPS migration')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


class SiteOwnership:
    def __init__(self, store, authority):
        self.store, self.authority = store, authority

    def acquire(self, parent, expected):
        zone = expected['id']
        with self.store.engine.begin() as c:
            recovery_staging.lock_placement(c)
            self.authority(c, parent['id'], parent['sourceVpsId'], parent['targetVpsId'])
            raw = c.scalar(select(settings.c.value).where(settings.c.key == PREFIX + zone))
            if raw:
                value = json.loads(raw)
                if value['parent'] != parent['id']:
                    raise DomainError('conflict', 'Observability zone is already migrating')
                return value
            current = c.scalar(select(zones.c.payload).where(zones.c.id == zone))
            if current is None or json.loads(current) != expected:
                raise DomainError('revision_mismatch', 'Observability placement changed after planning')
            recovery_staging.reject_blockers(recovery_staging.admission_blockers(c, lock=True))
            from platform_backend.modules.vps.repository import jobs
            safe = or_(and_(jobs.c.fence == 0, jobs.c.status.in_(('queued', 'cancelled'))),
                       and_(jobs.c.fence == 1, jobs.c.status == 'succeeded'))
            unsettled = c.scalar(select(jobs.c.id).where(jobs.c.kind == 'observability.deploy',
                or_(jobs.c.fence.is_(None), jobs.c.status.is_(None), not_(safe))).limit(1))
            if unsettled:
                raise DomainError('conflict', 'Existing observability deployment lacks a settled native outcome')
            records = [dict(r) for r in c.execute(select(deployments).where(deployments.c.zone_id == zone)).mappings()]
            value = {'parent': parent['id'], 'zoneDigest': digest(expected), 'deploymentDigest': digest(records), 'adopted': False}
            c.execute(insert(settings).values(key=PREFIX + zone, value=json.dumps(value)))
            return value

    def adopt_site(self, parent, expected, site, mesh_ip, failure_domain, proof):
        """Preserve deployment ID/credential and signing-key records unchanged.

        Caller must supply the native isolated-reader receipt after full archive
        verification. Monitoring/evaluator adoption requires separate state copy.
        """
        if proof.get('ready') is not True or proof.get('ingestionStarted') is not False:
            raise DomainError('conflict', 'Isolated native readiness receipt is required')
        zone = expected['id']
        with self.store.engine.begin() as c:
            recovery_staging.lock_placement(c)
            self.authority(c, parent['id'], parent['sourceVpsId'], parent['targetVpsId'])
            raw = c.scalar(select(settings.c.value).where(settings.c.key == PREFIX + zone))
            hold = json.loads(raw) if raw else None
            if not hold or hold['parent'] != parent['id']:
                raise DomainError('conflict', 'Observability migration hold is missing')
            if hold['adopted']:
                return
            current = c.scalar(select(zones.c.payload).where(zones.c.id == zone))
            records = [dict(r) for r in c.execute(select(deployments).where(deployments.c.zone_id == zone)).mappings()]
            if (digest(json.loads(current)) != hold['zoneDigest'] or digest(records) != hold['deploymentDigest']):
                raise DomainError('revision_mismatch', 'Observability placement changed while held')
            record = next((r for r in records if r['site'] == site), None)
            if not record or record['host_id'] != parent['sourceVpsId'] or expected[site]['vpsId'] != parent['sourceVpsId']:
                raise DomainError('conflict', 'Source observability site no longer matches migration')
            other = 'recovery' if site == 'primary' else 'primary'
            if expected.get(other) and (expected[other]['vpsId'] == parent['targetVpsId'] or expected[other]['failureDomain'] == failure_domain):
                raise DomainError('conflict', 'Destination would collapse observability failure domains')
            value = dict(expected)
            value[site] = {'vpsId': parent['targetVpsId'], 'failureDomain': failure_domain}
            value['revision'] = expected.get('revision', 1) + 1
            c.execute(update(zones).where(zones.c.id == zone).values(payload=json.dumps(value)))
            c.execute(update(deployments).where(deployments.c.id == record['id']).values(
                host_id=parent['targetVpsId'], mesh_ip=mesh_ip, generation=record['generation'] + 1, job_id=None))
            hold['adopted'] = True
            c.execute(update(settings).where(settings.c.key == PREFIX + zone).values(value=json.dumps(hold)))

    def release(self, parent, zone):
        with self.store.engine.begin() as c:
            recovery_staging.lock_placement(c)
            self.authority(c, parent['id'], parent['sourceVpsId'], parent['targetVpsId'])
            raw = c.scalar(select(settings.c.value).where(settings.c.key == PREFIX + zone))
            if raw:
                hold = json.loads(raw)
                if hold['parent'] != parent['id'] or not hold['adopted']:
                    raise DomainError('conflict', 'Only adopted migration ownership can be released')
                c.execute(delete(settings).where(settings.c.key == PREFIX + zone))


def existing_signing_key(store, zone):
    with store.engine.connect() as c:
        encrypted = c.scalar(select(signing_keys.c.credential).where(signing_keys.c.zone_id == zone))
    if encrypted is None:
        raise DomainError('conflict', 'Existing observability signing identity is required before migration')
    try:
        import re
        key = store.decrypt(encrypted)['key']
        if not isinstance(key, str) or not re.fullmatch(r'[a-f0-9]{64}', key):
            raise ValueError()
    except Exception:
        raise DomainError('conflict', 'Existing observability signing identity is invalid') from None
    return key
