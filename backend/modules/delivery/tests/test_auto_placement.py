"""Automatic discovery cannot bypass VPS policy or change a confirmed placement."""

import json
import time
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.delivery.dependencies import (
    Dependencies as RealDependencies,
)
from platform_backend.infrastructure.delivery.selection import resolve_hosts
from platform_backend.modules.delivery.contracts import TargetSettings
from platform_backend.modules.delivery.planning import available
from platform_backend.modules.delivery.repository import vps_consumers
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.repository import Store, hosts, set_host_projects
from platform_backend.settings import Settings
from pydantic import ValidationError
from sqlalchemy import insert

from .test_delivery import api as api


@pytest.fixture
def inventory(tmp_path):
    store = Store(
        config=Settings(
            state_dir=tmp_path, encryption_key=Fernet.generate_key().decode()
        )
    )

    def add(ident, **changes):
        observation = dict(
            observedAt=time.time(),
            runtime=dict(dockerVersion="27"),
            architecture="amd64",
            cpu=dict(cores=2, usageRatio=0.1),
            memory=dict(availableBytes=2**30, totalBytes=2**31),
            disk=dict(freeBytes=2**30, totalBytes=2**31),
        )
        public = dict(labels=dict(type="app", datacenter="dc-" + ident))
        row = dict(
            id=ident,
            name=ident,
            mesh_ip="10.77.0." + str(len(store.list_hosts()) + 2),
            status="ready",
            public=json.dumps(public),
            observation=json.dumps(observation),
        )
        row.update(changes)
        with store.engine.begin() as connection:
            connection.execute(insert(hosts).values(**row))
        return row

    yield store, add
    store.engine.dispose()


def choose(store, actor=None, frozen=None, protected=()):
    with store.engine.connect() as connection:
        return resolve_hosts(
            store,
            actor or Principal("admin", True),
            SimpleNamespace(projectId="project"),
            TargetSettings(),
            connection,
            frozen,
            protected_hosts=protected,
        )


def test_configuration_defaults_preserve_explicit_legacy_manual_hosts():
    assert TargetSettings().placementMode == "auto"
    assert TargetSettings(hosts=["vps-id"]).placementMode == "manual"
    for value in (
        dict(hosts=[]),
        dict(placementMode="manual"),
        dict(placementMode="auto", hosts=["vps-id"]),
        dict(hosts=["one", "one"]),
    ):
        with pytest.raises(ValidationError):
            TargetSettings.model_validate(value)


def test_discovery_applies_project_access_pool_and_protected_roles(inventory):
    store, add = inventory
    for ident in ("ours", "shared", "foreign", "vpn", "control", "hidden"):
        add(ident)
    store.save_host(
        "vpn", public=json.dumps(dict(labels=dict(type="vpn", datacenter="dc")))
    )
    set_host_projects(store, "ours", ["project"])
    set_host_projects(store, "foreign", ["other"])
    set_host_projects(store, "hidden", ["hidden"])
    actor = Principal(
        "deployer", False, grants=(("project", "project", ("vps.read",)),)
    )
    config, decisions = choose(store, actor, protected={"control"})
    assert config.hosts == ["ours"]
    assert {d["vpsId"] for d in decisions} == {"ours"}
    config, decisions = choose(store, protected={"control"})
    assert set(config.hosts) == {"ours", "shared"}
    assert not next(d for d in decisions if d["vpsId"] == "foreign")["eligible"]
    assert not next(d for d in decisions if d["vpsId"] == "control")["eligible"]


@pytest.mark.parametrize(
    "change",
    [
        "maintenance",
        "scheduling",
        "stale",
        "future",
        "nan",
        "no-disk",
        "negative",
        "not-ready",
        "no-mesh",
        "labels-null",
    ],
)
def test_discovery_rejects_unhealthy_or_invalid_observations(inventory, change):
    store, add = inventory
    row = add("bad")
    public, observed = json.loads(row["public"]), json.loads(row["observation"])
    if change == "maintenance":
        public["maintenance"] = True
    if change == "scheduling":
        public["schedulingEnabled"] = False
    if change == "stale":
        observed["observedAt"] -= 181
    if change == "future":
        observed["observedAt"] += 60
    if change == "nan":
        observed["cpu"]["usageRatio"] = float("nan")
    if change == "no-disk":
        observed.pop("disk")
    if change == "negative":
        observed["memory"]["availableBytes"] = -1
    if change == "not-ready":
        store.save_host("bad", status="failed")
    if change == "no-mesh":
        store.save_host("bad", mesh_ip=None)
    if change == "labels-null":
        public["labels"] = None
    store.save_host("bad", public=json.dumps(public), observation=json.dumps(observed))
    config, decisions = choose(store)
    assert config.hosts == []
    assert len(decisions) == 1 and not decisions[0]["eligible"]


def test_authoritative_control_role_is_excluded_even_with_app_label(inventory):
    store, add = inventory
    add("control")
    deps = object.__new__(RealDependencies)
    deps.store = store
    # The existing hub accessor is the authoritative control role used by delivery.
    original = store.network
    store.network = lambda **kw: dict(hub_host=dict(id="control"))
    try:
        with store.engine.connect() as connection:
            config, decisions = deps.resolve_hosts(
                Principal("admin", True),
                SimpleNamespace(projectId="project"),
                TargetSettings(),
                connection,
            )
        assert not config.hosts and not decisions[0]["eligible"]
    finally:
        store.network = original


