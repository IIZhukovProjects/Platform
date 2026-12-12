"""Fence native DNS and monitoring while adding storage to an existing zone."""

from sqlalchemy import and_, insert, or_, select

from platform_backend.common.errors import DomainError


_KEY_PREFIX = 'observability-storage-recovery:'
_PAUSED_JOBS = (
    'observability.dns',
    'observability.monitoring',
    'observability.monitoring-host',
    'observability.telegram-delivery',
    'observability.collector',
)


def lock_placement(connection, *, in_sqlite_write=False):
    if connection.dialect.name == 'sqlite':
        if not in_sqlite_write:
            connection.exec_driver_sql('BEGIN IMMEDIATE')
    else:
        connection.exec_driver_sql('SELECT pg_advisory_xact_lock(721422)')


def storage_recovery_only(connection, zone_id=None):
    from platform_backend.modules.vps.repository import settings

    match = (settings.c.key.startswith(_KEY_PREFIX, autoescape=True) if zone_id is None
             else settings.c.key == _KEY_PREFIX + zone_id)
    return connection.scalar(select(settings.c.key).where(match).limit(1)) is not None


def is_staged(store, zone_id=None, *, before_execution=False):
    with store.engine.begin() as connection:
        if before_execution:
            # A worker's claim is already committed before it can acquire this
            # lock. Admission either sees that claim or this worker sees the gate.
            lock_placement(connection)
        return storage_recovery_only(connection, zone_id)


def collector_paused(connection, zone_id, host_id):
    from .repository import deployments

    return storage_recovery_only(connection, zone_id) and connection.scalar(
        select(deployments.c.id).where(deployments.c.zone_id == zone_id, deployments.c.host_id == host_id),
    ) is None


def stage_storage_recovery(connection, zone_id):
    """Called under the placement lock in the same transaction as the zone CAS."""
    from platform_backend.modules.vps.repository import jobs, settings

    # A worker may have submitted native work before a timeout, retry or lease
    # loss. Controller failure/cancellation does not prove that native work stopped.
    # A later successful attempt also cannot attest to every earlier attempt.
    unclaimed = and_(jobs.c.fence == 0, jobs.c.status.in_(('queued', 'cancelled')))
    acknowledged = and_(jobs.c.fence == 1, jobs.c.status == 'succeeded')
    blockers = list(connection.execute(
        select(jobs.c.id, jobs.c.host_id, jobs.c.kind, jobs.c.status, jobs.c.fence)
        .where(
            jobs.c.kind.in_(_PAUSED_JOBS),
            or_(jobs.c.status.is_(None), jobs.c.fence.is_(None), ~(unclaimed | acknowledged)),
        )
        .order_by(jobs.c.created_at.desc(), jobs.c.id.desc()).limit(11),
    ).mappings())
    if blockers:
        details = ', '.join(
            f"{row['id']} ({row['host_id']}, {row['kind']}, {row['status']}, attempt {row['fence']})"
            for row in blockers[:10]
        )
        suffix = ' and other jobs' if len(blockers) > 10 else ''
        raise DomainError(
            'conflict',
            f'DNS, native monitoring or collector operations lack settled native outcomes: {details}{suffix}',
        )

    # Keep the policy outside the strictly validated zone JSON so older readers
    # can continue to serve status and telemetry during a component rollout.
    connection.execute(insert(settings).values(key=_KEY_PREFIX + zone_id, value='true'))


def require_native_monitoring_writable(connection, zone_id):
    lock_placement(connection)
    if storage_recovery_only(connection, zone_id):
        raise DomainError('conflict', 'Native monitoring is held during storage-only recovery')


def staged_operation(zone_id=None):
    result = {'superseded': True, 'reason': 'storage-recovery-only'}
    if zone_id is not None:
        result['zoneId'] = zone_id
    return result
