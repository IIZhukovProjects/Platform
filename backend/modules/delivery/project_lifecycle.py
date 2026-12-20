"""Project-wide admission for the existing environment lifecycle jobs."""

import time

from sqlalchemy import Column, Float, String, select

from platform_backend.common.errors import DomainError
from platform_backend.modules.projects.repository import (
    applications,
    environments as catalog_environments,
)

from .management import fingerprint
from .repository import Records, environments, jobs, table
from .suspension import plan, queue_resumption, queue_suspension
from .undeploy import require_admin

batches = table(
    "project_lifecycle_batches",
    Column("project", String, nullable=False, index=True),
    Column("created", Float, nullable=False),
)


def active_projects(service, actor):
    """Read one boolean per accessible project without returning delivery metadata."""
    from sqlalchemy import JSON, cast, func

    with service.repository.engine.connect() as connection:
        if connection.dialect.name == "postgresql":
            active = (
                func.json_typeof(cast(environments.c.payload, JSON)["active"])
                == "object"
            )
        else:
            active = func.json_type(environments.c.payload, "$.active") == "object"
        active_ids = connection.scalars(
            select(applications.c.project_id)
            .join(
                catalog_environments,
                catalog_environments.c.application_id == applications.c.id,
            )
            .join(environments, environments.c.id == catalog_environments.c.id)
            .where(active)
            .distinct()
        )
        return [
            project_id
            for project_id in active_ids
            if actor.allows("project.read", [project_id])
            and actor.allows("application.read", [project_id])
        ]


def _targets(service, records, project):
    connection = records.connection
    service.catalog.one("projects", project, connection=connection)
    result = []
    for app in service.catalog.all(
        "applications", project_id=project, connection=connection
    ):
        for env in service.catalog.all(
            "environments", application_id=app.id, connection=connection
        ):
            state = records.environment(env.id)
            result.append((app, env, state))
    return result


def _revision(targets):
    return fingerprint(
        [
            [
                app.id,
                env.id,
                env.kind,
                state["revision"],
                state.get("sequence", 0),
                state["configurationRevision"],
                state["operationId"],
                state["needsAttention"],
                (state["active"] or {}).get("deploymentId"),
                (state.get("suspended") or {}).get("id"),
                (state.get("suspended") or {}).get("phase"),
            ]
            for app, env, state in targets
        ]
    )


def _busy(state):
    return bool(state["operationId"] or state["needsAttention"])


def _selected(targets, mode):
    if any(_busy(state) for _, _, state in targets):
        raise DomainError(
            "conflict", "Finish or recover existing project deployments first"
        )
    if mode == "suspend":
        chosen = [
            row for row in targets if row[2]["active"] and not row[2].get("suspended")
        ]
    else:
        chosen = [
            row
            for row in targets
            if (row[2].get("suspended") or {}).get("phase") == "suspended"
        ]
    if not chosen:
        raise DomainError("conflict", "No project environments can perform this action")
    return chosen


def _label(app, env):
    return dict(
        applicationId=app.id,
        applicationName=app.name,
        environmentId=env.id,
        environment=env.kind,
    )


def _public_batch(records, batch):
    items = []
    for target in batch["items"]:
        job = records.one(jobs, target["operationId"])
        items.append({**target, "status": job["status"]})
    return dict(id=batch["id"], kind=batch["kind"], items=items)


def status(service, actor, project):
    require_admin(actor)
    with service.repository.transaction() as records:
        targets = _targets(service, records, project)
        latest = records.connection.scalar(
            select(batches.c.id)
            .where(batches.c.project == project)
            .order_by(batches.c.created.desc(), batches.c.id.desc())
            .limit(1)
        )
        return dict(
            revision=_revision(targets),
            active=sum(
                bool(state["active"]) and not state.get("suspended")
                for _, _, state in targets
            ),
            suspended=sum(
                (state.get("suspended") or {}).get("phase") == "suspended"
                for _, _, state in targets
            ),
            blocked=any(_busy(state) for _, _, state in targets),
            lastBatch=_public_batch(records, records.one(batches, latest))
            if latest
            else None,
        )


def preview(service, actor, project, revision):
    require_admin(actor)
    with service.repository.transaction() as records:
        targets = _targets(service, records, project)
        if _revision(targets) != revision:
            raise DomainError(
                "revision_mismatch", "Project deployments changed; inspect them again"
            )
        chosen = _selected(targets, "suspend")
    items = []
    for app, env, state in chosen:
        candidate = plan(service, actor, app.id, env.id, state["revision"])
        items.append(
            {
                **_label(app, env),
                "planId": candidate["id"],
                "clusters": [
                    {"id": c["id"], "name": c["name"], "stop": c["stop"]}
                    for c in candidate["clusters"]
                ],
            }
        )
    return dict(revision=revision, items=items)


def submit(service, actor, project, mode, revision, key, plans=None):
    require_admin(actor)
    identity = fingerprint([actor.user_id, project, mode, key])
    intent = fingerprint([revision, plans])
    # The catalog transaction takes the delivery lock first, then the catalog
    # lock. Membership, every environment CAS and the batch receipt commit together.
    with service.catalog.transaction(check_delivery=True) as catalog:
        records = Records(catalog.connection)
        existing = records.one(batches, identity, required=False)
        if existing:
            if existing["intent"] != intent:
                raise DomainError(
                    "conflict", "Idempotency-Key belongs to another project action"
                )
            return _public_batch(records, existing)
        targets = _targets(service, records, project)
        if _revision(targets) != revision:
            raise DomainError(
                "revision_mismatch", "Project deployments changed; inspect them again"
            )
        chosen = _selected(targets, mode)
        if mode == "suspend" and set(plans) != {env.id for _, env, _ in chosen}:
            raise DomainError(
                "conflict", "Suspension plans must cover all active environments"
            )
        items = []
        for app, env, state in chosen:
            child_key = fingerprint([identity, app.id, env.id])
            if mode == "suspend":
                operation = queue_suspension(
                    records, actor, app, env, plans[env.id], child_key
                )
            else:
                operation = queue_resumption(
                    records,
                    actor,
                    app,
                    env,
                    state["revision"],
                    state["suspended"]["id"],
                    child_key,
                )
            items.append({**_label(app, env), "operationId": operation["id"]})
        batch = dict(id=identity, kind=mode, intent=intent, items=items)
        records.add(batches, identity, batch, project=project, created=time.time())
        return _public_batch(records, batch)
