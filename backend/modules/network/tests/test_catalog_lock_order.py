"""Catalog writers must never wait on a network reader waiting for catalog."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import pytest
from sqlalchemy import event, select, update
from platform_backend.infrastructure.database import authority_advisory_lock
from platform_backend.modules.vps.repository import hosts, jobs
from .test_receipt_transactions import postgres_system


@pytest.mark.parametrize('scope', ['control', 'receipt', 'egress'])
def test_catalog_barrier_precedes_host_rows(postgres_system, scope):
    system = postgres_system
    job = system.store.enqueue('ru1', 'vps.observe', {}, 'lock-order')
    requested = threading.Event()
    def before(connection, cursor, statement, *args):
        if threading.current_thread().name.startswith('catalog-reader') and 'pg_advisory_xact_lock_shared(721411)' in statement:
            requested.set()
    def read():
        from contextlib import contextmanager
        from platform_backend.modules.vps.control_routes import transaction
        from platform_backend.modules.network.receipt_transaction import receipt_transaction
        @contextmanager
        def selected():
            if scope == 'control':
                with transaction(system.store, read_authority=True) as c: yield c
            elif scope == 'receipt':
                with receipt_transaction(system.store, jobs, job['id']) as c: yield c
            else:
                with system.service.repository.transaction(read_authority=True) as records: yield records.connection
        with selected() as c:
            c.execute(select(hosts.c.id).where(hosts.c.id == 'ru1').with_for_update(read=True)).first()
            authority_advisory_lock(c, 721411)
            return True
    event.listen(system.store.engine, 'before_cursor_execute', before)
    try:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='catalog-reader') as pool:
            with system.store.engine.begin() as writer:
                writer.exec_driver_sql("SET LOCAL lock_timeout='2s'")
                writer.exec_driver_sql('SELECT pg_advisory_xact_lock(721411)')
                pending = pool.submit(read)
                assert requested.wait(3)
                # With the old order the reader already holds SHARE on ru1 and
                # waits for this writer's catalog lock: this UPDATE times out.
                writer.execute(update(hosts).where(hosts.c.id == 'ru1').values(updated_at=time.time()))
            assert pending.result(5)
    finally:
        event.remove(system.store.engine, 'before_cursor_execute', before)
