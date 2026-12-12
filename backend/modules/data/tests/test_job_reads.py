"""Access job reads preserve authorization without joining the writer queue."""

import os
import time
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, event, update
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from platform_backend.common.errors import DomainError
from platform_backend.modules.data.repository import DataRepository, jobs
from platform_backend.modules.data.service import AccessWorker, DataService
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.repository import Store
from platform_backend.modules.vps.tests.support import store

from .test_kv_delete_permissions import ADMIN, actor, kv, payload


def completed(service, resource, principal=ADMIN):
    job = service.submit(
        principal,
        resource.id,
        "keys.scan",
        {"cursor": "0", "pattern": "*", "limit": 100, "includeValues": False},
        uuid4().hex,
    )

    class Browser:
        def execute(self, *args):
            return {"columns": [{"name": "key"}], "rows": [["qa-only"]], "cursor": "0"}

    worker = AccessWorker(service, lambda _: principal, lambda _: "fixture-only", Browser())
    assert worker.tick()
    return job.id


def clone(service, engine):
    return DataService(DataRepository(engine), service.encrypt, service.decrypt, lambda *args: None)


def test_job_status_and_result_only_select(kv):
    service, resource, _ = kv
    identity = completed(service, resource)
    statements = []

    def seen(connection, cursor, statement, params, context, many):
        statements.append(statement.strip().upper())

    event.listen(service.repository.engine, "before_cursor_execute", seen)
    try:
        assert service.job(ADMIN, identity).status == "succeeded"
        assert service.job(ADMIN, identity, result=True)["rows"] == [["qa-only"]]
    finally:
        event.remove(service.repository.engine, "before_cursor_execute", seen)
    assert statements and all(statement.startswith("SELECT") for statement in statements)


def test_sqlite_job_reads_progress_while_a_catalog_writer_is_held(kv):
    service, resource, _ = kv
    identity = completed(service, resource)
    engine = create_engine(
        service.repository.engine.url,
        connect_args={"timeout": 0.05},
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.1,
    )
    reader = clone(service, engine)
    try:
        with service.repository.transaction():
            assert reader.job(ADMIN, identity).status == "succeeded"
            assert reader.job(ADMIN, identity, result=True)["rows"] == [["qa-only"]]
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("result", [False, True])
def test_job_reads_recheck_owner_and_current_content_permission(kv, result):
    service, resource, _ = kv
    allowed = actor("data.content.read")
    identity = completed(service, resource, allowed)
    with pytest.raises(DomainError, match="another user"):
        service.job(Principal("other", False, allowed.grants), identity, result=result)
    with pytest.raises(DomainError, match="data.content.read"):
        service.job(actor(), identity, result=result)


@pytest.mark.parametrize("result", [False, True])
def test_archived_resource_still_blocks_retained_job_reads(kv, result):
    service, resource, _ = kv
    identity = completed(service, resource)
    service.archive(ADMIN, "resources", resource.id, resource.revision)
    with pytest.raises(DomainError, match="archived"):
        service.job(ADMIN, identity, result=result)


def test_result_expiry_is_checked_without_running_cleanup(kv):
    service, resource, _ = kv
    identity = completed(service, resource)
    with service.repository.transaction() as records:
        records.connection.execute(
            update(jobs).where(jobs.c.id == identity).values(expires=time.time() - 1)
        )
    assert service.job(ADMIN, identity).status == "succeeded"
    with pytest.raises(DomainError, match="expired"):
        service.job(ADMIN, identity, result=True)


def test_legacy_job_result_uses_same_row_as_authorization(kv, monkeypatch):
    service, resource, _ = kv
    writer = actor("data.content.write")
    job = service.submit(writer, resource.id, "keys.mutate", payload("replace"), uuid4().hex)
    with service.repository.transaction() as records:
        records.save_job(job.model_copy(update={"requiredPermission": None}))
    claim = service.repository.claim("qa-worker")
    assert service.job(writer, job.id).status == "running"

    authorize = service.authorize_job

    def authorize_then_finish(*args, **kwargs):
        authorized_resource = authorize(*args, **kwargs)
        assert service.repository.finish(
            claim, "succeeded", result=service.encrypt({"jobId": job.id, "affectedRows": 1}),
        )
        return authorized_resource

    with monkeypatch.context() as patch:
        patch.setattr(service, "authorize_job", authorize_then_finish)
        with pytest.raises(DomainError, match="Result unavailable"):
            service.job(writer, job.id, result=True)

    with pytest.raises(DomainError, match="data.content.delete"):
        service.job(writer, job.id, result=True)
    full_owner = actor("data.content.write", "data.content.delete")
    assert service.job(full_owner, job.id, result=True)["affectedRows"] == 1


def test_real_postgres_job_reads_do_not_wait_for_global_catalog_writer(tmp_path):
    raw = os.getenv("PLATFORM_KV_READ_POSTGRES_URL")
    if not raw:
        pytest.skip("Use a disposable local kv_read_qa PostgreSQL fixture")
    url = make_url(raw)
    assert url.host == "127.0.0.1" and url.username == "qa" and url.database == "kv_read_qa"
    assert not url.password and not url.query
    schema = "qa_" + uuid4().hex
    admin = create_engine(url, pool_size=1, max_overflow=0)
    scoped = url.update_query_dict({"options": "-csearch_path=" + schema})
    native = probe = None
    try:
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))
        native = Store(scoped.render_as_string(), Fernet.generate_key(), tmp_path)
        service = clone(native, native.engine)
        cluster = service.create_cluster(
            ADMIN, dict(name="KV read QA", kind="kv", engine="valkey", management="external", bindings=[]),
        )
        connection = service.create_connection(
            ADMIN,
            dict(clusterId=cluster.id, name="KV read", purpose="browsing-read",
                 host="127.0.0.1", port=6379, database="qa", credentialRef="fixture-only", tlsMode="disable"),
        )
        resource = service.create_resource(
            ADMIN, cluster.id,
            dict(kind="kv-namespace", name="qa", readConnectionId=connection.id, bindings=[]),
        )
        reader_principal = actor("data.content.read")
        identity = completed(service, resource, reader_principal)
        probe = create_engine(
            scoped,
            pool_size=1,
            max_overflow=0,
            pool_timeout=0.1,
            connect_args={"options": f"-csearch_path={schema} -clock_timeout=100ms -cstatement_timeout=1000ms"},
        )
        reader = clone(service, probe)
        with native.engine.begin() as blocker:
            blocker.exec_driver_sql("SELECT pg_advisory_xact_lock(721411)")
            with probe.connect() as verify:
                assert verify.exec_driver_sql("SELECT pg_try_advisory_xact_lock(721411)").scalar_one() is False
            assert reader.job(reader_principal, identity).status == "succeeded"
            assert reader.job(reader_principal, identity, result=True)["rows"] == [["qa-only"]]
            with pytest.raises(DomainError, match="data.content.read"):
                reader.job(actor(), identity, result=True)
        service.archive(ADMIN, "resources", resource.id, resource.revision)
        with pytest.raises(DomainError, match="archived"):
            reader.job(reader_principal, identity, result=True)
        assert probe.pool.checkedout() == 0
    finally:
        if probe is not None:
            probe.dispose()
        if native is not None:
            native.engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()
