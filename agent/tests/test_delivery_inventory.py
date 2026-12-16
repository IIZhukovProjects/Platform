import json

import pytest
from fastapi.testclient import TestClient

from agent.src.app import create_app
from agent.src.settings import Settings
from agent.src.tasks.delivery.inventory import inventory
from agent.src.tasks.runtime import DataRuntime

from .support import HEADERS, TOKEN


def container(**changes):
    identity = "di_" + "a" * 32
    return {
        "id": identity,
        "containerId": "b" * 64,
        "name": "/platform-" + identity,
        "imageId": "sha256:" + "c" * 64,
        "running": False,
        **changes,
    }


@pytest.mark.parametrize("running", [False, True])
def test_native_inventory_includes_stopped_containers_and_no_workload_secrets(
    tmp_path, monkeypatch, running
):
    runtime = DataRuntime(Settings.load(tmp_path, TOKEN))
    row = container(running=running)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "ps":
            return (row["containerId"] + "\n").encode()
        assert "--format" in argv
        return json.dumps(row).encode()

    monkeypatch.setattr(runtime, "run", run)
    try:
        assert inventory(runtime) == {
            "version": 1,
            "instances": [row],
            "legacyProjectCount": 0,
        }
        assert "--all" in calls[0]
        assert calls[0][-1] == "label=platform.delivery.instance"
        assert ".Env" not in calls[1][3]
    finally:
        runtime.close()


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "foreign"},
        {"name": "/other"},
        {"imageId": "latest"},
        {"containerId": "d" * 64},
        {"running": "false"},
        {"Env": ["private"]},
    ],
)
def test_native_inventory_rejects_drift_and_unexpected_inspect_fields(
    tmp_path, monkeypatch, changes
):
    runtime = DataRuntime(Settings.load(tmp_path, TOKEN))
    monkeypatch.setattr(
        runtime,
        "run",
        lambda argv, **_: (
            b"b" * 64 if argv[1] == "ps" else json.dumps(container(**changes)).encode()
        ),
    )
    try:
        with pytest.raises(ValueError):
            inventory(runtime)
    finally:
        runtime.close()


def test_inventory_authentication_unavailable_is_not_empty_and_legacy_routes_removed(
    tmp_path, monkeypatch
):
    with TestClient(create_app(tmp_path, TOKEN), client=("127.0.0.1", 50000)) as client:
        assert client.get("/v1/delivery/inventory").status_code == 401
        runtime = client.app.state.data_runtime
        monkeypatch.setattr(runtime, "run", lambda *a, **k: b"")
        response = client.get("/v1/delivery/inventory", headers=HEADERS)
        assert response.status_code == 200 and response.json()["instances"] == []

        def unavailable(*args, **kwargs):
            raise RuntimeError("Private local diagnostic")

        monkeypatch.setattr(runtime, "run", unavailable)
        response = client.get("/v1/delivery/inventory", headers=HEADERS)
        assert response.status_code == 503
        assert "Private local diagnostic" not in response.text
        for path in ["/v1/projects", "/v1/projects/demo"]:
            assert client.get(path, headers=HEADERS).status_code == 404
        assert (
            client.post("/v1/projects/demo/down", headers=HEADERS, json={}).status_code
            == 404
        )


def test_old_project_records_are_reported_without_deleting_them(tmp_path, monkeypatch):
    from agent.src.infrastructure.storage import Receipts

    receipts = Receipts(tmp_path)
    with receipts.connect() as db:
        db.execute(
            "CREATE TABLE projects(id TEXT PRIMARY KEY, manifest TEXT, digest TEXT)"
        )
        db.execute("INSERT INTO projects VALUES('old','private-path','old-digest')")
    runtime = DataRuntime(Settings.load(tmp_path, TOKEN))
    monkeypatch.setattr(runtime, "run", lambda *a, **k: b"")
    try:
        result = inventory(runtime)
        assert result["legacyProjectCount"] == 1
        assert "private-path" not in json.dumps(result)
        with receipts.connect() as db:
            assert db.execute("SELECT id FROM projects").fetchall()[0][0] == "old"
    finally:
        runtime.close()
