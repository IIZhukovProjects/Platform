"""Real PostgreSQL: restricted accounts, streaming reads, atomic edits and schema upgrade."""

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from threading import Event
from uuid import uuid4
import pytest
import psycopg
from psycopg import sql
from sqlalchemy import create_engine, select, delete
from platform_backend.infrastructure.data.postgresql import PostgreSQLBrowser
from platform_backend.modules.data.models import Connection, Resource
from platform_backend.modules.data.row_pages import context, present, resume
from platform_backend.modules.identity.permissions import Principal
from platform_backend.common.cursors import CursorCodec
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.tests.support import store

pytestmark = pytest.mark.skipif(
    not os.environ.get("PLATFORM_TEST_POSTGRES_URL"),
    reason="Set PLATFORM_TEST_POSTGRES_URL",
)


@pytest.fixture
def database():
    url = os.environ["PLATFORM_TEST_POSTGRES_URL"].replace(
        "postgresql+psycopg://", "postgresql://"
    )
    tag = uuid4().hex[:12]
    db, reader, writer = "data_" + tag, "reader_" + tag, "writer_" + tag
    password = uuid4().hex
    admin = psycopg.connect(url, autocommit=True)
    for role in (reader, writer):
        admin.execute(
            sql.SQL(
                "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
            ).format(sql.Identifier(role), sql.Literal(password))
        )
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
    target = psycopg.connect(url, dbname=db, autocommit=True)
    target.execute(
        "CREATE TABLE public.items(id bigint PRIMARY KEY, name text NOT NULL)"
    )
    target.execute(
        "INSERT INTO public.items VALUES(1,'first'),(9007199254740993,'large integer')"
    )
    for role in (reader, writer):
        target.execute(
            sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(role))
        )
        target.execute(
            sql.SQL("GRANT SELECT ON public.items TO {}").format(sql.Identifier(role))
        )
    target.execute(
        sql.SQL("GRANT INSERT,UPDATE,DELETE ON public.items TO {}").format(
            sql.Identifier(writer)
        )
    )
    stamp = datetime.now(timezone.utc)

    def connection(role, purpose):
        return Connection(
            id="dc_" + role,
            revision=1,
            createdAt=stamp,
            updatedAt=stamp,
            clusterId="cluster",
            name=purpose,
            purpose=purpose,
            host=admin.info.host,
            port=admin.info.port,
            database=db,
            tlsMode="disable",
            credentialRef="secret",
        )

    resource = Resource(
        id="res",
        revision=1,
        createdAt=stamp,
        updatedAt=stamp,
        clusterId="cluster",
        kind="postgresql-database",
        name=db,
    )
    try:
        yield (
            PostgreSQLBrowser("127.0.0.0/8,::1/128"),
            resource,
            connection(reader, "browsing-read"),
            connection(writer, "browsing-write"),
            json.dumps({"user": reader, "password": password}),
            json.dumps({"user": writer, "password": password}),
            target,
        )
    finally:
        target.close()
        admin.execute(
            sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(db))
        )
        for role in (reader, writer):
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
        admin.close()


def test_streaming_read_sql_and_lossless_values(database):
    browser, resource, reader, writer, read_secret, write_secret, _ = database
    result = browser.execute(
        reader,
        resource,
        read_secret,
        "query",
        {
            "sql": "SELECT id,name FROM items ORDER BY id",
            "params": [],
            "write": False,
            "limit": 1,
        },
        Event(),
    )
    assert result["rows"] == [["1", "first"]] and result["truncated"]
    rows = browser.execute(
        reader,
        resource,
        read_secret,
        "rows",
        {
            "schema": "public",
            "table": "items",
            "filters": {},
            "after": {"id": "1"},
            "limit": 200,
        },
        Event(),
    )
    assert rows["rows"][0][0] == "9007199254740993"
    assert rows["primaryKey"] == ["id"]
    metadata = browser.execute(reader, resource, read_secret, "introspect", {}, Event())
    assert any(row[1] == "items" for row in metadata["rows"])
    for statement in ("DELETE FROM items", "SELECT 1; DELETE FROM items"):
        with pytest.raises(DomainError):
            browser.execute(
                reader,
                resource,
                read_secret,
                "query",
                {"sql": statement, "params": [], "write": False, "limit": 10},
                Event(),
            )


