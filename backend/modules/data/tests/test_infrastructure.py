"""Placement, human approval, fences, scheduled backup and grant access."""

from concurrent.futures import ThreadPoolExecutor
import json
import time
import pytest
from sqlalchemy import insert
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.vps.repository import hosts
from platform_backend.modules.data.models import Scope
from platform_backend.modules.data.repository import (
    DataRepository,
    infrastructure_repository,
    now,
)
from platform_backend.modules.data.service import (
    DataService,
    InfrastructureService,
    InfrastructureWorker,
)
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.projects.service import ProjectService
from platform_backend.infrastructure.github import normalize_url
from platform_backend.modules.identity.service import Principal
from platform_backend.common.errors import DomainError

ADMIN = Principal("admin", True)


@pytest.fixture
def setup(store):
    observation = {
        "observedAt": time.time(),
        "cpu": {"cores": 8, "usageRatio": 0.1},
        "memory": {"totalBytes": 16 * 1024**3, "availableBytes": 12 * 1024**3},
        "disk": {"totalBytes": 200 * 1024**3, "freeBytes": 150 * 1024**3},
    }
    for i in range(1, 6):
        id = "vps_one" if i == 1 else "vps_" + str(i)
        public = json.dumps(
            {
                "agentUrl": "http://agent",
                "region": {"code": "zone-" + str(i)},
                "revision": 1,
            }
        )
        if i == 1:
            store.save_host(id, public=public, observation=json.dumps(observation))
        else:
            with store.engine.begin() as c:
                c.execute(
                    insert(hosts).values(
                        id=id,
                        name=id,
                        mesh_ip="10.77.0." + str(i),
                        status="ready",
                        public=public,
                        observation=json.dumps(observation),
                        credential=store.encrypt({"agent_token": "test-agent-token"}),
                        updated_at=time.time(),
                    )
                )
    projects = ProjectService(
        ProjectRepository(store.engine), {"github": normalize_url}
    )
    project = projects.create_project(ADMIN, "Project")
    data = DataService(
        DataRepository(store.engine), store.encrypt, store.decrypt, lambda *args: None
    )
    infrastructure = InfrastructureService(
        infrastructure_repository(store.engine), data, store
    )
    cluster = data.create_cluster(
        ADMIN,
        {
            "name": "PG",
            "kind": "postgresql",
            "engine": "postgresql",
            "management": "managed",
            "profile": "ha",
            "bindings": [Scope(projectId=project.id)],
        },
    )
    target = infrastructure.target(
        ADMIN, {"name": "Backup", "vpsId": "vps_5", "directory": "main"}
    )
    request = {
        "vpsIds": [],
        "zone": None,
        "cpu": 1,
        "memoryBytes": 1024**3,
        "diskBytes": 10 * 1024**3,
        "backupTargetIds": [target.id],
        "restoreBackupId": None,
    }
    return infrastructure, data, cluster, target, request, project, store


def test_placement_requires_exact_approval_and_reserves_resources(setup):
    service, data, cluster, target, request, project, store = setup
    plan = service.plan(ADMIN, cluster.id, request)
    assert len(plan.assignments) == 3
    assert len({n.vpsId for n in plan.assignments}) == 3
    assert target.vpsId not in {n.vpsId for n in plan.assignments}
    with pytest.raises(DomainError):
        service.apply(Principal("user", False), plan.id, 1, plan.specHash, "apply")
    with pytest.raises(DomainError):
        service.apply(ADMIN, plan.id, 1, "0" * 64, "apply")
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = list(
            pool.map(
                lambda _: service.apply(ADMIN, plan.id, 1, plan.specHash, "apply"),
                range(3),
            )
        )
    assert len({j.id for j in jobs}) == 1
    assert data.get(ADMIN, "clusters", cluster.id).phase == "provisioning"
    assert len(service.listing(ADMIN, "nodes", cluster.id)) == 3
    assert service.repository.claim("one")["id"] == jobs[0].id
    assert service.repository.claim("two") is None


def test_stale_metrics_and_changed_revision_reject_apply(setup):
    service, data, cluster, target, request, project, store = setup
    plan = service.plan(ADMIN, cluster.id, request)
    store.save_host(plan.assignments[0].vpsId, observation="{}")
    with pytest.raises(DomainError, match="capacity"):
        service.apply(ADMIN, plan.id, 1, plan.specHash, "apply")
    data.update(ADMIN, "clusters", cluster.id, 1, {"name": "Renamed"})
    with pytest.raises(DomainError, match="changed"):
        service.apply(ADMIN, plan.id, 1, plan.specHash, "apply")


def test_lost_lease_blocks_new_jobs_until_reconciliation(setup):
    service, data, cluster, target, request, *_ = setup
    plan = service.plan(ADMIN, cluster.id, request)
    job = service.apply(ADMIN, plan.id, 1, plan.specHash, "apply")
    claim = service.repository.claim("one")
    with service.repository.transaction() as records:
        value = records.job(job.id)
        value["lease"] = time.time() - 1
        records.save_job(value)
    assert service.repository.claim("two") is None
    assert service.job(ADMIN, job.id).status == "outcome-unknown"
    assert not service.repository.finish(claim, "succeeded")
    service.resume(ADMIN, job.id)
    next_claim = service.repository.claim("two")
    assert next_claim["fence"] > claim["fence"]
    assert not service.repository.heartbeat(claim)


def test_backup_schedule_is_idempotent_and_targets_are_independent(setup):
    service, data, cluster, target, request, *_ = setup
    policy = service.set_policy(
        ADMIN,
        cluster.id,
        {
            "enabled": True,
            "hour": 3,
            "timezone": "Europe/Moscow",
            "keepLast": 2,
            "targetIds": [target.id],
        },
    )
    with service.repository.transaction() as records:
        value = records.catalog.one("clusters", cluster.id)
        records.catalog.save("clusters", value.model_copy(update={"phase": "ready"}))
        records.save("policies", policy.model_copy(update={"nextRunAt": now()}))
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: service.schedule(), range(3)))
    with service.repository.transaction() as records:
        assert len([j for j in records.jobs() if j["action"] == "backup"]) == 1
        assert records.one("policies", policy.id).nextRunAt > now()


def test_vps_detach_checks_data_dependencies(setup):
    service, data, cluster, target, request, *_ = setup
    from platform_backend.modules.data.repository import vps_data_consumers

    assert target.id in vps_data_consumers(service.store.engine, target.vpsId)


def test_placement_accepts_unprepared_host_with_null_region(setup):
    service, data, cluster, target, request, project, store = setup
    public = json.loads(store.host("vps_4")["public"])
    public["region"] = None
    store.save_host("vps_4", public=json.dumps(public), status="preparing")
    plan = service.plan(ADMIN, cluster.id, request)
    assert len(plan.assignments) == 3
