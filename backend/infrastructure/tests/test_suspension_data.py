"""Suspend must never stop shared data or reuse somebody else's backup evidence."""

import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, insert

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.delivery.suspension_data import (
    SuspensionData,
    digest,
)
from platform_backend.modules.data.catalog import Cluster, Resource, Scope
from platform_backend.modules.data.models import (
    BackupArtifact,
    BackupPolicy,
    BackupTarget,
)
from platform_backend.modules.delivery.repository import environments, jobs
from platform_backend.modules.identity.permissions import Principal


@pytest.fixture
def setup(tmp_path):
    now = datetime.now(timezone.utc)
    base = dict(revision=1, createdAt=now, updatedAt=now)
    scope = Scope(projectId="project", applicationId="app", environmentId="env")
    cluster = Cluster(
        **base,
        id="dc_one",
        name="Owned",
        kind="postgresql",
        engine="postgresql",
        management="managed",
        phase="ready",
        bindings=[scope],
    )
    resource = Resource(
        **base,
        id="dr_one",
        name="db",
        clusterId=cluster.id,
        kind="postgresql-database",
        bindings=[scope],
    )
    bucket = Resource(
        **base,
        id="dr_backup",
        name="backups",
        clusterId="external_storage",
        kind="s3-bucket",
        writeConnectionId="write",
    )
    target = BackupTarget(
        **base, id="target", name="S3", kind="s3", resourceId=bucket.id
    )
    policy = BackupPolicy(
        **base,
        id="policy",
        clusterId=cluster.id,
        enabled=True,
        targetIds=[target.id],
        hour=1,
        timezone="UTC",
        keepLast=3,
        nextRunAt=now,
    )
    data = dict(
        clusters=[cluster],
        resources=[resource, bucket],
        targets=[target],
        policies=[policy],
        backups=[],
    )
    engine = create_engine("sqlite:///" + str(tmp_path / "metadata.db"))
    environments.create(engine)
    jobs.create(engine)
    child_jobs, calls = {}, []

    class Catalog:
        def all(self, kind):
            return data[kind]

        def one(self, kind, ident):
            return next(m for m in data[kind] if m.id == ident)

    class Records:
        catalog = Catalog()

        def __init__(self, connection):
            self.connection = connection

        def all(self, kind, cluster_id=None):
            return [
                m
                for m in data[kind]
                if cluster_id is None or getattr(m, "clusterId", None) == cluster_id
            ]

        def by_key(self, key):
            return next((j for j in child_jobs.values() if j["idem"] == key), None)

        def jobs(self, **kw):
            return []

    class Repository:
        @contextmanager
        def read_transaction(self):
            with engine.begin() as connection:
                yield Records(connection)

    class Infra:
        repository = Repository()

        def request(self, actor, ident, action, payload, key, guard=None):
            with self.repository.read_transaction() as records:
                current = records.catalog.one("clusters", ident)
                if guard:
                    guard(records, current)
            calls.append(action)
            job = dict(
                id="job_" + str(len(calls)),
                clusterId=ident,
                action=action,
                status="succeeded",
                actorId=actor.user_id,
                idem=hashlib.sha256((actor.user_id + ":" + key).encode()).hexdigest(),
                digest=digest([ident, action, payload]),
            )
            child_jobs[job["id"]] = job
            if action == "backup":
                data["backups"].append(
                    BackupArtifact(
                        **base,
                        id="backup_" + job["id"],
                        clusterId=ident,
                        sourceJobId=job["id"],
                        keyRef="key",
                        status="ready",
                        consistency="consistent",
                        copies={"target": "verified"},
                        verifiedAt=now,
                    )
                )
            if action in ("stop", "start"):
                data["clusters"][0] = current.model_copy(
                    update={
                        "phase": "stopped" if action == "stop" else "ready",
                        "generation": current.generation + 1,
                    }
                )
            return SimpleNamespace(**job)

        def job(self, actor, ident):
            return SimpleNamespace(**child_jobs[ident])

        def listing(self, actor, kind, cluster_id=None):
            return [
                m for m in data[kind] if cluster_id is None or m.clusterId == cluster_id
            ]

    class Data:
        def _require(self, actor, action, cluster):
            actor.require(action, [s.projectId for s in cluster.bindings])

        def get(self, actor, kind, ident):
            model = Catalog().one(kind, ident)
            self._require(actor, "data.cluster.read", model)
            return model

    infra = Infra()
    adapter = SuspensionData(
        SimpleNamespace(resources=SimpleNamespace(infrastructure=infra, data=Data()))
    )
    app, env = SimpleNamespace(id="app", projectId="project"), SimpleNamespace(id="env")
    actor = Principal("admin", True)
    context = SimpleNamespace(
        operation=dict(id="suspend_one", request={}),
        check=lambda: None,
        persist=lambda: None,
    )
    yield SimpleNamespace(
        adapter=adapter,
        app=app,
        env=env,
        actor=actor,
        context=context,
        data=data,
        scope=scope,
        calls=calls,
        jobs=child_jobs,
        engine=engine,
    )
    engine.dispose()