def test_frozen_discovery_never_expands_and_rechecks_assignment_and_access(inventory):
    store, add = inventory
    add("one")
    assert choose(store)[0].hosts == ["one"]
    add("two")
    assert choose(store, frozen=["one"])[0].hosts == ["one"]
    set_host_projects(store, "one", ["other"])
    with pytest.raises(DomainError, match="eligibility changed"):
        choose(store, frozen=["one"])
    with pytest.raises(DomainError, match="access changed"):
        choose(store, actor=Principal("no-access", False), frozen=["one"])


@pytest.fixture
def automatic(api, inventory):
    client, delivery, worker, runner, app, env = api
    store, add = inventory
    add("one")
    add("two")
    delivery.dependencies.resolve_hosts = (
        lambda actor, application, config, connection, frozen=None: choose_config(
            actor, application, config, frozen
        )
    )

    def choose_config(actor, application, config, frozen):
        with store.engine.connect() as connection:
            return resolve_hosts(store, actor, application, config, connection, frozen)

    def inspect(actor, application, environment, manifest, declared, config, services):
        capacities = [available(store.host(ident), ()) for ident in config.hosts]
        return capacities, [(c.id, c.datacenter, c.architecture) for c in capacities]

    delivery.dependencies.inspect = inspect
    response = client.post(app + "/builds", headers={"Idempotency-Key": "build"})
    assert response.status_code == 202
    assert worker.tick()
    release = client.get(app + "/delivery").json()["releases"][0]
    response = client.put(
        env + "/delivery-configuration", json=dict(expectedRevision=0, configuration={})
    )
    assert response.status_code == 200, response.text
    assert response.json()["configuration"]["placementMode"] == "auto"
    assert response.json()["configuration"]["hosts"] == []
    return SimpleNamespace(
        client=client,
        delivery=delivery,
        worker=worker,
        store=store,
        add=add,
        app=app,
        env=env,
        release=release,
    )


def preview(m):
    response = m.client.post(
        m.env + "/deployment-plans", json=dict(releaseId=m.release["id"])
    )
    assert response.status_code == 201, response.text
    return response.json()


def apply(m, plan):
    return m.client.post(
        m.env + "/deployments",
        json=dict(planId=plan["id"]),
        headers={"Idempotency-Key": "apply"},
    )


def test_api_auto_plan_and_apply_freeze_candidates_and_protect_pending_hosts(automatic):
    m = automatic
    plan = preview(m)
    assert not plan["errors"] and plan["placementMode"] == "auto"
    assert plan["autoHosts"] == ["one", "two"]
    assert {p["vpsId"] for p in plan["placement"]} == {"one", "two"}
    assert all(d["eligible"] for d in plan["hostDecisions"])
    m.add("new-host")
    response = apply(m, plan)
    assert response.status_code == 202, response.text
    assert vps_consumers(m.delivery.repository.engine, "one")
    assert not vps_consumers(m.delivery.repository.engine, "new-host")
    assert m.client.get(m.app + "/delivery").json()["placementModes"] == [
        "auto",
        "manual",
    ]


@pytest.mark.parametrize(
    "change", ["capacity", "stale", "maintenance", "pool", "assignment"]
)
def test_api_apply_refuses_changed_inputs_without_queueing(automatic, change):
    m = automatic
    plan = preview(m)
    row = m.store.host("one")
    observed, public = json.loads(row["observation"]), json.loads(row["public"])
    if change == "capacity":
        observed["memory"]["availableBytes"] = 0
    if change == "stale":
        observed["observedAt"] -= 181
    if change == "maintenance":
        public["maintenance"] = True
    if change == "pool":
        public["labels"]["type"] = "vpn"
    if change == "assignment":
        set_host_projects(m.store, "one", ["other-project"])
    m.store.save_host(
        "one", observation=json.dumps(observed), public=json.dumps(public)
    )
    response = apply(m, plan)
    assert response.status_code in (409, 412), response.text
    with m.delivery.repository.transaction() as records:
        assert not records.environment(m.env.rsplit("/", 1)[-1])["operationId"]


@pytest.mark.parametrize("failure", ["empty", "capacity", "architecture", "datacenter"])
def test_plan_explains_unschedulable_pool(automatic, failure):
    m = automatic
    for ident in ("one", "two"):
        row = m.store.host(ident)
        observed, public = json.loads(row["observation"]), json.loads(row["public"])
        if failure == "empty":
            public["labels"]["type"] = "vpn"
        if failure == "capacity":
            observed["disk"]["freeBytes"] = 0
        if failure == "architecture":
            observed["architecture"] = "arm64"
        if failure == "datacenter":
            public["labels"]["datacenter"] = "one-dc"
        m.store.save_host(
            ident, observation=json.dumps(observed), public=json.dumps(public)
        )
    plan = preview(m)
    assert plan["errors"] and not plan["placement"]
    assert apply(m, plan).status_code == 409


def test_worker_rechecks_capacity_before_any_agent_io(automatic):
    from platform_backend.modules.delivery.rollout import Rollout

    m = automatic
    plan = preview(m)
    response = apply(m, plan)
    assert response.status_code == 202
    observed = json.loads(m.store.host("one")["observation"])
    observed["memory"]["availableBytes"] = 0
    m.store.save_host("one", observation=json.dumps(observed))
    calls = []
    m.worker.rollout = Rollout(
        m.delivery, SimpleNamespace(verify=lambda *a, **k: calls.append(a)), None
    )
    assert m.worker.tick()
    operation = m.client.get(
        m.app + "/delivery/operations/" + response.json()["id"]
    ).json()
    assert operation["status"] == "failed", operation
    assert not calls
