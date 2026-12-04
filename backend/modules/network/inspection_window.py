"""Bounded overlapping inspections of one unchanged immutable parent.

This never issues traffic authority. Parent, scope, job identity and original
receipt deadlines remain the caller's responsibility. The parent row must stay
locked through admission so concurrent creators cannot overfill the window.
"""
import json
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.repository import jobs

ACTIVE = frozenset(('queued','running','retrying','pending','cancel_requested'))
LIMIT = 2


def capability():
    return {'protocol':'overlapping-inspections-v1','maxPending':LIMIT}


def _activity(connection,probe):
    if 'operations' in probe:
        operations=json.loads(probe['operations'])
        ids=[o['operationId'] for o in operations]
        complete=len(json.loads(probe['acks']))==len(ids)
    else:
        ids=[probe['job_id']]
        complete=bool(json.loads(probe['ack']))
    # Do not invert the dispatcher's job -> parent lock order. These are
    # availability hints, never traffic grants. Creators serialize on the
    # parent; terminal outcomes can only release a slot or invalidate an older
    # result, and every dispatch/ACK rechecks this same window.
    states=list(connection.scalars(select(jobs.c.status).where(
        jobs.c.id.in_(ids))))
    if not ids or len(set(ids))!=len(ids) or len(states)!=len(ids):
        raise DomainError('conflict','Inspection job provenance is unavailable')
    active=not complete and any(status in ACTIVE for status in states)
    pending=(active and not complete and all(status in ACTIVE or status=='succeeded' for status in states))
    return active,pending


def admit(connection,table,parent_column,parent_id,now):
    probes=connection.execute(select(table).where(parent_column==parent_id,
        table.c.expires_at>now).order_by(table.c.sequence.desc())).mappings()
    count=0
    for probe in probes:
        active,_=_activity(connection,probe)
        count+=int(active)
        if count>=LIMIT:raise DomainError('conflict','Inspection window is full')


def authorize(connection,table,parent_column,parent_id,probe_id,now):
    latest=list(connection.execute(select(table).where(parent_column==parent_id)
        .order_by(table.c.sequence.desc()).limit(LIMIT)).mappings())
    if latest and latest[0]['id']==probe_id:return
    if (len(latest)==LIMIT and latest[1]['id']==probe_id
            and latest[0]['expires_at']>now):
        _,pending=_activity(connection,latest[0])
        if pending:return
    raise DomainError('conflict','Inspection expired or was superseded')