def inspect(s):
    return s.adapter.inspect(
        s.actor, s.app, s.env, None, SimpleNamespace(resources={"db": "dr_one"})
    )


def test_owned_backup_stop_restore_retains_volumes_and_reuses_all_child_jobs(setup):
    s = setup
    plan = inspect(s)
    assert plan["clusters"][0]["stop"]
    for _ in range(2):
        s.adapter.backup(s.actor, plan, s.context)
    for _ in range(2):
        s.adapter.stop(s.actor, plan, s.context)
    # Retry a partially completed parent: the original backup job is reused
    # even though its cluster has already stopped.
    s.adapter.backup(s.actor, plan, s.context)
    for _ in range(2):
        s.adapter.start(s.actor, plan, s.context)
    assert s.calls == ["backup", "stop", "start"]
    assert s.data["clusters"][0].phase == "ready"


@pytest.mark.parametrize(
    "case",
    [
        "project_scope",
        "resource_unscoped",
        "other_app",
        "platform",
        "backup_store",
        "external",
        "consumer",
    ],
)
def test_shared_or_protected_clusters_are_never_stopped(setup, case):
    s = setup
    cluster, resource = s.data["clusters"][0], s.data["resources"][0]
    if case == "project_scope":
        s.data["clusters"][0] = cluster.model_copy(
            update={"bindings": [Scope(projectId="project")]}
        )
    if case == "resource_unscoped":
        s.data["resources"][0] = resource.model_copy(update={"bindings": []})
    if case == "other_app":
        s.data["resources"][0] = resource.model_copy(
            update={"bindings": [Scope(projectId="project", applicationId="other")]}
        )
    if case == "platform":
        s.data["resources"][0] = resource.model_copy(update={"platformInternal": True})
    if case == "backup_store":
        s.data["targets"].append(
            s.data["targets"][0].model_copy(
                update={"id": "hosted_target", "resourceId": resource.id}
            )
        )
    if case == "external":
        s.data["clusters"][0] = cluster.model_copy(update={"management": "external"})
    if case == "consumer":
        import json

        with s.engine.begin() as connection:
            connection.execute(
                insert(environments).values(
                    id="otherenv",
                    payload=json.dumps(
                        dict(
                            id="otherenv",
                            active={},
                            operationId="otherjob",
                            configuration=dict(resources={"db": "dr_one"}),
                        )
                    ),
                )
            )
    s.data["policies"].clear()
    plan = inspect(s)
    assert not plan["clusters"][0]["stop"]
    assert plan["clusters"][0]["backupTargetIds"] == []
    assert s.adapter.backup(s.actor, plan, s.context)["dataBackups"] == {}
    s.adapter.stop(s.actor, plan, s.context)
    assert not s.calls


def test_missing_backup_blocks_preflight_and_old_backup_cannot_satisfy_new_job(
    setup,
):
    s = setup
    s.data["targets"][0] = s.data["targets"][0].model_copy(
        update={"status": "archived"}
    )
    with pytest.raises(DomainError, match="VPS or independent S3 backup destination"):
        inspect(s)
    s.data["targets"][0] = s.data["targets"][0].model_copy(update={"status": "active"})
    plan = inspect(s)
    s.adapter.backup(s.actor, plan, s.context)
    entry = plan["clusters"][0]
    with pytest.raises(DomainError, match="own backup job"):
        s.adapter._verified(s.actor, entry, "different-job")
    s.data["backups"][0] = s.data["backups"][0].model_copy(
        update={"copies": {"vps": "verified"}}
    )
    with pytest.raises(DomainError, match="own backup job"):
        s.adapter.stop(s.actor, plan, s.context)


def test_ownership_change_and_missing_backup_fail_closed(setup):
    s = setup
    plan = inspect(s)
    with pytest.raises(DomainError, match="Back up data"):
        s.adapter.stop(s.actor, plan, s.context)
    s.adapter.backup(s.actor, plan, s.context)
    cluster = s.data["clusters"][0]
    s.data["clusters"][0] = cluster.model_copy(
        update={"bindings": [Scope(projectId="project")]}
    )
    with pytest.raises(DomainError, match="ownership changed"):
        s.adapter.stop(s.actor, plan, s.context)
    assert s.calls == ["backup"]


