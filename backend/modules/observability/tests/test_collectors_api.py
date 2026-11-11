from fastapi.testclient import TestClient

from mock.app import create_app

from .test_zones import login


def test_collector_api_checks_permissions_and_generation():
    with TestClient(create_app(delay=0)) as admin:
        login(admin, "admin")
        zone = admin.post(
            "/api/v1/observability/zones",
            json={
                "name": "Standalone collection",
                "primary": {"vpsId": "vps_hub", "failureDomain": "dc-a"},
            },
        )
        assert zone.status_code == 201, zone.text
        path = "/api/v1/observability/zones/" + zone.json()["id"] + "/collectors"
        result = admin.put(path + "/vps_lectify", json={"generation": 0})
        assert result.status_code == 200, result.text
        assert result.json()["generation"] == 1
        assert (
            admin.put(path + "/vps_lectify", json={"generation": 0}).status_code == 412
        )
        disabled = admin.put(
            path + "/vps_lectify", json={"generation": 1, "enabled": False}
        )
        assert disabled.status_code == 200, disabled.text
        assert not disabled.json()["enabled"]
        assert admin.get(path).json()[0]["generation"] == 2
        login(admin, "viewer")
        assert admin.get(path).status_code == 403
        assert (
            admin.put(path + "/vps_lectify", json={"generation": 2}).status_code == 403
        )
