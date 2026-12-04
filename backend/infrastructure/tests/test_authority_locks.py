"""Shared authority readers must still exclude revocation and exclusive ACKs."""
from types import SimpleNamespace
import os,uuid
import pytest
from sqlalchemy import create_engine,MetaData,Table,Column,Integer,Boolean,select,insert,update,func
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError
from platform_backend.infrastructure.database import authority_is_read,authority_read_scope,authority_advisory_lock,authority_transaction
from platform_backend.modules.vps.control_routes import transaction


def test_scope_restores_pool_state_on_success_exception_and_nested_writer():
    connection=SimpleNamespace(info={})
    assert not authority_is_read(connection)
    with authority_read_scope(connection,True):
        assert authority_is_read(connection)
        with authority_read_scope(connection):assert not authority_is_read(connection)
        assert authority_is_read(connection)
        with pytest.raises(ValueError):
            with authority_read_scope(connection,True):raise ValueError('guard failed')
        assert authority_is_read(connection)
    assert connection.info=={}


def test_lock_modes_default_exclusive_and_require_exact_key():
    calls=[];connection=SimpleNamespace(info={},dialect=SimpleNamespace(name='postgresql'),exec_driver_sql=calls.append)
    authority_advisory_lock(connection,721430)
    with authority_read_scope(connection,True):authority_advisory_lock(connection,721430)
    authority_advisory_lock(connection,721411)
    assert calls==['SELECT pg_advisory_xact_lock(721430)','SELECT pg_advisory_xact_lock_shared(721430)','SELECT pg_advisory_xact_lock(721411)']
    for key in (True,0,-1,'721430',2**63):
        with pytest.raises(ValueError):authority_advisory_lock(connection,key)
    statement=select(1).with_for_update(read=True)
    assert str(statement.compile(dialect=postgresql.dialect())).endswith('FOR SHARE')
    assert str(select(1).with_for_update().compile(dialect=postgresql.dialect())).endswith('FOR UPDATE')


@pytest.mark.parametrize('reader',[False,True])
@pytest.mark.parametrize('failed',[False,True])
def test_authority_completion_rolls_back_pure_reads_and_failures_but_commits_writes(reader,failed):
    from sqlalchemy import event
    engine=create_engine('sqlite://');events=[]
    table=Table('authority_completion',MetaData(),Column('value',Integer,primary_key=True))
    table.create(engine)
    def committed(c):events.append('commit')
    def rolled_back(c):events.append('rollback')
    event.listen(engine,'commit',committed);event.listen(engine,'rollback',rolled_back)
    try:
        def execute():
            with authority_transaction(engine,read_authority=reader) as c:
                assert authority_is_read(c)==reader
                if reader:assert c.scalar(select(func.count()).select_from(table))==0
                else:c.execute(insert(table).values(value=1))
                if failed:raise ValueError('authorization failed')
        if failed:
            with pytest.raises(ValueError):execute()
        else:execute()
        assert events==['rollback' if reader or failed else 'commit']
        with engine.connect() as c:
            assert not authority_is_read(c)
            assert c.scalar(select(func.count()).select_from(table))==int(not reader and not failed)
    finally:engine.dispose()


@pytest.fixture
def postgres():
    url=os.environ.get('PLATFORM_TEST_POSTGRES_URL')
    if not url:pytest.skip('Set PLATFORM_TEST_POSTGRES_URL for real lock tests')
    engine=create_engine(url,pool_size=4);name='authority_'+uuid.uuid4().hex
    table=Table(name,MetaData(),Column('id',Integer,primary_key=True),Column('revoked',Boolean,nullable=False))
    table.create(engine)
    with engine.begin() as c:c.execute(insert(table).values(id=1,revoked=False))
    try:yield engine,table,int(uuid.uuid4().hex[:15],16)
    finally:table.drop(engine);engine.dispose()


def test_postgres_readers_overlap_but_block_revocation_until_both_release(postgres):
    engine,table,key=postgres
    with engine.connect() as a,engine.connect() as b,engine.connect() as writer:
        ta=a.begin();tb=b.begin()
        with authority_read_scope(a,True),authority_read_scope(b,True):
            for c in (a,b):
                c.exec_driver_sql("SET LOCAL lock_timeout='200ms'")
                authority_advisory_lock(c,key)
                assert not c.execute(select(table.c.revoked).with_for_update(read=authority_is_read(c))).scalar_one()
            assert not writer.exec_driver_sql('SELECT pg_try_advisory_xact_lock('+str(key)+')').scalar_one()
            writer.rollback();writer.exec_driver_sql("SET LOCAL lock_timeout='50ms'")
            with pytest.raises(DBAPIError):writer.execute(update(table).values(revoked=True))
            writer.rollback();ta.commit()
            assert not writer.exec_driver_sql('SELECT pg_try_advisory_xact_lock('+str(key)+')').scalar_one()
            writer.rollback();tb.commit()
        authority_advisory_lock(writer,key);writer.execute(update(table).values(revoked=True));writer.commit()
        with authority_read_scope(a,True):
            authority_advisory_lock(a,key)
            assert a.execute(select(table.c.revoked).with_for_update(read=authority_is_read(a))).scalar_one()
        a.rollback()


