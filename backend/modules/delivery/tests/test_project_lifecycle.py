"""Project batches admit all selected environments or none."""

# ruff: noqa: F811

from copy import deepcopy

from sqlalchemy import delete

from platform_backend.modules.delivery import project_lifecycle
from platform_backend.modules.delivery.repository import jobs, releases
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.schema import initialize, versions

from .test_delivery import api as api
from .test_suspension import scenario as scenario


def root(s):
    app = s.service.catalog.one("applications", s.app)
    return "/api/v1/projects/" + app.projectId


def add_deployment(s):
    response = s.client.post(
        root(s) + "/applications",
        json={
            "name": "Second app",
            "repository": {
                "provider": "github",
                "url": "https://github.com/example/second",
            },
            "environments": ["test", "prod"],
        },
    )
    assert response.status_code == 201, response.text
    app = response.json()["id"]
    envs = s.service.catalog.all("environments", application_id=app)
    env = next(env.id for env in envs if env.kind == "test")
    empty = next(env.id for env in envs if env.kind == "prod")
    with s.service.repository.transaction(write=True) as records:
        source_state = records.environment(s.env)
        active = deepcopy(s.active)
        active.update(releaseId="release_second", deploymentId="deploy_second")
        release = records.one(releases, s.active["releaseId"])
        release.update(id=active["releaseId"], applicationId=app)
        records.add(releases, release["id"], release, application=app)
        previous = records.one(jobs, s.active["deploymentId"])
        previous.update(id=active["deploymentId"], applicationId=app, environmentId=env)
        records.add(
            jobs,
            previous["id"],
            previous,
            application=app,
            environment=env,
            status="succeeded",
            created=previous["createdAt"],
        )
        records.save_environment(
            dict(
                records.environment(env),
                active=active,
                revision=1,
                configuration=source_state["configuration"],
            )
        )
    return env, empty


def inspect(s):
    response = s.client.get(root(s) + "/delivery-lifecycle")
    assert response.status_code == 200, response.text
    return response.json()


def test_project_admission_is_atomic_and_resume_uses_saved_releases(scenario):
    s = scenario
    env, empty = add_deployment(s)
    path = root(s) + "/delivery-lifecycle"
    state = inspect(s)
    assert state["active"] == 2 and state["suspended"] == 0
    assert s.client.get("/api/v1/project-delivery-activity").json() == [
        root(s).split("/")[-1]
    ]
    plan = s.client.post(
        path + "/suspension-plan", json={"revision": state["revision"]}
    )
    assert plan.status_code == 201, plan.text
    plan_ids = {row["environmentId"]: row["planId"] for row in plan.json()["items"]}
    assert set(plan_ids) == {s.env, env}
    body = {"revision": state["revision"], "plans": plan_ids}
    headers = {"Idempotency-Key": "stop-project"}

    assert (
        s.client.post(
            path + "/suspensions",
            json={**body, "plans": {s.env: plan_ids[s.env]}},
            headers=headers,
        ).status_code
        == 409
    )
    wrong = dict(plan_ids)
    wrong[list(wrong)[-1]] = "absent"
    assert (
        s.client.post(
            path + "/suspensions", json={**body, "plans": wrong}, headers=headers
        ).status_code
        == 404
    )
    assert inspect(s) == state
    assert s.events == []

    accepted = s.client.post(path + "/suspensions", json=body, headers=headers)
    assert accepted.status_code == 202, accepted.text
    assert (
        s.client.post(path + "/suspensions", json=body, headers=headers).json()
        == accepted.json()
    )
    assert inspect(s)["blocked"]

    preserved = {}
    # Set each fixture's runtime running before its own worker pass.
    for _ in range(2):
        s.agents.running = True
        assert s.worker.tick()
    with s.service.repository.transaction() as records:
        for identity in (s.env, env):
            snapshot = records.environment(identity)["suspended"]
            assert snapshot["phase"] == "suspended"
            preserved[identity] = snapshot["releaseId"]
    assert s.client.get("/api/v1/project-delivery-activity").json() == []
    state = inspect(s)
    assert state["suspended"] == 2 and state["active"] == 0
    assert {row["status"] for row in state["lastBatch"]["items"]} == {"succeeded"}

    resume = s.client.post(
        path + "/resumptions",
        json={"revision": state["revision"]},
        headers={"Idempotency-Key": "restore-project"},
    )
    assert resume.status_code == 202, resume.text
    assert {row["environmentId"] for row in resume.json()["items"]} == {s.env, env}
    with s.service.repository.transaction() as records:
        assert records.environment(empty)["operationId"] is None
        for identity, release in preserved.items():
            snapshot = records.environment(identity)["suspended"]
            assert snapshot["phase"] == "resuming" and snapshot["releaseId"] == release
    for _ in range(2):
        s.agents.running = False
        assert s.worker.tick()
    final = inspect(s)
    assert final["suspended"] == 0 and final["active"] == 2
    assert {row["status"] for row in final["lastBatch"]["items"]} == {"succeeded"}
    with s.service.repository.transaction() as records:
        assert records.environment(empty)["active"] is None
        for identity, release in preserved.items():
            assert records.environment(identity)["active"]["releaseId"] == release
    assert not s.runner.commits


def test_project_admission_rejects_membership_changes_and_limits_activity_to_acl(
    scenario,
):
    s = scenario
    path = root(s) + "/delivery-lifecycle"
    state = inspect(s)
    project = root(s).split("/")[-1]
    forbidden = Principal("limited", False, (("project", project, ("project.read",)),))
    allowed = Principal(
        "limited", False, (("project", project, ("project.read", "application.read")),)
    )
    assert project_lifecycle.active_projects(s.service, forbidden) == []
    assert project_lifecycle.active_projects(s.service, allowed) == [project]
    plan = s.client.post(
        path + "/suspension-plan", json={"revision": state["revision"]}
    ).json()
    add_deployment(s)
    assert (
        s.client.post(
            path + "/suspensions",
            json={
                "revision": state["revision"],
                "plans": {s.env: plan["items"][0]["planId"]},
            },
            headers={"Idempotency-Key": "stale"},
        ).status_code
        == 412
    )
    assert inspect(s)["lastBatch"] is None


def test_v47_upgrade_installs_project_batches(scenario):
    engine = scenario.service.repository.engine
    with engine.begin() as connection:
        connection.execute(delete(versions).where(versions.c.version == 48))
        project_lifecycle.batches.drop(connection)
    initialize(engine)
    assert inspect(scenario)["lastBatch"] is None