def test_restore_new_context_only_uses_recorded_stop_jobs(setup):
    s = setup
    plan = inspect(s)
    s.adapter.backup(s.actor, plan, s.context)
    s.adapter.stop(s.actor, plan, s.context)
    plan["dataJobs"] = s.context.operation["request"]["dataJobs"]
    restored = SimpleNamespace(
        operation=dict(id="restore", request={}),
        check=lambda: None,
        persist=lambda: None,
    )
    s.adapter.start(s.actor, plan, restored)
    assert s.calls == ["backup", "stop", "start"]
    without_proof = {**plan, "dataJobs": {}}
    s.adapter.start(
        s.actor,
        without_proof,
        SimpleNamespace(
            operation=dict(id="no-proof", request={}),
            check=lambda: None,
            persist=lambda: None,
        ),
    )
    assert s.calls == ["backup", "stop", "start"]


def test_crash_after_enqueue_recovers_same_id_and_rechecks_actor_permissions(setup):
    s = setup
    plan = inspect(s)
    s.context.persist = lambda: (_ for _ in ()).throw(RuntimeError("crash"))
    with pytest.raises(RuntimeError, match="crash"):
        s.adapter.backup(s.actor, plan, s.context)
    s.context.operation["request"] = {}
    s.context.persist = lambda: None
    s.adapter.backup(s.actor, plan, s.context)
    assert s.calls == ["backup"]
    with pytest.raises(DomainError, match="Permission"):
        s.adapter.backup(Principal("forbidden", False), plan, s.context)


def test_active_resource_ids_are_authoritative_even_without_configuration_alias(setup):
    s = setup
    plan = s.adapter.inspect(
        s.actor,
        s.app,
        s.env,
        None,
        SimpleNamespace(resources={}),
        resource_ids=["dr_one"],
    )
    assert [c["id"] for c in plan["clusters"]] == ["dc_one"]
    dependency = SimpleNamespace(resource="database", database=None)
    manifest = SimpleNamespace(
        components={"app": SimpleNamespace(resources={"postgres": dependency})}
    )
    with pytest.raises(DomainError, match="Cannot identify"):
        s.adapter.inspect(
            s.actor, s.app, s.env, manifest, SimpleNamespace(resources={})
        )


def test_guard_rechecks_ownership_inside_actual_stop_enqueue(setup):
    s = setup
    plan = inspect(s)
    s.adapter.backup(s.actor, plan, s.context)
    original = s.adapter.infra.request

    def race(actor, ident, action, payload, key, **kwargs):
        cluster = s.data["clusters"][0]
        s.data["clusters"][0] = cluster.model_copy(
            update={"bindings": [Scope(projectId="project")]}
        )
        return original(actor, ident, action, payload, key, **kwargs)

    s.adapter.infra.request = race
    with pytest.raises(DomainError, match="ownership changed before stop"):
        s.adapter.stop(s.actor, plan, s.context)
    assert s.calls == ["backup"]


def test_failed_child_job_requires_inspection_without_duplicate_enqueue(setup):
    s = setup
    plan = inspect(s)
    s.adapter.backup(s.actor, plan, s.context)
    job_id = s.context.operation["request"]["dataJobs"]["backup/dc_one"]
    s.jobs[job_id]["status"] = "outcome-unknown"
    with pytest.raises(DomainError, match="inspection or resume"):
        s.adapter.backup(s.actor, plan, s.context)
    assert s.calls == ["backup"]


