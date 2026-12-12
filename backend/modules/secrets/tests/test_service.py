import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import select
from cryptography.fernet import Fernet
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.projects.service import ProjectService
from platform_backend.infrastructure.github import normalize_url
from platform_backend.infrastructure.encryption import encrypt_json, decrypt_json
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.modules.secrets.repository import SecretRepository, versions
from platform_backend.modules.secrets.service import SecretService
from platform_backend.modules.secrets.models import Availability
from platform_backend.common.errors import DomainError
from platform_backend.settings import Settings

ADMIN = Principal("admin", True)
TOKEN = "private-test-token-123"


def build_setup(store):
    catalog = ProjectRepository(store.engine)
    projects = ProjectService(catalog, {"github": normalize_url})
    a = projects.create_project(ADMIN, "A")
    b = projects.create_project(ADMIN, "B")
    app = projects.add_application(
        ADMIN,
        a.id,
        "API",
        "github",
        "https://github.com/example/api",
        None,
        ["test", "prod"],
    )
    env = projects.environments(ADMIN, app.id)[0]
    svc = projects.create_service(ADMIN, app.id, {"name": "API", "key": "api"})
    storage = EncryptedSecretStorage(Settings(), store.cipher)
    service = SecretService(
        SecretRepository(store.engine), catalog, storage,
        encrypt=lambda value: encrypt_json(store.cipher, value),
        decrypt=lambda token: decrypt_json(store.cipher, token),
    )
    bindings = [
        Availability(
            projectId=a.id, applicationId=app.id, environmentId=env.id, serviceId=svc.id
        ),
        Availability(projectId=b.id),
    ]
    secret = service.create(ADMIN, "API_TOKEN", "shared", bindings, TOKEN)
    return service, secret, a, b, app, env, svc, store


@pytest.fixture
def setup(store):
    return build_setup(store)


def user(project, *actions):
    return Principal("user", False, (("project", project.id, actions),))


def test_encrypted_context_and_audit(setup):
    service, secret, *_, store = setup
    with store.engine.connect() as connection:
        ciphertext = connection.execute(select(versions.c.ciphertext)).scalar_one()
    assert TOKEN not in ciphertext
    assert TOKEN not in secret.model_dump_json()
    assert service.reveal(ADMIN, secret.id) == {"value": TOKEN, "version": 1}
    with pytest.raises(DomainError, match="cannot be decrypted"):
        service.storage.decrypt("other-secret", 1, "platform-v1", ciphertext)
    events = service.history(ADMIN, secret.id, audit=True)
    assert [e.action for e in events] == ["create", "reveal"]
    assert TOKEN not in str(events)


def test_project_access_is_not_management(setup):
    service, secret, a, b, *_ = setup
    reader = user(b, "secret.read")
    assert service.get(reader, secret.id).bindings == [Availability(projectId=b.id)]
    assert len(service.history(reader, secret.id)) == 1
    assert len(service.list(reader)) == 1
    for operation in (
        lambda: service.reveal(reader, secret.id),
        lambda: service.update(reader, secret.id, 1, {}, "new"),
        lambda: service.archive(reader, secret.id, 1),
        lambda: service.history(reader, secret.id, audit=True),
    ):
        with pytest.raises(DomainError, match="Permission denied"):
            operation()
    assert service.reveal(user(a, "secret.reveal"), secret.id)["value"] == TOKEN
    assert service.list(Principal("outsider", False)) == []


def test_secret_directory_uses_shared_metadata_reads(setup):
    from sqlalchemy import event
    from platform_backend.infrastructure.database import authority_is_read

    service, secret, _, project, *_, store = setup
    reads = []

    def check(connection, statement, *args):
        if getattr(statement, 'is_select', False):
            assert authority_is_read(connection)
            reads.append(statement)
        assert not getattr(statement, 'is_dml', False)

    event.listen(store.engine, 'before_execute', check)
    try:
        result = service.list(user(project, 'secret.read'))
    finally:
        event.remove(store.engine, 'before_execute', check)
    assert reads and [item.id for item in result] == [secret.id]
    assert TOKEN not in str(result)


