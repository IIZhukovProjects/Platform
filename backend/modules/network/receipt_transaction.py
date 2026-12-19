"""Commit one locked receipt while sharing immutable authority checks.

An ACK changes neither permission nor configuration. Freeze those with shared
locks, and lock the exact receipt row exclusively BEFORE reading its previous
JSON value. Different receipts may progress together; paired writes to the same
receipt must serialize. Grant issue, withdrawal and revocation keep their normal
exclusive authority path. This scope must never reveal/audit private keys.
"""
from contextlib import contextmanager
from sqlalchemy import select
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.database import authority_read_scope, authority_advisory_lock


@contextmanager
def receipt_transaction(store, table, identity, *, user_owned=False):
    with store.engine.connect() as connection:
        with connection.begin():
            with authority_read_scope(connection, True):
                if connection.dialect.name == 'sqlite':
                    connection.exec_driver_sql('BEGIN IMMEDIATE')
                authority_advisory_lock(connection, 721430)
                if user_owned:
                    # Session/role mutations retain their exclusive identity lock.
                    authority_advisory_lock(connection, 721410)
                # Catalog/key authority precedes every host/receipt row lock.
                # A catalog writer may enqueue work against the same host.
                authority_advisory_lock(connection, 721411)
                row = connection.execute(select(table.c.id).where(
                    table.c.id == identity).with_for_update()).first()
                if row is None:
                    raise DomainError('not_found', 'Receipt target not found')
                yield connection