def test_composite_binary_keyset_follows_last_visible_row_with_native_rls(database, store):
    browser, resource, reader, _, read_secret, _, target = database
    target.execute(
        "CREATE TABLE private_items (bucket bigint, token bytea, visible bool, payload text, "
        "PRIMARY KEY (bucket, token) INCLUDE (payload))"
    )
    target.execute(
        "INSERT INTO private_items SELECT n / 100, int4send(n), n % 2 = 0, 'row' "
        "FROM generate_series(1,901) AS n"
    )
    target.execute("ALTER TABLE private_items ENABLE ROW LEVEL SECURITY")
    target.execute("CREATE POLICY visible_only ON private_items FOR SELECT USING (visible)")
    target.execute(sql.SQL("GRANT SELECT ON private_items TO {}").format(
        sql.Identifier(json.loads(read_secret)['user']),
    ))

    principal = Principal('fixture-reader', False, session_id='session')
    codec = CursorCodec(store.encrypt, store.decrypt)
    request = {'schema': 'public', 'table': 'private_items', 'filters': {}, 'limit': 1000}
    binding = context(resource, reader, request)
    counters = []
    after = None
    for expected_size in (200, 200, 50):
        native = browser.execute(reader, resource, read_secret, 'rows', {**request, 'after': after}, Event())
        page = present(codec, principal, native, {'rows': binding}, 0, 200)
        assert page['rowCount'] == expected_size
        assert page['primaryKey'] == ['bucket', 'token']
        assert page['paginationMode'] == 'keyset'
        counters.extend(int.from_bytes(base64.b64decode(row[1]['base64']), 'big') for row in page['rows'])
        if page['nextCursor']:
            after = resume(codec, page['nextCursor'], principal, binding)
            assert page['nextKey'] == after
    assert counters == list(range(2, 901, 2))
    assert page['nextCursor'] is None


def test_rows_without_primary_key_can_only_continue_within_same_result(database, store):
    browser, resource, reader, _, read_secret, _, target = database
    target.execute("CREATE TABLE keyless (payload text)")
    target.execute("INSERT INTO keyless VALUES ('one'), ('two'), ('three')")
    target.execute(sql.SQL("GRANT SELECT ON keyless TO {}").format(
        sql.Identifier(json.loads(read_secret)['user']),
    ))
    request = {'schema': 'public', 'table': 'keyless', 'filters': {}, 'limit': 2}
    native = browser.execute(reader, resource, read_secret, 'rows', request, Event())
    codec = CursorCodec(store.encrypt, store.decrypt)
    principal = Principal('fixture-reader', False)
    result = present(codec, principal, native, {'rows': context(resource, reader, request)}, 0, 1)
    assert result['nextOffset'] == 1
    assert result['paginationMode'] == 'unavailable'
    assert result['paginationReason'] == 'no_primary_key'
    assert result['nextKey'] is None and result['nextCursor'] is None and not result['editable']


def test_atomic_grid_changes_sql_write_and_no_ddl(database):
    browser, resource, reader, writer, read_secret, write_secret, target = database
    request = {
        "schema": "public",
        "table": "items",
        "changes": [
            {
                "operation": "update",
                "key": {"id": "1"},
                "expected": {"name": "first"},
                "values": {"name": "changed"},
            }
        ],
    }
    assert (
        browser.execute(writer, resource, write_secret, "mutations", request, Event())[
            "affectedRows"
        ]
        == 1
    )
    with pytest.raises(DomainError, match="Row changed"):
        browser.execute(writer, resource, write_secret, "mutations", request, Event())
    assert (
        target.execute("SELECT name FROM items WHERE id=1").fetchone()[0] == "changed"
    )
    sql_request = {
        "sql": "INSERT INTO items VALUES(%s,%s)",
        "params": [2, "second"],
        "write": True,
        "limit": 10,
    }
    assert (
        browser.execute(writer, resource, write_secret, "query", sql_request, Event())[
            "affectedRows"
        ]
        == 1
    )
    with pytest.raises(DomainError):
        browser.execute(
            writer,
            resource,
            write_secret,
            "query",
            {
                "sql": "CREATE TABLE forbidden(id int)",
                "params": [],
                "write": True,
                "limit": 10,
            },
            Event(),
        )
    assert (
        target.execute("SELECT to_regclass('public.forbidden')").fetchone()[0] is None
    )
    cancelled = Event()
    cancelled.set()
    with pytest.raises(DomainError):
        browser.execute(writer, resource, write_secret, "mutations", request, cancelled)


def test_browsing_session_enforces_all_limits_and_rejects_admin_membership(database):
    browser, resource, reader, _, credential, _, _ = database
    query = {
        "sql": """SELECT current_setting('transaction_read_only'),
                         current_setting('statement_timeout'), current_setting('lock_timeout'),
                         current_setting('idle_in_transaction_session_timeout')""",
        "write": False, "limit": 1, "timeoutMs": 700,
    }
    result = browser.execute(reader, resource, credential, "query", query, Event())
    assert result["rows"] == [["on", "700ms", "3s", "35s"]]
    admin_url = os.environ["PLATFORM_TEST_POSTGRES_URL"].replace(
        "postgresql+psycopg://", "postgresql://",
    )
    role = sql.Identifier(json.loads(credential)["user"])
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("GRANT pg_read_server_files TO {}").format(role))
        try:
            with pytest.raises(DomainError, match="inherits administrative privileges"):
                browser.execute(reader, resource, credential, "query", query, Event())
        finally:
            admin.execute(sql.SQL("REVOKE pg_read_server_files FROM {}").format(role))