def assert_secret_pages(service, secret, a, b):
    reader = replace(user(a, 'secret.read'), session_id='one')
    bindings = [Availability(projectId=a.id)]
    instant = datetime(2030, 1, 1, 1, 0, 0, 789002, tzinfo=timezone.utc)

    def example(name, stamp=instant, available=bindings, status='active'):
        return secret.model_copy(update={
            'id': name, 'name': 'ПРИВЕТ%_', 'bindings': available,
            'createdAt': stamp, 'status': status,
        })

    with service.repository.transaction() as records:
        records.save(example('sec_a'), new=True)
        records.save(example('sec_b', instant.astimezone(timezone(timedelta(hours=3))), secret.bindings), new=True)
        records.save(example('sec_c', instant - timedelta(microseconds=1)), new=True)
        records.save(example('sec_archived', instant + timedelta(minutes=1), status='archived'), new=True)
        for i in range(5):
            records.save(example(f'sec_hidden{i}', instant + timedelta(minutes=1), [Availability(projectId=b.id)]), new=True)
        records.save(example('sec_wildcard').model_copy(update={'name': 'ПРИВЕТxx'}), new=True)

    def page(actor=reader, **options):
        return service.page(actor, **{'limit': 1, 'search': '  ПРИвеТ%_ ', 'status': 'active', **options})

    first = page()
    assert [value.id for value in first['items']] == ['sec_b']
    assert first['items'][0].bindings == [secret.bindings[0]] and first['hasMore']
    assert page(project_id=b.id) == {'items': [], 'nextCursor': None, 'hasMore': False}
    assert [value.id for value in page(status='archived')['items']] == ['sec_archived']
    cursor = first['nextCursor']
    for actor, options in [
        (reader, {'search': 'привет'}),
        (reader, {'status': 'archived'}),
        (reader, {'project_id': a.id}),
        (replace(reader, session_id='two'), {}),
        (replace(reader, user_id='other'), {}),
        (replace(reader, grants=()), {}),
    ]:
        with pytest.raises(DomainError, match='Invalid or expired cursor'):
            page(actor, cursor=cursor, **options)
    with pytest.raises(DomainError, match='Invalid or expired cursor'):
        page(cursor='!' + cursor[1:])

    first_secret = service.get(ADMIN, 'sec_b')
    service.archive(ADMIN, first_secret.id, first_secret.revision)
    with service.repository.transaction() as records:
        records.save(example('sec_added', instant + timedelta(hours=1)), new=True)
    second = page(cursor=cursor, limit=2)
    assert [value.id for value in second['items']] == ['sec_a', 'sec_c']
    assert not second['hasMore'] and second['nextCursor'] is None


def test_secret_pages_apply_acl_filters_order_before_limit(setup):
    service, secret, a, b, *_ = setup
    assert_secret_pages(service, secret, a, b)


def test_versions_conflicts_archive(setup):
    service, secret, *_ = setup
    updated = service.update(
        ADMIN, secret.id, 1, {"description": "changed"}, "replacement"
    )
    assert updated.currentVersion == 2 and updated.revision == 2
    assert service.reveal(ADMIN, secret.id, 1)["value"] == TOKEN
    assert service.reveal(ADMIN, secret.id)["value"] == "replacement"
    with pytest.raises(DomainError, match="reload"):
        service.update(ADMIN, secret.id, 1, {}, "stale")
    assert len(service.history(ADMIN, secret.id)) == 2
    service.archive(ADMIN, secret.id, 2)
    with pytest.raises(DomainError, match="archived"):
        service.reveal(ADMIN, secret.id)
    with pytest.raises(DomainError, match="Archived"):
        service.update(ADMIN, secret.id, 3, {}, "changed")


def test_invalid_and_duplicate_bindings_are_atomic(setup):
    service, secret, a, b, app, env, svc, _ = setup
    invalid = Availability(projectId=b.id, applicationId=app.id, serviceId=svc.id)
    for bindings in ([invalid], [secret.bindings[0], secret.bindings[0]]):
        with pytest.raises(DomainError):
            service.update(ADMIN, secret.id, 1, {"bindings": bindings}, "must-not-save")
    assert service.get(ADMIN, secret.id).revision == 1
    assert len(service.history(ADMIN, secret.id)) == 1


