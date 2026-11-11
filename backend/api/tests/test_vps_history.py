from platform_backend.api.tests.support import store, api, bridge
from platform_vps_worker import worker
from platform_backend.modules.vps import service as state


def test_operation_logs_read_actual_agent_output_and_workflow_events(
    api, store, bridge
):
    job = store.enqueue(
        "vps_one", "vps.command", {"argv": ["printf", "actual-output"]}, "output"
    )
    worker.once(store, "worker")
    response = api.get("/api/v1/operations/" + job["id"] + "/logs")
    assert response.status_code == 200 and response.json()["data"] == "actual-output"
    assert response.json()["source"] == "agent-command"
    workflow = store.enqueue("vps_one", "agent.check", {}, "workflow")
    state.step(
        store, workflow["id"], "check", "running", details={"password": "must-not-leak"}
    )
    response = api.get("/api/v1/operations/" + workflow["id"] + "/logs").json()
    assert "must-not-leak" not in response["data"] and "check" in response["data"]
    assert response["source"] == "workflow"
    assert (
        api.get(
            "/api/v1/operations/" + workflow["id"] + "/logs?cursor=999999"
        ).status_code
        == 422
    )


def test_shared_vps_audit_is_real_filtered_and_has_no_fabricated_user(api, store):
    assert (
        api.patch(
            "/api/v1/vps/vps_one",
            json={"labels": {"role": "agent"}},
            headers={"If-Match": '"1"'},
        ).status_code
        == 200
    )
    response = api.get(
        "/api/v1/audit-events?targetType=vps&targetId=vps_one&action=vps.updated"
    )
    assert response.status_code == 200 and response.json()["meta"]["mock"] is False
    values = list(response.json()["entities"]["auditEvents"].values())
    assert len(values) == 1 and values[0]["actor"]["userId"] is None
    from platform_backend.modules.observability.models import AuditEvent

    AuditEvent.model_validate(values[0])
    assert values[0]["details"] == {"fields": ["labels"]}
    assert (
        api.get(
            "/api/v1/audit-events?targetType=vps", headers={"Authorization": "bad"}
        ).status_code
        == 401
    )
    assert api.get("/api/v1/audit-events?targetType=deployment").status_code == 422


def test_audit_history_cursor_returns_older_real_events(api, store):
    for number in range(5):
        state.audit(store, "vps_one", "vps.changed", details={"number": number})
    params = {
        "targetType": "vps",
        "targetId": "vps_one",
        "action": "vps.changed",
        "limit": 2,
    }
    page = api.get("/api/v1/audit-events", params=params).json()
    seen = {r["id"] for r in page["data"]}
    while page["page"]["hasMore"]:
        page = api.get(
            "/api/v1/audit-events",
            params={**params, "cursor": page["page"]["nextCursor"]},
        ).json()
        current = {r["id"] for r in page["data"]}
        assert not current & seen
        seen.update(current)
    assert len(seen) == 5
