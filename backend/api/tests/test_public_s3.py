from dataclasses import replace

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from platform_backend.app import create_app
from platform_backend.modules.data import service
from platform_backend.modules.vps.tests.support import TOKEN
from platform_backend.modules.vps.tests.support import store as store


@pytest.mark.parametrize("managed_prefix", ("dconn", "dbc"))
def test_public_s3_is_opt_in_read_only_and_isolated_from_the_platform_origin(
    store, monkeypatch, managed_prefix
):
    ident = service.ident
    monkeypatch.setattr(
        service,
        "ident",
        lambda prefix: ident(managed_prefix if prefix == "dconn" else prefix),
    )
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
            if options["Key"] == "missing.png":
                raise ClientError(
                    {"ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject"
                )
            content_type = (
                "application/pdf" if options["Key"].endswith(".pdf") else "image/png"
            )
            result = {"ContentLength": 6, "ContentType": content_type, "Body": Body()}
            if options.get("Range") == "bytes=0-5":
                result.update(
                    ContentRange="bytes 0-5/10",
                    ResponseMetadata={"HTTPStatusCode": 206},
                )
            return result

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
        assert image.headers["cache-control"] == "private, max-age=300"
        head = api.head(path, headers=origin)
        assert head.headers["content-length"] == "6" and head.content == b""
        assert head.headers["cache-control"] == "private, max-age=300"
        assert receives[0] == {"Bucket": "assets", "Key": "images/cover.png"}
        partial = api.get(path, headers={**origin, "Range": "bytes=0-5"})
        assert (
            partial.status_code == 206
            and partial.headers["cache-control"] == "no-store"
        )
        assert partial.headers["content-range"] == "bytes 0-5/10"
        for method in ("GET", "HEAD"):
            # Some S3-compatible services ignore a Range and return 200.
            ranged = api.request(method, path, headers={**origin, "Range": "bytes=0-9"})
            assert (
                ranged.status_code == 200
                and ranged.headers["cache-control"] == "no-store"
            )
        invalid = api.get(path, headers={**origin, "Range": ""})
        assert (
            invalid.status_code == 416
            and invalid.headers["cache-control"] == "no-store"
        )
        prefix = "/" + connection["id"] + "/assets/"
        attachment = api.get(prefix + "document.pdf", headers=origin)
        assert (
            attachment.status_code == 200
            and attachment.headers["cache-control"] == "no-store"
        )
        assert attachment.headers["content-disposition"] == "attachment"
        for url in (prefix + "missing.png", "/"):
            missing = api.get(url, headers=origin)
            assert (
                missing.status_code == 404
                and missing.headers["cache-control"] == "no-store"
            )
        unpublished = api.patch(
            update, headers={**admin, "If-Match": '"2"'}, json={"publicRead": False}
        )
        assert unpublished.status_code == 200
        private = api.get(path, headers=origin)
        assert (
            private.status_code == 404
            and private.headers["cache-control"] == "no-store"
        )