def test_concurrent_value_updates_have_one_winner(setup):
    service, secret, *_ = setup

    def run(value):
        try:
            service.update(ADMIN, secret.id, 1, {}, value)
            return True
        except DomainError as exc:
            assert exc.code == "revision_mismatch"
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(run, ["first", "second"])) == 1
    assert len(service.history(ADMIN, secret.id)) == 2


def test_keyring_old_versions_remain_readable(tmp_path):
    path = tmp_path / "keys.json"
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    path.write_text(json.dumps({"active": "old", "keys": {"old": old}}))
    settings = Settings(secret_keyring_file=str(path))
    storage = EncryptedSecretStorage(settings)
    key, ciphertext = storage.encrypt("sec", 1, TOKEN)
    path.write_text(json.dumps({"active": "new", "keys": {"old": old, "new": new}}))
    storage = EncryptedSecretStorage(settings)
    assert storage.active_key == "new"
    assert storage.decrypt("sec", 1, key, ciphertext) == TOKEN
    assert storage.encrypt("sec", 2, "next")[0] == "new"


def test_postgres_migration_and_shared_secret(tmp_path):
    import os
    from types import SimpleNamespace
    from uuid import uuid4
    from sqlalchemy import create_engine, delete
    from platform_backend.modules.vps.schema import initialize, versions as migrations
    from platform_backend.modules.secrets.repository import TABLES

    url = os.environ.get("PLATFORM_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set PLATFORM_TEST_POSTGRES_URL")
    engine = create_engine(url)
    schema = "secrets_test_" + uuid4().hex
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE SCHEMA " + schema)
    isolated = engine.execution_options(schema_translate_map={None: schema})
    try:
        initialize(isolated)
        with isolated.begin() as connection:
            for table in reversed(TABLES):
                table.drop(connection)
            connection.execute(delete(migrations).where(migrations.c.version == 7))
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: initialize(isolated), range(3)))
        backing = SimpleNamespace(engine=isolated, cipher=Fernet(Fernet.generate_key()))
        service, secret, a, b, *_ = build_setup(backing)
        assert service.reveal(user(b, "secret.reveal"), secret.id)["value"] == TOKEN
        assert len(service.get(ADMIN, secret.id).bindings) == 2
        assert_secret_pages(service, secret, a, b)

        def change(value):
            try:
                service.update(ADMIN, secret.id, 1, {}, value)
                return True
            except DomainError as exc:
                assert exc.code == "revision_mismatch"
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sum(pool.map(change, ["one", "two"])) == 1
        assert len(service.history(ADMIN, secret.id)) == 2
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
        engine.dispose()


def test_binding_management_requires_global_and_target_permissions(setup):
    service, secret, a, b, *_ = setup
    project_writer = user(a, "secret.read", "project.update")
    with pytest.raises(DomainError):
        service.update(project_writer, secret.id, 1, {"bindings": []})
    binder = Principal(
        "binder",
        False,
        (("platform", None, ("secret.bind",)), ("project", a.id, ("project.update",))),
    )
    # Cannot silently remove the other project's access.
    with pytest.raises(DomainError):
        service.update(
            binder, secret.id, 1, {"bindings": [Availability(projectId=a.id)]}
        )
    creator = Principal(
        "creator", False, (("platform", None, ("secret.create", "project.update")),)
    )
    with pytest.raises(DomainError):
        service.create(creator, "Denied", "", [Availability(projectId=a.id)], "hidden")
    binder = Principal(
        "binder", False, (("platform", None, ("secret.bind", "project.update")),)
    )
    updated = service.update(
        binder, secret.id, 1, {"bindings": [Availability(projectId=a.id)]}
    )
    assert len(updated.bindings) == 1 and updated.currentVersion == 1
    with pytest.raises(DomainError):
        service.update(binder, secret.id, 2, {}, "cannot-change-value")
