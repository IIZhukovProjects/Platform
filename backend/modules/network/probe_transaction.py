"""Append an inspection outbox under one parent lock, without granting traffic.

Configuration/withdrawal keep the exclusive network lock. Each probe creator
shares that authority lock and freezes catalog/secrets, while its parent row is
locked before reading the idempotency key and next sequence. Independent parents
may progress together; one parent still has a single ordered probe stream.
No private keys, positive health or new connection permission are issued here.
"""
from contextlib import contextmanager
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import authority_read_scope, authority_advisory_lock


@contextmanager
def probe_transaction(store, table, identity, *, authorize):
    with store.engine.connect() as connection:
        with connection.begin():
            with authority_read_scope(connection, True):
                if connection.dialect.name == 'sqlite':
                    connection.exec_driver_sql('BEGIN IMMEDIATE')
                authority_advisory_lock(connection, 721430)
                authority_advisory_lock(connection, 721411)
                # Reject an unassigned controller before disclosing whether a
                # delivery ID exists. Keep its identity/host locks until commit.
                scope = authorize(connection)
                parent = connection.execute(select(table.c.id).where(
                    table.c.id == identity).with_for_update()).first()
                if parent is None:
                    raise DomainError('not_found', 'Probe parent not found')
                yield connection, scope
