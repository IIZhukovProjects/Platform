from datetime import datetime, timezone
import os
import threading

import pytest
from sqlalchemy import create_engine, select, text

from platform_backend.modules.data.models import AccessJob
from platform_backend.modules.data.repository import DataRepository, clusters, jobs, resources
from platform_backend.modules.data.wakeup import CHANNEL, access_waiter


def test_job_status_projection_omits_encrypted_result():
    engine = create_engine("sqlite://")
    # Exercise the actual queue projection, including the legacy request field.
    for table in (clusters, resources, jobs):
        table.create(engine)
    repository = DataRepository(engine)
    job = AccessJob(
        id="job", resourceId="resource", actorId="user", action="keys.mutate",
        write=True, status="queued", requestedAt=datetime.now(timezone.utc),
    )
    try:
        with repository.transaction() as records:
            records.connection.execute(clusters.insert().values(id="cluster", payload="{}"))
            records.connection.execute(resources.insert().values(
                id="resource", cluster_id="cluster", payload="{}",
            ))
            records.enqueue(job, "encrypted input", "key", "digest")
            records.save_job(job, result="encrypted result")
        with repository.read_transaction() as records:
            row = records.job_row(job.id, include_result=False)
            assert row == {"payload": job.model_dump_json(), "input": "encrypted input"}
            assert records.job_row(job.id)["result"] == "encrypted result"
    finally:
        engine.dispose()


@pytest.mark.parametrize("committed", [True, False])
def test_postgres_waiter_uses_only_committed_notification(committed):
    url = os.environ.get("PLATFORM_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set PLATFORM_TEST_POSTGRES_URL for the isolated wakeup check")
    engine = create_engine(url)
    subscribed = threading.Event()
    awake = threading.Event()
    stopped = threading.Event()

    def idle_worker():
        with access_waiter(engine, stopped, 2.0) as wait_for_work:
            wait_for_work()
            subscribed.set()
            wait_for_work()
            awake.set()

    worker = threading.Thread(target=idle_worker, daemon=True)
    worker.start()
    try:
        assert subscribed.wait(2)
        with engine.connect() as connection:
            transaction = connection.begin()
            connection.execute(text("SELECT pg_notify(:channel, '')"), {"channel": CHANNEL})
            assert not awake.wait(0.10)
            if committed:
                transaction.commit()
                assert awake.wait(1)
            else:
                transaction.rollback()
                assert not awake.wait(0.25)
                assert awake.wait(2)
        worker.join(timeout=3)
        assert not worker.is_alive()
        with engine.connect() as connection:
            assert connection.execute(select(1)).scalar_one() == 1
            assert not connection.exec_driver_sql("SELECT pg_listening_channels()").all()
    finally:
        stopped.set()
        worker.join(timeout=3)
        engine.dispose()
