import json
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, select, update

from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.repository import hosts
from platform_backend.modules.vps.migrations import Migrations, public_plan
from platform_backend.modules.vps import migration_state
from platform_backend.modules.vps.migration_authority import migration_scope, require_scheduling_authority
from .support import store

ADMIN = Principal("service:control", True)


@pytest.fixture
def migrations(store):
    with store.engine.begin() as connection:
        source = dict(connection.execute(select(hosts)).mappings().one())
        observation = {"observedAt": time.time(), "architecture": "amd64", "runtime": {"dockerVersion": "27"},
                       "cpu": {"cores": 4, "usageRatio": 0.1}, "memory": {"availableBytes": 8 * 1024**3, "totalBytes": 8 * 1024**3},
                       "disk": {"freeBytes": 40 * 1024**3, "totalBytes": 50 * 1024**3}}
        source.update(id="vps_two", name="two", mesh_ip="10.77.0.2", observation=json.dumps(observation))
        public = json.loads(source["public"])
        public["labels"] = {"datacenter": "dc"}
        public["sshHost"] = "192.0.2.2"
        source["public"] = json.dumps(public)
        connection.execute(insert(hosts).values(**source))
    return Migrations(store, SimpleNamespace(preflight=lambda *args: []), native_reader=lambda *args: {"delivery": {"version": 1, "instances": [], "legacyProjectCount": 0}, "platform": {"version": 1, "installations": [], "blockers": []}})


def test_prepare_is_read_only_for_hosts_and_rejects_nonadmin(migrations, store):
    with pytest.raises(DomainError, match="administrator"):
        migrations.prepare(Principal("project-user", False), "vps_one", "vps_two", "workloads")
    before = store.host("vps_one")
    plan = migrations.prepare(ADMIN, "vps_one", "vps_two", "workloads")
    assert plan["canExecute"]
    assert store.host("vps_one") == before
    assert "sourceProof" not in public_plan(plan)


def test_start_is_idempotent_reserves_both_hosts_and_drains_source(migrations, store):
    plan = migrations.prepare(ADMIN, "vps_one", "vps_two", "workloads")
    operation = migrations.start(ADMIN, "vps_one", plan["id"], "once")
    assert migrations.start(ADMIN, "vps_one", plan["id"], "once") == operation
    assert json.loads(store.host("vps_one")["public"])["schedulingEnabled"] is False
    assert json.loads(store.host("vps_two")["public"])["migrationId"] == operation["id"]
    with pytest.raises(DomainError, match="reserved"):
        require_scheduling_authority(store.host("vps_two"))
    with migration_scope(operation["id"]):
        require_scheduling_authority(store.host("vps_two"))
    with store.engine.connect() as connection:
        assert set(connection.scalars(select(migration_state.locks.c.host))) == {"vps_one", "vps_two"}


def test_stale_host_or_expired_plan_never_reserves_hosts(migrations, store):
    plan = migrations.prepare(ADMIN, "vps_one", "vps_two", "workloads")
    public = json.loads(store.host("vps_two")["public"])
    public["revision"] = 2
    with store.engine.begin() as connection:
        connection.execute(update(hosts).where(hosts.c.id == "vps_two").values(public=json.dumps(public)))
    with pytest.raises(DomainError, match="configuration changed"):
        migrations.start(ADMIN, "vps_one", plan["id"], "once")
    with store.engine.connect() as connection:
        assert not connection.execute(select(migration_state.locks)).first()


def test_path_scoping_and_confirmed_payload_cannot_be_substituted(migrations):
    plan = migrations.prepare(ADMIN, "vps_one", "vps_two", "workloads")
    with pytest.raises(DomainError, match="not found"):
        migrations.start(ADMIN, "vps_two", plan["id"], "once")
    with pytest.raises(DomainError, match="different"):
        migrations.prepare(ADMIN, "vps_one", "vps_one", "workloads")


def test_existing_v46_database_upgrades_without_losing_hosts(migrations, store):
    from platform_backend.modules.vps.schema import initialize, versions
    with store.engine.begin() as connection:
        for table in reversed(migration_state.TABLES):
            table.drop(connection)
        connection.execute(delete(versions).where(versions.c.version == 47))
    initialize(store.engine)
    initialize(store.engine)
    assert store.host("vps_one")["name"] == "one"
    with store.engine.connect() as connection:
        assert connection.scalar(select(versions.c.version).where(versions.c.version == 47)) == 47
        assert not connection.execute(select(migration_state.operations)).first()
