from fastapi.testclient import TestClient

from mock.app import create_app
from mock.tests.test_projects import login


def test_configuration_delivery_and_project_permissions():
    with TestClient(create_app(delay=0)) as client:
        base = "/api/v1/configurations"
        runtime = "/api/v1/runtime/configuration"
        login(client, "viewer")
        targets = client.get(base).json()
        assert len(targets) == 2
        production = next(
            row for row in targets if row["environmentName"] == "Production"
        )
        test = next(row for row in targets if row["environmentName"] == "Test")
        path = base + "/" + production["id"]
        test_path = base + "/" + test["id"]
        detail = client.get(path).json()
        assert detail["schema"]["properties"]["concurrency"]["maximum"] == 32
        assert client.get(runtime).status_code == 401
        assert client.post(path + "/credentials").status_code == 403
        update = {
            "expectedRevision": 1,
            "values": {**detail["published"]["values"], "concurrency": 8},
        }
        assert client.post(path + "/revisions", json=update).status_code == 403

        login(client)
        credential = client.post(path + "/credentials").json()
        auth = {"Authorization": "Bearer " + credential["token"]}
        assert credential["path"] == runtime
        initial = client.get(runtime, headers=auth)
        assert initial.json()["values"]["concurrency"] == 4
        cached = {**auth, "If-None-Match": initial.headers["ETag"]}
        assert client.get(runtime, headers=cached).status_code == 304
        assert client.get(path, headers=auth).status_code == 401
        assert client.get(path + "/credentials").json()[0]["id"] == credential["id"]
        assert "token" not in client.get(path + "/credentials").json()[0]

        bad = {**update, "values": {**update["values"], "concurrency": 99}}
        assert client.post(path + "/revisions", json=bad).status_code == 422
        assert client.get(runtime, headers=cached).status_code == 304
        assert client.post(path + "/revisions", json=update).status_code == 201
        assert client.post(path + "/revisions", json=update).status_code == 412
        current = client.get(runtime, headers=cached)
        assert current.json()["revision"] == 2
        assert current.json()["values"]["concurrency"] == 8
        assert client.get(test_path).json()["published"]["values"]["concurrency"] == 2
        restored = client.post(
            path + "/rollback", json={"expectedRevision": 2, "revision": 1}
        )
        assert restored.json()["revision"] == 3
        assert (
            client.get(runtime, headers=auth).json()["values"]
            == initial.json()["values"]
        )
        assert (
            client.delete(path + "/credentials/" + credential["id"]).status_code == 204
        )
        assert client.get(runtime, headers=cached).status_code == 401


def test_registration_keeps_schema_versions_separate():
    with TestClient(create_app(delay=0)) as client:
        login(client)
        base = "/api/v1/configurations"
        first = client.get(base).json()[0]
        path = base + "/" + first["id"]
        detail = client.get(path).json()
        schema = detail["schema"]
        body = {
            "serviceId": detail["serviceId"],
            "environmentId": detail["environmentId"],
            "schema": schema,
        }
        assert client.post(base, json=body).json()["id"] == first["id"]
        schema["properties"]["concurrency"] = {"$ref": "https://example.com/config"}
        assert client.post(base, json=body).status_code == 422
        schema["properties"]["concurrency"] = {"type": "integer", "minimum": 10}
        second = client.post(base, json=body).json()
        assert second["schemaVersion"] != first["schemaVersion"]
        assert client.get(base + "/" + second["id"]).json()["published"] is None
        assert client.get(path).json()["published"]["revision"] == 1
