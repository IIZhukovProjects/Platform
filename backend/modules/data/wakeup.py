"""Wake the durable data worker after an enqueue commits on PostgreSQL."""

from contextlib import contextmanager
import select

from sqlalchemy.exc import SQLAlchemyError


CHANNEL = "platform_data_access_jobs"


@contextmanager
def access_waiter(engine, stopped, interval):
    """A missing signal or listener always falls back to the existing poll."""
    if (engine.dialect.name, engine.dialect.driver) != ("postgresql", "psycopg"):
        yield lambda: stopped.wait(interval)
        return
    import psycopg

    listener = None

    def disconnect():
        nonlocal listener
        if listener is not None:
            try:
                # Do not let a LISTEN session reenter the general-purpose pool.
                listener.invalidate()
            finally:
                listener.close()
                listener = None

    def wait_for_work():
        nonlocal listener
        if stopped.is_set():
            return
        try:
            if listener is None:
                listener = engine.connect()
                listener.execution_options(isolation_level="AUTOCOMMIT")
                listener.exec_driver_sql("LISTEN " + CHANNEL)
                # Recheck the queue after registration to close the race
                # between a negative claim and the first LISTEN.
                return
            driver = listener.connection.driver_connection
            if driver.pgconn.notifies() is None:
                if not select.select([driver.fileno()], [], [], interval)[0]:
                    return
                driver.pgconn.consume_input()
            while driver.pgconn.notifies() is not None:
                pass
        except (OSError, ValueError, psycopg.Error, SQLAlchemyError):
            disconnect()
            stopped.wait(interval)

    try:
        yield wait_for_work
    finally:
        disconnect()