@pytest.mark.parametrize("evidence", ["snapshot", "parent_request", "inflight_child"])
def test_suspension_backup_pins_cover_snapshot_and_parent_persist_window(
    setup, evidence
):
    import json

    from sqlalchemy import update

    from platform_backend.infrastructure.delivery.suspension_data import backup_pinned
    from platform_backend.modules.data.infra_repository import backups

    s = setup
    backups.create(s.engine)
    with s.engine.begin() as connection:
        connection.execute(
            insert(backups).values(
                id="saved",
                cluster_id="dc_one",
                payload=json.dumps(dict(id="saved", sourceJobId="backup_child")),
            )
        )
        snapshot = dict(id="suspend_parent", phase="suspending")
        request = {}
        if evidence == "snapshot":
            snapshot["dataBackups"] = {"dc_one": "saved"}
        if evidence == "parent_request":
            request["dataBackups"] = {"dc_one": "saved"}
        if evidence == "inflight_child":
            request["dataJobs"] = {"backup/dc_one": "backup_child"}
        connection.execute(
            insert(jobs).values(
                id="suspend_parent",
                application="app",
                status="running",
                created=0,
                payload=json.dumps(dict(id="suspend_parent", request=request)),
            )
        )
        state = dict(id="env", suspended=snapshot, operationId="suspend_parent")
        connection.execute(
            insert(environments).values(id="env", payload=json.dumps(state))
        )
        assert backup_pinned(connection, "saved")
        assert not backup_pinned(connection, "unrelated")
        state["suspended"] = None
        state["operationId"] = None
        connection.execute(
            update(environments)
            .where(environments.c.id == "env")
            .values(payload=json.dumps(state))
        )
        assert not backup_pinned(connection, "saved"), (
            "successful old jobs must not pin backups forever"
        )


def test_backup_delete_copy_worker_rejects_already_queued_pinned_copy(setup):
    import json

    from platform_backend.infrastructure.data.backups import BackupManager
    from platform_backend.modules.data.infra_repository import backups

    s = setup
    plan = inspect(s)
    s.adapter.backup(s.actor, plan, s.context)
    artifact = s.data["backups"][0]
    backups.create(s.engine)
    with s.engine.begin() as connection:
        connection.execute(
            insert(backups).values(
                id=artifact.id, cluster_id="dc_one", payload=artifact.model_dump_json()
            )
        )
        connection.execute(
            insert(environments).values(
                id="env",
                payload=json.dumps(
                    dict(
                        id="env",
                        suspended=dict(
                            id="parent", dataBackups={"dc_one": artifact.id}
                        ),
                    )
                ),
            )
        )
    manager = object.__new__(BackupManager)
    removed = []
    manager.storage = SimpleNamespace(remove=lambda *args: removed.append(args))

    @contextmanager
    def transaction():
        with s.adapter.infra.repository.read_transaction() as records:
            records.one = lambda kind, ident: next(
                v for v in s.data[kind] if v.id == ident
            )
            yield records

    ctx = SimpleNamespace(
        transaction=transaction,
        request=dict(backupId=artifact.id, targetId="target", allowLast=True),
    )
    with pytest.raises(DomainError, match="retained by a suspended"):
        manager.delete_copy(ctx)
    assert removed == []


@pytest.mark.parametrize(
    ("kind", "engine", "resource_kind"),
    [("s3", "garage", "s3-bucket"), ("kv", "valkey", "kv-namespace")],
)
def test_suspension_uses_vps_copy_and_fences_the_exact_resume_backup(
    setup, kind, engine, resource_kind
):
    s = setup
    cluster = s.data["clusters"][0]
    s.data["clusters"][0] = cluster.model_copy(update={"kind": kind, "engine": engine})
    resource = s.data["resources"][0]
    s.data["resources"][0] = resource.model_copy(update={"kind": resource_kind})
    dst = s.data["targets"][0]
    s.data["targets"][0] = dst.model_copy(
        update={
            "kind": "vps",
            "resourceId": None,
            "vpsId": "other",
            "directory": "backups",
        }
    )
    plan = inspect(s)
    assert plan["clusters"][0]["backupTargetIds"] == ["target"]
    assert plan["clusters"][0]["restoreBackup"] is True
    evidence = s.adapter.backup(s.actor, plan, s.context)
    stopped = s.adapter.stop(s.actor, plan, s.context)
    plan.update(evidence)
    plan.update(stopped)
    plan["suspensionId"] = s.context.operation["id"]
    resume = SimpleNamespace(
        operation={"id": "resume_one", "request": {}},
        check=lambda: None,
        persist=lambda: None,
    )
    s.adapter.start(s.actor, plan, resume)
    s.adapter.start(s.actor, plan, resume)
    assert s.calls == ["backup", "stop", "start"]
    assert s.jobs["job_1"]["digest"] == digest(
        [cluster.id, "backup", {"suspensionLogicalKv": True} if kind == "kv" else {}]
    )
    assert s.jobs["job_3"]["digest"] == digest(
        [
            cluster.id,
            "start",
            {
                "suspensionRestore": {
                    "backupId": evidence["dataBackups"][cluster.id],
                    "environmentId": s.env.id,
                    "suspensionId": s.context.operation["id"],
                    "operationId": resume.operation["id"],
                }
            },
        ]
    )