def test_network_allowlist(database):
    _, resource, reader, _, secret, *_ = database
    with pytest.raises(DomainError, match="outside"):
        PostgreSQLBrowser("10.77.0.0/16").execute(
            reader, resource, secret, "introspect", {}, Event()
        )


def test_schema_7_to_8_parallel_and_binding_foreign_keys():
    from platform_backend.modules.vps.schema import initialize, versions
    from platform_backend.modules.data.repository import TABLES

    engine = create_engine(os.environ["PLATFORM_TEST_POSTGRES_URL"])
    schema = "data_schema_" + uuid4().hex
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE SCHEMA " + schema)
    isolated = engine.execution_options(schema_translate_map={None: schema})
    try:
        initialize(isolated)
        with isolated.begin() as connection:
            from platform_backend.modules.data.infra_repository import TABLES as INFRA_TABLES
            for table in reversed(INFRA_TABLES): table.drop(connection)
            for table in reversed(TABLES):
                table.drop(connection)
            connection.execute(delete(versions).where(versions.c.version >= 8))
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: initialize(isolated), range(3)))
        with isolated.connect() as connection:
            assert connection.execute(
                select(versions.c.version).where(versions.c.version == 8)
            ).scalars().all() == [8]
        from platform_backend.modules.projects.repository import ProjectRepository
        from platform_backend.modules.projects.service import ProjectService
        from platform_backend.infrastructure.github import normalize_url
        from platform_backend.modules.identity.service import Principal
        from platform_backend.modules.data.repository import DataRepository
        from platform_backend.modules.data.service import DataService
        from platform_backend.modules.data.models import Scope

        admin = Principal("test", True)
        projects = ProjectService(
            ProjectRepository(isolated), {"github": normalize_url}
        )
        project = projects.create_project(admin, "Referenced")
        data = DataService(
            DataRepository(isolated),
            lambda value: "encrypted",
            lambda value: {},
            lambda *args: None,
        )
        data.create_cluster(
            admin,
            {
                "name": "PG",
                "kind": "postgresql",
                "engine": "postgresql",
                "management": "external",
                "bindings": [Scope(projectId=project.id)],
            },
        )
        with pytest.raises(DomainError, match="referenced"):
            projects.delete_project(admin, project.id, project.revision)

    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
        engine.dispose()


def test_http_api_worker_with_real_postgresql(database):
    from fastapi.testclient import TestClient
    from mock.app import create_app
    from mock.tests.test_projects import login
    from platform_backend.modules.data.service import AccessWorker
    from platform_backend.modules.identity.repository import IdentityRepository
    from platform_backend.modules.identity.service import Principal

    browser, resource, reader, writer, read_secret, write_secret, target = database
    app = create_app(delay=0)
    runtime = app.state.mock_runtime
    runtime.data_worker = AccessWorker(
        app.state.data,
        IdentityRepository(runtime.store.engine).principal,
        lambda id: app.state.secrets.reveal(Principal("service:test-data", True), id)[
            "value"
        ],
        browser,
    )
    with TestClient(app) as client:
        login(client)
        cluster = client.post(
            "/api/v1/data-clusters",
            json={
                "name": "Real PG",
                "kind": "postgresql",
                "engine": "postgresql",
                "management": "external",
                "bindings": [{"projectId": "lectify"}],
            },
        ).json()
        secret = client.post(
            "/api/v1/secrets", json={"name": "PG read", "value": read_secret}
        ).json()
        connection = client.post(
            "/api/v1/data-connections",
            json={
                "clusterId": cluster["id"],
                "name": "Read",
                "purpose": "browsing-read",
                "host": reader.host,
                "port": reader.port,
                "database": resource.name,
                "tlsMode": "disable",
                "credentialRef": secret["id"],
            },
        ).json()
        imported = client.post(
            "/api/v1/data-clusters/" + cluster["id"] + "/resources",
            json={
                "kind": "postgresql-database",
                "name": resource.name,
                "readConnectionId": connection["id"],
                "bindings": [{"projectId": "lectify"}],
            },
        ).json()
        response = client.post(
            "/api/v1/data-resources/" + imported["id"] + "/queries",
            json={"sql": "SELECT id,name FROM public.items ORDER BY id"},
            headers={"Idempotency-Key": "real-pg"},
        )
        assert response.status_code == 202
        path = "/api/v1/data-access-jobs/" + response.json()["id"]
        assert client.get(path).json()["status"] == "succeeded"
        result = client.get(path + "/result").json()
        assert result["rows"][1][0] == "9007199254740993"
        assert (
            client.get("/api/v1/data-connections/" + connection["id"]).json()["status"]
            == "available"
        )
