"""Concurrent API replicas share one proxy desired state and node reservation."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.service import Principal
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.traffic.models import PoolSpec
from platform_backend.modules.traffic.repository import (
    TrafficRepository,
    certificate_runs,
    certificates,
    nodes,
    pools,
    references,
)
from platform_backend.modules.traffic.service import TrafficService
from platform_backend.modules.vps.repository import Store, hosts
from platform_backend.modules.vps.schema import initialize, versions
from sqlalchemy import create_engine, delete, insert

pytestmark = pytest.mark.skipif(
    not os.environ.get("PLATFORM_TEST_POSTGRES_URL"),
    reason="Set PLATFORM_TEST_POSTGRES_URL",
)


def test_migration_18_and_concurrent_pool_mutations(tmp_path):
    url = os.environ["PLATFORM_TEST_POSTGRES_URL"]
    engine = create_engine(url)
    schema = "traffic_test_" + uuid4().hex
    with engine.begin() as c:
        c.exec_driver_sql("CREATE SCHEMA " + schema)
    isolated = engine.execution_options(schema_translate_map={None: schema})
    initialize(isolated)
    original = Store(url, Fernet.generate_key(), tmp_path)
    original.engine.dispose()
    original.engine = isolated
    try:
        with isolated.begin() as c:
            for table in (references, certificate_runs, certificates, nodes, pools):
                table.drop(c)
            c.execute(delete(versions).where(versions.c.version == 18))
        with ThreadPoolExecutor(max_workers=3) as parallel:
            list(parallel.map(lambda _: initialize(isolated), range(3)))
        with isolated.begin() as c:
            c.execute(
                insert(hosts).values(
                    id="edge",
                    name="edge",
                    mesh_ip="10.77.0.2",
                    status="ready",
                    public="{}",
                    credential=original.encrypt({}),
                    observation="{}",
                    updated_at=time.time(),
                )
            )
        service = TrafficService(
            TrafficRepository(original), ProjectRepository(isolated)
        )
        admin = Principal("service:control", True)
        spec = PoolSpec(
            name="public",
            acmeEmail="a@example.com",
            nodes=[{"vpsId": "edge", "bindAddress": "192.0.2.1"}],
        )

        def create(_):
            try:
                return service.create(admin, spec)
            except DomainError as e:
                return e.code

        with ThreadPoolExecutor(max_workers=2) as parallel:
            results = list(parallel.map(create, range(2)))
        assert sum(r == "conflict" for r in results) == 1
        pool = next(r for r in results if r != "conflict")

        def change(_):
            try:
                return service.update(admin, pool.id, spec, 1).revision
            except DomainError as e:
                return e.code

        with ThreadPoolExecutor(max_workers=2) as parallel:
            results = list(parallel.map(change, range(2)))
        assert set(results) == {2, "revision_mismatch"}
        assert len(service.repository.deployments(pool.id)) == 1
    finally:
        with engine.begin() as c:
            c.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
        engine.dispose()
