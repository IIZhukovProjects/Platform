"""Verify queue ownership and idempotency against the running PostgreSQL."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from platform_backend.modules.vps.repository import Store, metadata, hosts
from platform_backend.modules.vps import service as state

url = os.environ["DATABASE_URL"]
engine = create_engine(url)
schema = "pilot_" + uuid4().hex
with engine.begin() as c:
    c.exec_driver_sql("CREATE SCHEMA " + schema)
try:
    value = object.__new__(Store)
    from pathlib import Path

    value.state_dir = Path("/tmp")
    value.cipher = Fernet(Fernet.generate_key())
    value.engine = engine.execution_options(schema_translate_map={None: schema})
    state.initialize(value)
    import time
    from sqlalchemy import insert
    with value.engine.begin() as connection:
        connection.execute(insert(hosts).values(
            id="test-host", name="postgres-test", mesh_ip="10.77.0.1", status="ready",
            public=json.dumps({"sshHost":"192.0.2.1","sshPort":22,"sshUser":"root"}),
            credential=value.encrypt({"agent_token":"test-only-agent-token-long-enough"}),
            observation="{}", updated_at=time.time(),
        ))
    with ThreadPoolExecutor(max_workers=8) as pool:
        agents = list(pool.map(lambda _: state.ensure_agent(value, "test-host"), range(8)))
    assert len({a["id"] for a in agents}) == 1
    spec = {"hostId":"test-host", "profile":"test-only", "agent":{"token":"private-test-value"}}
    with ThreadPoolExecutor(max_workers=8) as pool:
        snapshots = list(pool.map(lambda _: state.persist_spec(value, "test-host", spec), range(8)))
    assert {s["generation"] for s in snapshots} == {1}
    with ThreadPoolExecutor(max_workers=8) as pool:
        enqueued = list(
            pool.map(
                lambda _: value.enqueue(
                    "test-host", "vps.command", {"argv": ["true"]}, "same-key"
                ),
                range(8),
            )
        )
    assert len({r["id"] for r in enqueued}) == 1
    with ThreadPoolExecutor(max_workers=8) as pool:
        claimed = list(pool.map(lambda n: value.claim("owner-" + str(n)), range(8)))
    active = [r for r in claimed if r]
    assert len(active) == 1
    job = active[0]
    assert value.heartbeat(job)
    stale = dict(job, fence=job["fence"] - 1)
    assert not value.finish(stale, "succeeded")
    assert value.finish(job, "succeeded")
    assert not value.finish(job, "failed")
    long_job = value.enqueue("test-host", "vps.command", {"argv": ["sleep", "30"]}, "long-control")
    control = value.claim("control", lane="control")
    assert control["id"] == long_job["id"]
    measured = value.enqueue("test-host", "vps.observe", {}, "during-control")
    with ThreadPoolExecutor(max_workers=8) as pool:
        observers = list(pool.map(lambda n: value.claim("metrics-" + str(n), lane="observe"), range(8)))
    measuring = [row for row in observers if row]
    assert len(measuring) == 1 and measuring[0]["id"] == measured["id"]
    assert value.claim("other-control", lane="control") is None
    assert value.finish(measuring[0], "succeeded")
    assert value.finish(control, "succeeded")
    print(
        json.dumps(
            {
                "postgresIdempotencyConcurrent": True,
                "singleLeaseOwner": True,
                "staleFenceRejected": True,
                "terminalFinalizationGuard": True,
                "sharedAgentIdentityConcurrent": True,
                "immutableConfigurationDedupConcurrent": True,
                "observationLaneDuringControl": True,
            }
        )
    )
finally:
    with engine.begin() as c:
        c.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
