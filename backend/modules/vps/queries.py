"""VPS SQL queries; only primitive records and values cross the public repository."""
import hashlib
import json
import time
from sqlalchemy import and_, func, literal, select, insert, update
from platform_backend.infrastructure.trace_jobs import remember
from platform_backend.common.errors import DomainError
from .repository import hosts, jobs, settings, identifier
from platform_backend.infrastructure.pagination import keyset_page
from platform_backend.common.cursors import principal_scope
from . import state_repository as state


def _record(row):
    return None if row is None else dict(row)


def agent_record(store, identity):
    with store.engine.connect() as c:
        return _record(
            c.execute(select(state.agents).where(state.agents.c.id == identity))
            .mappings()
            .first()
        )


def agent_records(store):
    with store.engine.connect() as c:
        return [
            dict(row)
            for row in c.execute(
                select(state.agents).order_by(state.agents.c.id)
            ).mappings()
        ]


def latest_config(store, host_id):
    with store.engine.connect() as c:
        return _record(
            c.execute(
                select(state.configs)
                .where(state.configs.c.host_id == host_id)
                .order_by(state.configs.c.generation.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )


def configuration_records(store, host_id, limit=50):
    with store.engine.connect() as c:
        return [
            dict(row)
            for row in c.execute(
                select(state.configs)
                .where(state.configs.c.host_id == host_id)
                .order_by(state.configs.c.generation.desc())
                .limit(limit)
            ).mappings()
        ]


def observation_records(store, host_id, limit=50):
    with store.engine.connect() as c:
        return [
            dict(row)
            for row in c.execute(
                select(state.observations)
                .where(state.observations.c.host_id == host_id)
                .order_by(state.observations.c.received_at.desc())
                .limit(limit)
            ).mappings()
        ]


def audit_records(store, host_id, limit=50):
    with store.engine.connect() as c:
        return [
            dict(row)
            for row in c.execute(
                select(state.audit_events)
                .where(state.audit_events.c.host_id == host_id)
                .order_by(state.audit_events.c.created_at.desc())
                .limit(limit)
            ).mappings()
        ]


def step_records(store, operation_id, limit=None, deterministic=True):
    query = (
        select(state.step_events)
        .where(state.step_events.c.operation_id == operation_id)
        .order_by(state.step_events.c.created_at)
    )
    if deterministic:
        query = query.order_by(state.step_events.c.id)
    if limit is not None:
        query = query.limit(limit)
    with store.engine.connect() as c:
        return [dict(row) for row in c.execute(query).mappings()]


def metric_observations(store, host_id, low, high):
    with store.engine.connect() as c:
        return [
            dict(row)
            for row in c.execute(
                select(state.observations)
                .where(
                    state.observations.c.host_id == host_id,
                    state.observations.c.received_at >= low,
                    state.observations.c.received_at <= high,
                )
                .order_by(state.observations.c.received_at.desc())
                .limit(1000)
            ).mappings()
        ]


def secret_setting(store, key):
    with store.engine.connect() as c:
        return c.execute(
            select(settings.c.value).where(settings.c.key == key)
        ).scalar_one_or_none()


def create_secret_setting(store, key, value):
    with store.engine.begin() as c:
        c.execute(insert(settings).values(key=key, value=store.encrypt(value)))


def replace_secret_setting(store, key, old, value):
    with store.engine.begin() as c:
        return (
            c.execute(
                update(settings)
                .where(settings.c.key == key, settings.c.value == old)
                .values(value=store.encrypt(value))
            ).rowcount
            == 1
        )


def find_idempotent_job(store, scope):
    with store.engine.connect() as c:
        return _record(
            c.execute(select(jobs).where(jobs.c.idempotency == scope))
            .mappings()
            .first()
        )


def update_agent(store, host_id, **values):
    with store.engine.begin() as c:
        c.execute(
            update(state.agents)
            .where(state.agents.c.host_id == host_id)
            .values(**values)
        )


def cancel_queued_job(store, identity):
    with store.engine.begin() as c:
        return (
            c.execute(
                update(jobs)
                .where(jobs.c.id == identity, jobs.c.status == "queued")
                .values(status="cancelled", updated_at=time.time(), lease_until=0)
            ).rowcount
            == 1
        )


def patch_host_record(store, identity, expected_public, name, public, fields):
    with store.engine.begin() as c:
        changed = (
            c.execute(
                update(hosts)
                .where(hosts.c.id == identity, hosts.c.public == expected_public)
                .values(name=name, public=json.dumps(public), updated_at=time.time())
            ).rowcount
            == 1
        )
        if changed:
            c.execute(
                insert(state.audit_events).values(
                    id=identifier("audit"),
                    host_id=identity,
                    action="vps.updated",
                    actor="administrator",
                    operation_id=None,
                    created_at=time.time(),
                    details=json.dumps({"fields": sorted(fields)}),
                )
            )
        return changed


def replace_credentials(
    store, identity, expected_public, expected_credential, public, credential
):
    with store.engine.begin() as c:
        from .migration_authority import require_host_metadata_authority
        require_host_metadata_authority(c, identity)
        return (
            c.execute(
                update(hosts)
                .where(
                    hosts.c.id == identity,
                    hosts.c.public == expected_public,
                    hosts.c.credential == expected_credential,
                )
                .values(
                    public=json.dumps(public),
                    credential=store.encrypt(credential),
                    updated_at=time.time(),
                )
            ).rowcount
            == 1
        )


def consume_host_key_challenge(
    store,
    identity,
    challenge_id,
    raw,
    expected_public,
    expected_credential,
    public,
    credential,
):
    with store.engine.begin() as c:
        deleted = c.execute(
            settings.delete().where(
                settings.c.key == "hostkey:" + challenge_id, settings.c.value == raw
            )
        )
        if deleted.rowcount != 1:
            raise DomainError("conflict", "Host key challenge already consumed")
        changed = c.execute(
            update(hosts)
            .where(
                hosts.c.id == identity,
                hosts.c.public == expected_public,
                hosts.c.credential == expected_credential,
            )
            .values(
                public=json.dumps(public),
                credential=store.encrypt(credential),
                updated_at=time.time(),
            )
        )
        if changed.rowcount != 1:
            raise DomainError(
                "revision_mismatch",
                "VPS credentials changed during host-key confirmation; retry",
            )


def enqueue_agent_action(store, host_id, action, version, revision, key, *, software_source=None, actor=None):
    kind = "agent." + action
    payload = {"version": version}
    if software_source is not None:
        if action != "upgrade" or version != state.AGENT_VERSION:
            raise DomainError("invalid_input", "Software-only upgrade requires a pinned release")
        payload.update(mode="software-only", sourceSha256=software_source)
    scope = host_id + ":" + kind + ":" + key
    with store.engine.begin() as c:
        if store.engine.dialect.name == "sqlite":
            c.exec_driver_sql("BEGIN IMMEDIATE")
        from .migration_authority import require_host_metadata_authority
        require_host_metadata_authority(c, host_id)
        current = (
            c.execute(
                select(state.agents)
                .where(state.agents.c.host_id == host_id)
                .with_for_update()
            )
            .mappings()
            .one()
        )
        old = (
            c.execute(select(jobs).where(jobs.c.idempotency == scope))
            .mappings()
            .first()
        )
        if old:
            if json.loads(old["input"]) != payload:
                raise DomainError("conflict", "Idempotency payload mismatch")
            return dict(old)
        if revision != f'''"{current['revision']}"''':
            raise DomainError("revision_mismatch", "Agent revision mismatch")
        if (
            current["status"] == "revoked" or current["desired_status"] == "revoked"
        ) and action != "re-enroll":
            raise DomainError("conflict", "Agent revoked; SSH re-enrollment required")
        now = time.time()
        identity = identifier("ctrl_op")
        c.execute(
            insert(jobs).values(
                id=identity,
                host_id=host_id,
                kind=kind,
                status="queued",
                input=json.dumps(payload),
                actor_user_id=actor.user_id if actor and actor.session_id else None,
                actor_session_id=actor.session_id if actor else None,
                result="{}",
                error=None,
                created_at=now,
                updated_at=now,
                lease_until=0,
                owner=None,
                fence=0,
                idempotency=scope,
                input_hash=hashlib.sha256(
                    json.dumps(payload, sort_keys=True).encode()
                ).hexdigest(),
            )
        )
        remember(c, identity)
        c.execute(
            update(state.agents)
            .where(state.agents.c.host_id == host_id)
            .values(
                revision=current["revision"] + 1,
                desired_version=version if action in ("upgrade","re-enroll") else current["desired_version"],
                desired_status="revoked"
                if action == "revoke"
                else current["desired_status"],
            )
        )
        job = dict(
            c.execute(select(jobs).where(jobs.c.id == identity)).mappings().one()
        )
        c.execute(
            insert(state.audit_events).values(
                id=identifier("audit"),
                host_id=host_id,
                action=kind,
                actor="administrator",
                operation_id=identity,
                created_at=now,
                details=json.dumps({**payload, **({"actorUserId": actor.user_id} if actor else {})}),
            )
        )
    return job


def enqueue_configuration(store, id, payload, if_match, idempotency_key):
    scope = id + ":vps.configure:" + idempotency_key
    with store.engine.begin() as c:
        if store.engine.dialect.name == "sqlite":
            c.exec_driver_sql("BEGIN IMMEDIATE")
        from .migration_authority import require_host_metadata_authority
        require_host_metadata_authority(c, id)
        current = (
            c.execute(
                select(state.agents)
                .where(state.agents.c.host_id == id)
                .with_for_update()
            )
            .mappings()
            .one()
        )
        previous = (
            c.execute(select(jobs).where(jobs.c.idempotency == scope))
            .mappings()
            .first()
        )
        if previous:
            if json.loads(previous["input"]) != payload:
                raise DomainError("conflict", "Idempotency payload mismatch")
            job = dict(previous)
        else:
            if (
                current["status"] == "revoked"
                or current.get("desired_status") == "revoked"
            ):
                raise DomainError("conflict", "Agent is revoked")
            if if_match != f'''"{current['revision']}"''':
                raise DomainError("revision_mismatch", "Agent revision mismatch")
            now = time.time()
            identity = identifier("ctrl_op")
            c.execute(
                insert(jobs).values(
                    id=identity,
                    host_id=id,
                    kind="vps.configure",
                    status="queued",
                    input=json.dumps(payload),
                    result="{}",
                    error=None,
                    created_at=now,
                    updated_at=now,
                    lease_until=0,
                    owner=None,
                    fence=0,
                    idempotency=scope,
                    input_hash=hashlib.sha256(
                        json.dumps(payload, sort_keys=True).encode()
                    ).hexdigest(),
                )
            )
            remember(c, identity)
            c.execute(
                update(state.agents)
                .where(state.agents.c.host_id == id)
                .values(revision=current["revision"] + 1)
            )
            c.execute(
                insert(state.audit_events).values(
                    id=identifier("audit"),
                    host_id=id,
                    action="configuration.requested",
                    actor="administrator",
                    operation_id=identity,
                    created_at=now,
                    details=json.dumps(state.sanitize(payload)),
                )
            )
            job = dict(
                c.execute(select(jobs).where(jobs.c.id == identity)).mappings().one()
            )
    return job


def operation_page(store, filters, cursor, limit, *, summary=False, principal=None):
    # List cards never need command input. Summaries also avoid transferring
    # potentially large execution results from PostgreSQL merely to discard them.
    omitted = {'input'} | ({'result'} if summary else set())
    query = select(*(literal('{}').label(c.name) if c.name in omitted else c
                     for c in jobs.c))
    if filters.get("kind") != "vps.observe":
        query = query.where(
            ~and_(
                jobs.c.kind == "vps.observe",
                func.coalesce(jobs.c.idempotency, "").like("%:vps.observe:scheduled-%"),
            )
        )
    for name, column in [
        ("vpsId", jobs.c.host_id),
        ("targetId", jobs.c.host_id),
        ("kind", jobs.c.kind),
        ("status", jobs.c.status),
    ]:
        if filters.get(name) is not None:
            query = query.where(column == filters[name])
    if filters.get("targetType") not in (None, "vps"):
        query = query.where(False)
    return keyset_page(
        store, query, jobs.c.created_at, jobs.c.id, filters, cursor, limit,
        purpose="vps.operations", scope=principal_scope(principal)
    )


def audit_page(store, filters, cursor, limit):
    query = select(state.audit_events)
    for key, column in [
        ("targetId", state.audit_events.c.host_id),
        ("action", state.audit_events.c.action),
        ("actorKind", state.audit_events.c.actor),
    ]:
        if filters.get(key) is not None:
            query = query.where(column == filters[key])
    if filters.get("actorUserId"):
        query = query.where(False)
    if filters.get("fromAt") is not None:
        query = query.where(state.audit_events.c.created_at >= filters["fromAt"])
    if filters.get("toAt") is not None:
        query = query.where(state.audit_events.c.created_at <= filters["toAt"])
    return keyset_page(
        store,
        query,
        state.audit_events.c.created_at,
        state.audit_events.c.id,
        filters,
        cursor,
        limit,
        purpose="vps.audit",
    )


def persist_observation_receipt(store, host, job, result):
    with store.engine.begin() as connection:
        owned = connection.execute(
            select(jobs.c.id)
            .where(
                jobs.c.id == job["id"],
                jobs.c.owner == job["owner"],
                jobs.c.fence == job["fence"],
                jobs.c.status == "running",
                jobs.c.lease_until >= store.lease_time(connection),
            )
            .with_for_update()
        ).first()
        if owned:
            write_snapshot(store, connection, host, result)


def write_snapshot(store, connection, host, result):
    # VPN/enrollment authority locks the host before its agent. Observations
    # must follow the same order: agent-first followed by UPDATE hosts forms
    # a real deadlock with a reader holding the host and waiting for the agent.
    # No key columns change: NO KEY UPDATE still excludes authority SHARE and
    # metadata writers, while allowing FK KEY SHARE from an agent receipt's
    # observation INSERT (that receipt may already hold the agent row).
    # Keep every stale-identity/generation/revocation/CAS guard below.
    connection.execute(
        select(hosts.c.id).where(hosts.c.id == host["id"]).with_for_update(key_share=True)
    ).scalar_one()
    current = (
        connection.execute(
            select(state.agents)
            .where(state.agents.c.host_id == host["id"])
            .with_for_update()
        )
        .mappings()
        .one()
    )
    received = result.get("agent", {})
    generation = received.get("configGeneration")
    obsolete = (
        received.get("identity") == current["remote_identity"]
        and type(generation) is int
        and (generation < current["applied_generation"])
    )
    if obsolete or "revoked" in (current["status"], current["desired_status"]):
        return
    changed = connection.execute(
        update(hosts)
        .where(
            hosts.c.id == host["id"],
            hosts.c.status == "ready",
            hosts.c.credential == host["credential"],
            hosts.c.observation == host["observation"],
        )
        .values(
            observation=json.dumps(result),
            updated_at=store.lease_time(connection),
        )
    )
    if changed.rowcount:
        state.observe_agent(store, host["id"], result, connection=connection)


def operation_steps_map(store, operation_ids):
    ids = tuple(dict.fromkeys(operation_ids))
    if not ids:
        return {}
    with store.engine.connect() as c:
        events = c.execute(select(state.step_events).where(
            state.step_events.c.operation_id.in_(ids)).order_by(
                state.step_events.c.created_at, state.step_events.c.id)).mappings().all()
    grouped = {identity: [] for identity in ids}
    for event in events:
        grouped[event['operation_id']].append(event)
    return {identity: state.collapse_steps(rows) for identity, rows in grouped.items()}


def host_projects_map(store, host_ids):
    from .repository import host_projects
    ids = tuple(dict.fromkeys(host_ids))
    result = {identity: [] for identity in ids}
    if ids:
        with store.engine.connect() as c:
            for host, project in c.execute(select(host_projects.c.host_id,
                    host_projects.c.project_id).where(host_projects.c.host_id.in_(ids))):
                result[host].append(project)
    return result


def host_read_context(store, host_ids, project_ids=None):
    """Bounded UI projection. No enrollment, row locks or writes on a GET."""
    ids = tuple(dict.fromkeys(host_ids))
    result = {'projects': project_ids if project_ids is not None else host_projects_map(store, ids),
              'agents': {}, 'terminal': {}, 'operations': {}}
    if not ids:
        return result
    configured = select(state.configs.c.encrypted_spec).where(
        state.configs.c.host_id == hosts.c.id).order_by(
            state.configs.c.generation.desc()).limit(1).correlate(hosts).scalar_subquery()
    last_job = select(jobs.c.id).where(jobs.c.host_id == hosts.c.id,
        jobs.c.kind != 'vps.observe').order_by(jobs.c.created_at.desc(),
            jobs.c.id.desc()).limit(1).correlate(hosts).scalar_subquery()
    with store.engine.connect() as c:
        result['agents'] = {row['host_id']: dict(row) for row in c.execute(
            select(state.agents.c.host_id, state.agents.c.status, state.agents.c.desired_status)
            .where(state.agents.c.host_id.in_(ids))).mappings()}
        for host, spec, operation in c.execute(select(hosts.c.id, configured, last_job)
                .where(hosts.c.id.in_(ids))):
            result['terminal'][host] = spec is None or store.decrypt(spec).get(
                'agent', {}).get('terminalEnabled', False)
            result['operations'][host] = operation
    return result
