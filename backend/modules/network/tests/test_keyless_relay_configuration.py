"""Exit configuration is public; proxy TLS still requires audited authority."""
from concurrent.futures import ThreadPoolExecutor
import pytest
from sqlalchemy import event
from platform_backend.infrastructure.database import authority_is_read
from platform_backend.modules.vps.control_routes import transaction
from platform_backend.common.errors import DomainError
from .test_relay_delivery import setup
from .test_receipt_transactions import postgres_system


def issued(system, role):
    service, allocation, workload = setup(system)
    node = 'ru1' if role == 'proxy' else 'de'
    value = service.issue(workload, node, role,
                          None if role == 'proxy' else allocation['id'], 0, 'payload')
    return service, system.store.get_job(value['operationId']), workload


def test_exit_payload_is_shared_and_never_reads_or_writes_secrets(postgres_system, monkeypatch):
    system = postgres_system
    service, job, _ = issued(system, 'exit')
    monkeypatch.setattr(service.secrets, 'reveal', lambda *a, **k: pytest.fail('Exit read a private key'))
    modes = []; writes = []
    def observe(c, statement, *args):
        if any(getattr(statement, flag, False) for flag in ('is_insert', 'is_update', 'is_delete')):
            writes.append(statement)
        lock = getattr(statement, '_for_update_arg', None)
        if lock is not None: modes.append((authority_is_read(c), lock.read))
    event.listen(system.store.engine, 'before_execute', observe)
    try: value = service.authorize_job(job, read_keys=True)
    finally: event.remove(system.store.engine, 'before_execute', observe)
    assert value.operation == 'configure' and value.command['operation'] == 'configure'
    assert value.command['configuration']['spec'].get('tls') is None
    assert not writes and modes and all(mode and shared for mode, shared in modes)


def test_postgres_exit_payload_overlaps_another_shared_authority(postgres_system):
    system = postgres_system
    if system.store.engine.dialect.name != 'postgresql': pytest.skip('Real PostgreSQL locking required')
    service, job, _ = issued(system, 'exit')
    with ThreadPoolExecutor(max_workers=1) as pool, transaction(system.store, read_authority=True):
        assert pool.submit(service.authorize_job, job, read_keys=True).result(3).command is not None


def test_proxy_private_read_still_uses_exclusive_authority_and_commits_audit(postgres_system, monkeypatch):
    system = postgres_system
    from sqlalchemy import text
    service, job, _ = issued(system, 'proxy')
    original = service.secrets.reveal; modes = []
    def reveal(*args, **kwargs):
        modes.append(authority_is_read(kwargs['connection']))
        return original(*args, **kwargs)
    monkeypatch.setattr(service.secrets, 'reveal', reveal)
    with system.store.engine.connect() as c:
        before = c.scalar(text('SELECT count(*) FROM managed_secret_audit'))
    value = service.authorize_job(job, read_keys=True)
    assert value.command['configuration']['spec']['tls']['privateKey']
    assert modes and not any(modes)
    with system.store.engine.connect() as c:
        assert c.scalar(text('SELECT count(*) FROM managed_secret_audit')) == before + 1


def test_revocation_between_public_preflight_and_private_phase_is_revalidated(postgres_system, monkeypatch):
    system = postgres_system
    service, job, workload = issued(system, 'proxy')
    from contextlib import contextmanager
    from platform_backend.modules.network import relay_delivery
    original = relay_delivery.transaction; phases = []
    @contextmanager
    def boundary(store, *, read_authority=False):
        phases.append(read_authority)
        with original(store, read_authority=read_authority) as c: yield c
        if read_authority:
            system.workloads.repository.revoke(workload['id'])
    monkeypatch.setattr(relay_delivery, 'transaction', boundary)
    monkeypatch.setattr(service.secrets, 'reveal', lambda *a, **k: pytest.fail('Revoked controller read TLS'))
    with pytest.raises(DomainError): service.authorize_job(job, read_keys=True)
    assert phases == [True, False]
