from dataclasses import replace

from fastapi.testclient import TestClient
import pytest
from platform_backend.modules.data import service


from platform_backend.app import create_app
from platform_backend.modules.vps.tests.support import TOKEN, store as store


@pytest.mark.parametrize("managed_prefix", ("dconn", "dbc"))
def test_public_s3_is_opt_in_read_only_and_isolated_from_the_platform_origin(
    store, monkeypatch, managed_prefix
):
    ident = service.ident
    monkeypatch.setattr(service, "ident", lambda prefix: ident(managed_prefix if prefix == "dconn" else prefix))
    app = create_app(
        store,
        TOKEN,
        settings=replace(store.config, public_s3_host="objects.example.test"),
    )
    receives = []

    class Body:
        def iter_chunks(self, chunk_size):
            yield b"sample"

        def close(self):
            receives.append("closed")

    class Bucket:
        def get_object(self, **options):
            receives.append(options)
            return {"ContentLength": 6, "ContentType": "image/png", "Body": Body()}

        def head_object(self, **options):
            receives.append(options)
            return {"ContentLength": 6, "ContentType": "image/png"}

        def close(self):
            receives.append("client closed")

    monkeypatch.setattr(
        "platform_backend.infrastructure.data.public_s3.S3Browser.client",
        lambda *_: Bucket(),
    )
    monkeypatch.setattr(app.state.secrets, "reveal", lambda *_: {"value": "{}"})
    monkeypatch.setattr(app.state.data, "authorize_secret", lambda *_: None)
    with TestClient(app) as api:
        admin = {"Authorization": "Bearer " + TOKEN}
        cluster = api.post(
            "/api/v1/data-clusters",
            headers=admin,
            json={
                "name": "Test",
                "kind": "s3",
                "engine": "s3-compatible",
                "management": "external",
            },
        ).json()
        response = api.post(
            "/api/v1/data-connections",
            headers=admin,
            json={
                "clusterId": cluster["id"],
                "name": "Read bucket",
                "purpose": "browsing-read",
                "host": "10.77.0.3",
                "port": 9000,
                "database": "assets",
                "credentialRef": "test-s3",
                "tlsMode": "disable",
            },
        )
        assert response.status_code == 201, response.text
        connection = response.json()
        resource = api.post(
            "/api/v1/data-clusters/" + cluster["id"] + "/resources",
            headers=admin,
            json={
                "kind": "s3-bucket",
                "name": "assets",
                "readConnectionId": connection["id"],
                "bindings": [],
            },
        ).json()
        path = "/" + connection["id"] + "/assets/images/cover.png"
        origin = {"Host": "objects.example.test"}
        update = "/api/v1/data-resources/" + resource["id"]
        assert api.get(path, headers=origin).status_code == 404
        assert receives == []
        published = api.patch(
            update, headers={**admin, "If-Match": '"1"'}, json={"publicRead": True}
        )
        assert published.status_code == 200, published.text
        assert api.get("/api/v1/users", headers={**origin, **admin}).status_code == 404
        assert api.put(path, headers=origin, content="change").status_code == 404
        assert api.get(path).status_code == 404
        image = api.get(path, headers=origin)
        assert (
            image.content == b"sample" and image.headers["content-type"] == "image/png"
        )
        assert image.headers["cache-control"] == "no-store"
        assert api.head(path, headers=origin).headers["content-length"] == "6"
        assert receives[0] == {"Bucket": "assets", "Key": "images/cover.png"}
        unpublished = api.patch(
            update, headers={**admin, "If-Match": '"2"'}, json={"publicRead": False}
        )
        assert unpublished.status_code == 200
        assert api.get(path, headers=origin).status_code == 404
