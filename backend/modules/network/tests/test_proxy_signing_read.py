"""Private signing reads commit one audit-only transaction without caching keys."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import threading
import pytest
from sqlalchemy import create_engine, event, select, func, update
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.egress_contracts import InternetConfiguration
from platform_backend.modules.secrets.repository import audit, versions
from platform_backend.modules.secrets.protected_credentials import internal_credentials
from platform_backend.modules.secrets.catalog import Availability
from .test_receipt_transactions import postgres_system
from .test_egress_discovery import ADMIN


def proxy(system):
    return InternetConfiguration.model_validate(system.config).proxies[0]


def audits(system):
    with system.store.engine.connect() as c:
        return c.scalar(select(func.count()).select_from(audit))


def test_single_connection_one_commit_retains_private_read_audit(postgres_system):
    system = postgres_system
    engine = create_engine(system.store.engine.url, pool_size=1, max_overflow=0, pool_timeout=.2)
    original = system.service.secrets.repository.engine
    system.service.secrets.repository.engine = engine
    checkouts = []; commits = []; shared = []
    event.listen(engine, 'checkout', lambda *args: checkouts.append(True))
    event.listen(engine, 'commit', lambda *args: commits.append(True))
    def statement(c, cursor, sql, *args):
        if 'pg_advisory_xact_lock_shared' in sql:
            shared.append(sql)
    event.listen(engine, 'before_cursor_execute', statement)
    before = audits(system)
    try:
        value = system.service.proxy_signing_key(proxy(system))
        assert value == system.key
        assert len(checkouts) == len(commits) == 1
        assert len(shared)==1
        assert audits(system) == before + 1
    finally:
        system.service.secrets.repository.engine = original
        engine.dispose()


def test_metadata_writer_waits_until_audited_key_read_commits(postgres_system, monkeypatch):
    system = postgres_system; p = proxy(system)
    entered = threading.Event(); release = threading.Event(); started = threading.Event()
    original = system.service.secrets.reveal
    def reveal(*args, **kwargs):
        value = original(*args, **kwargs)
        entered.set()
        assert release.wait(5)
        return value
    monkeypatch.setattr(system.service.secrets, 'reveal', reveal)
    def archive():
        started.set()
        with system.service.secrets.repository.transaction() as records:
            secret = records.one(p.signingSecretRef)
            records.save(secret.model_copy(update={'status': 'archived'}))
    with ThreadPoolExecutor(max_workers=2) as pool:
        reading = pool.submit(system.service.proxy_signing_key, p)
        try:
            assert entered.wait(3)
            writing = pool.submit(archive)
            assert started.wait(3)
            with pytest.raises(TimeoutError):
                writing.result(.2)
        finally:
            release.set()
        assert reading.result(5) == system.key
        writing.result(5)
    with pytest.raises(DomainError):
        system.service.proxy_signing_key(p)


@pytest.mark.parametrize('fault', ['archived', 'rebound', 'superseded', 'purpose'])
def test_each_private_read_revalidates_current_metadata(postgres_system, fault):
    system = postgres_system; p = proxy(system)
    assert system.service.proxy_signing_key(p) == system.key
    with system.service.secrets.repository.transaction() as records:
        secret = records.one(p.signingSecretRef)
        if fault == 'archived':
            records.save(secret.model_copy(update={'status': 'archived'}))
        elif fault == 'rebound':
            records.save(secret.model_copy(update={'bindings': [Availability(projectId='project')]}))
        elif fault == 'superseded':
            records.save(secret.model_copy(update={'currentVersion': secret.currentVersion+1}))
        else:
            records.connection.execute(update(internal_credentials).where(
                internal_credentials.c.secret_id == secret.id).values(purpose='wrong-purpose'))
    before = audits(system)
    with pytest.raises(DomainError):
        system.service.proxy_signing_key(p)
    assert audits(system) == before


def test_invalid_crypto_material_still_commits_reveal_audit(postgres_system):
    system = postgres_system; p = proxy(system)
    # Corrupted storage fixture: exercise successful decrypt/audit followed by
    # crypto rejection; production never prints or caches the private value.
    storage = system.service.secrets.storage
    with system.service.secrets.repository.transaction() as records:
        original = system.service.secrets.reveal(ADMIN, p.signingSecretRef,
            p.signingSecretVersion, connection=records.connection)
        assert original['value'] == system.key
    # Use the actual storage encryption, retaining existing version metadata.
    _, ciphertext = storage.encrypt(p.signingSecretRef, p.signingSecretVersion, 'invalid signing material')
    with system.store.engine.begin() as c:
        c.execute(update(versions).where(versions.c.secret_id == p.signingSecretRef,
            versions.c.version == p.signingSecretVersion).values(ciphertext=ciphertext))
    before = audits(system)
    with pytest.raises((ValueError, DomainError)):
        system.service.proxy_signing_key(p)
    assert audits(system) == before + 1


def test_audited_signing_read_overlaps_public_catalog_readers(postgres_system):
    system=postgres_system;before=audits(system)
    with ThreadPoolExecutor(max_workers=1) as pool, system.store.engine.connect() as reader:
        reader.exec_driver_sql('SELECT pg_advisory_xact_lock_shared(721411)')
        task=pool.submit(system.service.proxy_signing_key,proxy(system))
        try:assert task.result(2)==system.key
        finally:reader.rollback()
    assert audits(system)==before+1


@pytest.mark.parametrize('operation',['save-secret','delete-audit','raw-cte','typed-cte','textual-cte'])
def test_audited_read_scope_rejects_non_audit_writes(postgres_system,operation):
    from sqlalchemy import delete
    system=postgres_system;p=proxy(system)
    with pytest.raises(ValueError,match='Audited secret read'):
        with system.service.secrets.repository.audited_read_transaction() as records:
            if operation=='save-secret':
                value=records.one(p.signingSecretRef);records.save(value.model_copy(update={'status':'archived'}))
            elif operation=='delete-audit':records.connection.execute(delete(audit))
            elif operation=='typed-cte':
                changed=delete(audit).returning(audit.c.id).cte('changed')
                records.connection.execute(select(changed.c.id))
            elif operation=='textual-cte':
                from sqlalchemy import text,String
                changed=text('DELETE FROM managed_secret_audit RETURNING id').columns(id=String).cte('changed')
                records.connection.execute(select(changed.c.id))
            else:records.connection.exec_driver_sql('WITH changed AS (DELETE FROM managed_secret_audit RETURNING id) SELECT count(*) FROM changed')
    assert system.service.proxy_signing_key(p)==system.key


def test_audited_read_scope_does_not_leak_into_later_metadata_transactions(postgres_system):
    from platform_backend.infrastructure.database import authority_is_read
    system=postgres_system;p=proxy(system)
    with system.service.secrets.repository.audited_read_transaction() as records:
        assert authority_is_read(records.connection)
        assert records.one(p.signingSecretRef).status=='active'
    with system.service.secrets.repository.transaction() as records:
        assert not authority_is_read(records.connection)
        value=records.one(p.signingSecretRef);records.save(value.model_copy(update={'status':'archived'}))
    with pytest.raises(DomainError):system.service.proxy_signing_key(p)
