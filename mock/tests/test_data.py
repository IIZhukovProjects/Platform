"""SPA workflows run over the production data API without real DB traffic."""

from fastapi.testclient import TestClient
from uuid import uuid4

from mock.app import create_app
from mock.tests.test_projects import login


def test_browser_lists_regex_matches_and_folders():
    with TestClient(create_app(delay=0)) as client:
        login(client)
        resources = client.get('/api/v1/data-resources').json()
        bucket = next(r for r in resources if r['name'] == 'platform-backups')
        kv = next(r for r in resources if r['kind'] == 'kv-namespace')

        def result(resource, operation, body):
            job = client.post('/api/v1/data-resources/' + resource['id'] + '/' + operation,
                              json=body, headers={'Idempotency-Key': uuid4().hex})
            assert job.status_code == 202, job.text
            response = client.get('/api/v1/data-access-jobs/' + job.json()['id'] + '/result')
            assert response.status_code == 200, response.text
            return response.json()

        page = result(kv, 'keys/scan', {'regex': r'^session:[0-9]+$', 'includeValues': True, 'limit': 1})
        assert page['rows'] == [['session:42', 'string', 'active']]
        assert result(kv, 'keys/scan', {'regex': r'^session:[0-9]+$', 'cursor': page['cursor']})['rows'] == [['session:81']]
        invalid = client.post('/api/v1/data-resources/' + kv['id'] + '/keys/scan',
                              json={'regex': '(?=unsafe)'}, headers={'Idempotency-Key': 'invalid-regex'})
        assert invalid.status_code == 422
        root = result(bucket, 'objects/list', {})
        assert ['reports/', None, None, None, 'prefix'] in root['rows']
        assert all(row[0] != 'reports/november/summary.json' for row in root['rows'])
        report = result(bucket, 'objects/preview', {'key': 'reports/november/summary.json'})
        assert report['contentType'] == 'application/json' and not report['truncated']


def test_data_browser_and_permissions():
    with TestClient(create_app(delay=0)) as client:
        login(client)
        clusters = client.get("/api/v1/data-clusters").json()
        assert {c["kind"] for c in clusters} == {"postgresql", "s3", "kv"}
        shared = next(c for c in clusters if c["kind"] == "postgresql")
        assert len(shared["bindings"]) == 2
        resource = next(
            r
            for r in client.get("/api/v1/data-resources").json()
            if r["clusterId"] == shared["id"]
        )
        path = "/api/v1/data-resources/" + resource["id"]
        response = client.post(
            path + "/rows", json={"table": "items"}, headers={"Idempotency-Key": "rows"}
        )
        assert response.status_code == 202
        job = response.json()
        job_path = "/api/v1/data-access-jobs/" + job["id"]
        assert client.get(job_path).json()["status"] == "succeeded"
        result = client.get(job_path + "/result").json()
        assert result["rows"][0] == ["1", "Demo item"]
        response = client.post(
            path + "/row-mutations",
            json={
                "table": "items",
                "changes": [
                    {
                        "operation": "update",
                        "key": {"id": "1"},
                        "expected": {"name": "Demo item"},
                        "values": {"name": "Changed"},
                    }
                ],
            },
            headers={"Idempotency-Key": "edit"},
        )
        assert response.status_code == 202
        assert (
            client.get("/api/v1/data-access-jobs/" + response.json()["id"]).json()[
                "status"
            ]
            == "succeeded"
        )
        login(client, "viewer")
        assert len(client.get("/api/v1/data-resources").json()) == 1
        assert client.get("/api/v1/data-connections").status_code == 403
        assert client.get(job_path).status_code == 403
        response = client.post(
            path + "/queries",
            json={"sql": "SELECT * FROM items"},
            headers={"Idempotency-Key": "viewer-read"},
        )
        assert response.status_code == 202
        assert (
            client.get(
                "/api/v1/data-access-jobs/" + response.json()["id"] + "/result"
            ).json()["rows"][0][1]
            == "Changed"
        )
        assert (
            client.post(
                path + "/queries",
                json={"sql": "DELETE FROM items", "write": True},
                headers={"Idempotency-Key": "viewer-write"},
            ).status_code
            == 403
        )


def test_data_input_validation_and_scope_change():
    with TestClient(create_app(delay=0)) as client:
        login(client)
        response = client.post(
            "/api/v1/data-clusters",
            json={
                "name": "Bad",
                "kind": "kv",
                "engine": "postgresql",
                "management": "managed",
            },
        )
        assert response.status_code == 422
        created = client.post(
            "/api/v1/data-clusters",
            json={
                "name": "Valkey",
                "kind": "kv",
                "engine": "valkey",
                "management": "managed",
            },
        )
        assert created.status_code == 201 and created.json()["phase"] == "draft"
        path = "/api/v1/data-clusters/" + created.json()["id"] + "/bindings"
        assert (
            client.put(path, json={"bindings": [{"projectId": "lectify"}]}).status_code
            == 422
        )
        assert (
            client.put(
                path,
                json={"bindings": [{"projectId": "lectify"}]},
                headers={"If-Match": "1"},
            ).status_code
            == 200
        )
        assert (
            client.put(
                path, json={"bindings": []}, headers={"If-Match": "1"}
            ).status_code
            == 412
        )