def test_postgres_ack_default_remains_exclusive_and_transaction_scope_cleans_pool(postgres):
    engine,table,key=postgres
    with engine.connect() as ack,engine.connect() as reader:
        authority_advisory_lock(ack,key)
        assert not reader.exec_driver_sql('SELECT pg_try_advisory_xact_lock_shared('+str(key)+')').scalar_one()
        ack.rollback();reader.rollback()
        ack.execute(select(table).with_for_update())
        reader.exec_driver_sql("SET LOCAL lock_timeout='50ms'")
        with pytest.raises(DBAPIError):reader.execute(select(table).with_for_update(read=True))
        reader.rollback();ack.rollback()
    store=SimpleNamespace(engine=engine)
    with transaction(store,read_authority=True) as c:
        assert authority_is_read(c)
    with transaction(store) as c:
        assert not authority_is_read(c)
    with pytest.raises(ValueError):
        with transaction(store,read_authority=True):raise ValueError('failed authorization')
    with transaction(store) as c:assert not authority_is_read(c)


def test_postgres_repeated_lock_avoids_roundtrips_but_holds_until_completion(postgres):
    from sqlalchemy import event
    engine,_,key=postgres;queries=[]
    def before(c,cursor,statement,*args):
        if statement.startswith('SELECT pg_advisory_xact_lock'):queries.append(statement)
    with engine.connect() as c,engine.connect() as other:
        event.listen(c,'before_cursor_execute',before)
        with authority_read_scope(c,True):
            for _ in range(6):authority_advisory_lock(c,key)
            assert len(queries)==1
            assert not other.exec_driver_sql(f'SELECT pg_try_advisory_xact_lock({key})').scalar_one()
            other.rollback();c.rollback()
            authority_advisory_lock(c,key)
            assert len(queries)==2 # New transaction must reacquire.
        c.commit()
        assert other.exec_driver_sql(f'SELECT pg_try_advisory_xact_lock({key})').scalar_one()


def test_postgres_shared_lock_still_upgrades_and_exclusive_covers_shared(postgres):
    from sqlalchemy import event
    engine,_,key=postgres;queries=[]
    with engine.connect() as c,engine.connect() as other:
        event.listen(c,'before_cursor_execute',lambda c,cur,s,*a:queries.append(s) if s.startswith('SELECT pg_advisory_xact_lock') else None)
        with authority_read_scope(c,True):authority_advisory_lock(c,key)
        authority_advisory_lock(c,key)
        with authority_read_scope(c,True):authority_advisory_lock(c,key)
        authority_advisory_lock(c,key)
        assert queries==[f'SELECT pg_advisory_xact_lock_shared({key})',f'SELECT pg_advisory_xact_lock({key})']
        assert not other.exec_driver_sql(f'SELECT pg_try_advisory_xact_lock_shared({key})').scalar_one()
        other.rollback();c.rollback()


def test_postgres_savepoint_rollback_cannot_leave_false_lock_proof(postgres):
    engine,_,key=postgres
    with engine.connect() as c,engine.connect() as other:
        with c.begin():
            nested=c.begin_nested();authority_advisory_lock(c,key);nested.rollback()
            assert other.exec_driver_sql(f'SELECT pg_try_advisory_xact_lock({key})').scalar_one()
            other.rollback()
            authority_advisory_lock(c,key)
            assert not other.exec_driver_sql(f'SELECT pg_try_advisory_xact_lock({key})').scalar_one()
            other.rollback()


def test_postgres_savepoint_upgrade_rollback_retains_only_outer_shared_lock(postgres):
    engine,_,key=postgres
    with engine.connect() as c,engine.connect() as other:
        with authority_read_scope(c,True):authority_advisory_lock(c,key)
        nested=c.begin_nested();authority_advisory_lock(c,key);nested.rollback()
        assert other.exec_driver_sql(f'SELECT pg_try_advisory_xact_lock_shared({key})').scalar_one()
        other.rollback()
        authority_advisory_lock(c,key) # Must upgrade again after rollback.
        assert not other.exec_driver_sql(f'SELECT pg_try_advisory_xact_lock_shared({key})').scalar_one()
        other.rollback();c.rollback()


def test_postgres_failed_acquisition_is_never_cached(postgres):
    engine,_,key=postgres
    with engine.connect() as c,engine.connect() as blocker:
        authority_advisory_lock(blocker,key)
        c.exec_driver_sql("SET LOCAL lock_timeout='50ms'")
        with pytest.raises(DBAPIError):authority_advisory_lock(c,key)
        c.rollback();blocker.rollback()
        authority_advisory_lock(c,key)
        assert not blocker.exec_driver_sql(f'SELECT pg_try_advisory_xact_lock_shared({key})').scalar_one()
        blocker.rollback();c.rollback()


def test_postgres_pool_recheckout_reacquires_previous_transaction_lock(postgres):
    from sqlalchemy import event
    engine,_,key=postgres;queries=[]
    def before(c,cursor,statement,*args):
        if statement==f'SELECT pg_advisory_xact_lock({key})':queries.append(statement)
    event.listen(engine,'before_cursor_execute',before)
    try:
        for _ in range(3):
            with engine.connect() as c:
                authority_advisory_lock(c,key);authority_advisory_lock(c,key)
        assert len(queries)==3
    finally:event.remove(engine,'before_cursor_execute',before)
