"""Existing v44 installs must receive diagnostics storage without a fresh DB."""
import pytest
from sqlalchemy import create_engine, delete, insert, inspect, select, text
from platform_backend.modules.vps.schema import initialize, versions
from platform_backend.modules.delivery.step_logs import logs


@pytest.mark.parametrize("partial_table", [False, True])
def test_v44_upgrade_creates_logs_and_index_and_repeated_startup_retains_data(tmp_path, partial_table):
    engine = create_engine("sqlite:///" + str(tmp_path / "v44.db"))
    try:
        initialize(engine)
        with engine.begin() as connection:
            connection.execute(delete(versions).where(versions.c.version >= 45))
            logs.drop(connection)
            connection.execute(text("CREATE TABLE upgrade_witness (value TEXT NOT NULL)"))
            connection.execute(text("INSERT INTO upgrade_witness VALUES ('preserve old data')"))
            if partial_table:
                logs.create(connection)
                for index in logs.indexes:
                    index.drop(connection)
        assert 45 not in version_set(engine)
        assert ("delivery_step_logs" in inspect(engine).get_table_names()) is partial_table
        initialize(engine)
        assert version_set(engine) == set(range(1, 46))
        assert "ix_delivery_step_logs_created" in {
            index["name"] for index in inspect(engine).get_indexes("delivery_step_logs")
        }
        with engine.begin() as connection:
            connection.execute(insert(logs).values(operation="upgrade-op", step="upgrade-step", sequence=0,
                stream="event", text="retained diagnostics", created=1.0))
        initialize(engine)
        initialize(engine)
        with engine.connect() as connection:
            assert connection.execute(select(logs.c.text)).scalars().all() == ["retained diagnostics"]
            assert connection.execute(text("SELECT value FROM upgrade_witness")).scalar_one() == "preserve old data"
            assert connection.execute(select(versions.c.version).where(versions.c.version == 45)).scalars().all() == [45]
    finally:
        engine.dispose()


def version_set(engine):
    with engine.connect() as connection:
        return set(connection.execute(select(versions.c.version)).scalars())
