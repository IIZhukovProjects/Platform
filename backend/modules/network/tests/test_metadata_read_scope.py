"""Repeated metadata reads must not hide edits or escape a transaction."""
import pytest
from sqlalchemy import MetaData, Table, Column, Integer, insert, select, update, text
from platform_backend.infrastructure.database import authority_read_scope, authority_advisory_lock
from platform_backend.infrastructure.metadata_reads import metadata_read, metadata_reads
from platform_backend.modules.network.tests.test_receipt_transactions import postgres_system


def test_guard_requires_transaction_and_both_authority_barriers(postgres_system):
    with postgres_system.store.engine.connect() as c:
        with pytest.raises(ValueError):
            with metadata_reads(c): pass
        with c.begin():
            with pytest.raises(ValueError):
                with metadata_reads(c): pass
            with authority_read_scope(c, True):
                authority_advisory_lock(c, 721430)
                with pytest.raises(ValueError):
                    with metadata_reads(c): pass
                authority_advisory_lock(c, 721411)
                with metadata_reads(c):
                    assert metadata_read(c, ('value',), lambda: 1) == 1


def test_reuse_copies_and_invalidation_for_writes_savepoints_and_new_transactions(postgres_system):
    engine = postgres_system.store.engine
    table = Table('scope_probe', MetaData(), Column('value', Integer, primary_key=True))
    table.create(engine)
    with engine.begin() as c: c.execute(insert(table).values(value=1))
    calls = []
    def read(c):
        calls.append(True)
        return {'values': [c.scalar(select(table.c.value))]}
    with engine.connect() as c:
        with c.begin(), authority_read_scope(c, True):
            for key in (721430, 721411): authority_advisory_lock(c, key)
            with metadata_reads(c):
                value = metadata_read(c, 'row', lambda: read(c))
                value['values'].append(999)
                assert metadata_read(c, 'row', lambda: read(c)) == {'values': [1]}
                assert len(calls) == 1
                c.execute(update(table).values(value=2))
                assert metadata_read(c, 'row', lambda: read(c)) == {'values': [2]}
                with c.begin_nested() as savepoint:
                    c.execute(update(table).values(value=3))
                    assert metadata_read(c, 'row', lambda: read(c)) == {'values': [3]}
                    savepoint.rollback()
                assert metadata_read(c, 'row', lambda: read(c)) == {'values': [2]}
                c.execute(text('UPDATE scope_probe SET value = 4'))
                assert metadata_read(c, 'row', lambda: read(c)) == {'values': [4]}
            c.rollback()
        assert 'platform_frozen_metadata_reads' not in c.info
        c.begin()
        with authority_read_scope(c, True):
            for key in (721430, 721411): authority_advisory_lock(c, key)
            with metadata_reads(c):
                assert metadata_read(c, 'row', lambda: read(c)) == {'values': [1]}
                c.rollback()
                c.begin()
                assert metadata_read(c, 'row', lambda: read(c)) == {'values': [1]}
        c.rollback()
    with engine.begin() as c:
        c.execute(update(table).values(value=5))
    with engine.begin() as c:
        assert metadata_read(c, 'row', lambda: read(c)) == {'values': [5]}
