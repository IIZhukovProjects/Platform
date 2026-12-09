"""Frontend backup workflows use production contracts without infrastructure IO."""

import json
import socket
import subprocess

import pytest
from fastapi.testclient import TestClient

from mock.app import create_app
from mock.runtime import PASSWORD


def login(client, username):
    response = client.post(
        "/api/v1/auth/login", json={"login": username, "password": PASSWORD}
    )
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["session"]["csrfToken"]


@pytest.fixture(autouse=True)
def no_infrastructure(monkeypatch):
    def forbidden(*_, **__):
        pytest.fail("Mock observability attempted real infrastructure IO")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)


def test_mock_observability_backup_restore_and_schedule():
    app = create_app(delay=0)
    with TestClient(app) as admin, TestClient(app) as viewer:
        login(admin, "admin")
        login(viewer, "viewer")
        zone = admin.post(
            "/api/v1/observability/zones",
            json={
                "name": "Frontend zone",
                "primary": {"vpsId": "vps_hub", "failureDomain": "dc-a"},
            },
        )
        assert zone.status_code == 201, zone.text
        prefix = "/api/v1/observability/zones/" + zone.json()["id"]
        for _ in range(6):
            deployments = admin.get(prefix + "/deployments").json()
            if all(item["status"] == "succeeded" for item in deployments):
                break
        else:
            pytest.fail("Synthetic zone did not deploy")
        backups = prefix + "/journal-backups"
        request = {
            "site": "primary",
            "target": {"vpsId": "vps_lectify", "failureDomain": "dc-b"},
        }
        assert (
            viewer.post(
                backups, json=request, headers={"Idempotency-Key": "forbidden"}
            ).status_code
            == 403
        )
        for history in (False, True):
            operation = admin.post(
                backups,
                json={**request, "includeHistory": history},
                headers={"Idempotency-Key": "backup-" + str(history)},
            )
            assert operation.status_code == 202, operation.text
            identity = operation.json()["operationId"]
            for _ in range(6):
                status = admin.get(backups + "/" + identity).json()
                if status["status"] == "succeeded":
                    break
            else:
                pytest.fail("Synthetic backup did not complete")
            assert status["availability"] == "available"
            assert status["scope"] == ("history" if history else "journal")
            if history:
                assert (
                    admin.post(
                        backups + "/" + identity + "/restore",
                        json={"site": "primary"},
                        headers={"Idempotency-Key": "unconfirmed"},
                    ).status_code
                    == 409
                )
            restored = admin.post(
                backups + "/" + identity + "/restore",
                json={"site": "primary", "replaceHistory": history},
                headers={"Idempotency-Key": "restore-" + str(history)},
            )
            assert restored.status_code == 202, restored.text
            restore_id = restored.json()["operationId"]
            for _ in range(6):
                admin.get(prefix + "/deployments")
                job = app.state.mock_runtime.store.get_job(restore_id)
                if job["status"] == "succeeded":
                    break
            else:
                pytest.fail("Synthetic restore did not complete")
            assert json.loads(job["result"])["synthetic"] is True
        schedule_path = prefix + "/journal-backup-schedule"
        scheduled = admin.put(schedule_path, json={**request, "enabled": True})
        assert scheduled.status_code == 200, scheduled.text
        for _ in range(8):
            status = admin.get(schedule_path).json()
            if status["freshness"] == "fresh":
                break
        else:
            pytest.fail("Synthetic scheduled copy did not complete")
        assert status["lastSuccessId"]
        disabled = admin.put(schedule_path, json={**request, "enabled": False})
        assert disabled.status_code == 200 and not disabled.json()["enabled"]


def test_latest_vps_batch_uses_real_route_and_empty_mimir_results():
    with TestClient(create_app(delay=0)) as client:
        login(client,'admin')
        response=client.get('/api/v1/vps/metrics/latest?ids=vps_hub,vps_lectify')
        assert response.status_code==200,response.text
        assert 'metricSeries' in response.json()['entities']
        assert 'errors' in response.json()
        assert client.get('/api/v1/vps/metrics/latest?ids=bad%22selector').status_code==422
