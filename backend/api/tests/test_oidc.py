import base64
import hashlib
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import jwt
from sqlalchemy import select

from platform_backend.common.errors import DomainError
from platform_backend.modules.secrets.repository import versions
from fastapi.testclient import TestClient

from mock.runtime import PASSWORD, Runtime
from platform_backend.app import create_app
from platform_backend.modules.identity.oidc import CLIENTS, FLOW


def test_application_login_is_scoped_and_checks_live_platform_role():
    runtime = Runtime(delay=0)
    settings = replace(runtime.settings, public_url="https://platform.test")
    app = create_app(store=runtime.store, settings=settings)
    verifier = "a" * 43
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    try:
        with (
            TestClient(
                app, base_url=settings.public_url, follow_redirects=False
            ) as admin,
            TestClient(
                app, base_url=settings.public_url, follow_redirects=False
            ) as member,
        ):

            def login(client, name):
                session = client.post(
                    "/api/v1/auth/login", json={"login": name, "password": PASSWORD}
                )
                assert session.status_code == 200
                client.headers["X-CSRF-Token"] = session.json()["session"]["csrfToken"]
                return session.json()["user"]["id"]

            login(admin, "admin")
            member_id = login(member, "viewer")
            users = {}
            for identity, uri, policy in (
                ("portfolio", "https://iizhukov.ru/callback", True),
                ("llm-gateway", "https://llm.example.test/callback", False),
            ):
                body = {
                    "client_id": identity,
                    "redirect_uri": uri,
                    "admins_only": policy,
                }
                assert member.post(CLIENTS, json=body).status_code == 403
                created = admin.post(CLIENTS, json=body)
                assert created.status_code == 201, created.text
                users[identity] = created.json()
                assert created.headers["Cache-Control"] == "no-store"
                registered = users[identity]
                secret = "/api/v1/secrets/" + registered["secret_id"]
                metadata = admin.get(secret).json()
                assert metadata["name"] == f"OIDC · {identity}"
                assert metadata["bindings"] == []
                assert registered["client_secret"] not in admin.get(secret).text
                assert member.post(secret + "/reveal", json={}).status_code == 403
                revealed = admin.post(secret + "/reveal", json={})
                assert revealed.json() == {
                    "value": registered["client_secret"],
                    "version": 1,
                }
                assert {
                    event["action"]
                    for event in admin.get(secret + "/audit-events").json()
                } == {"create", "reveal"}
                with runtime.store.engine.connect() as connection:
                    encrypted = connection.scalar(
                        select(versions.c.ciphertext).where(
                            versions.c.secret_id == registered["secret_id"]
                        )
                    )
                assert encrypted and registered["client_secret"] not in encrypted
                assert admin.post(CLIENTS, json=body).status_code == 409

            assert len(admin.get("/api/v1/secrets").json()) == 2

            assert "client_secret" not in admin.get(CLIENTS).text
            assert member.get(CLIENTS).status_code == 403
            discovery = member.get(FLOW + "/.well-known/openid-configuration").json()
            assert discovery["issuer"] == settings.public_url + FLOW
            assert discovery["code_challenge_methods_supported"] == ["S256"]
            assert "preferred_username" in discovery["claims_supported"]

            def authorize(browser, client_id, **extra):
                return browser.get(
                    FLOW + "/authorize",
                    params={
                        "client_id": client_id,
                        "redirect_uri": users[client_id]["redirect_uri"],
                        "response_type": "code",
                        "state": "browser-state",
                        "scope": "openid profile",
                        "nonce": "test-nonce",
                        "code_challenge_method": "S256",
                        "code_challenge": challenge,
                        **extra,
                    },
                )

            bad = authorize(member, "llm-gateway", redirect_uri="https://example.test/")
            assert bad.status_code == 400 and "location" not in bad.headers
            denied = authorize(member, "portfolio")
            assert parse_qs(urlsplit(denied.headers["location"]).query)["error"] == [
                "access_denied"
            ]
            authorized = authorize(member, "llm-gateway")
            code = parse_qs(urlsplit(authorized.headers["location"]).query)["code"][0]
            form = {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": users["llm-gateway"]["redirect_uri"],
            }

            def exchange(identity, **changes):
                return admin.post(
                    FLOW + "/token",
                    data={**form, **changes},
                    auth=(identity, users[identity]["client_secret"]),
                )

            assert (
                exchange(
                    "portfolio", redirect_uri=users["portfolio"]["redirect_uri"]
                ).json()["error"]
                == "invalid_grant"
            )
            assert (
                exchange("llm-gateway", code_verifier="b" * 43).json()["error"]
                == "invalid_grant"
            )
            result = exchange("llm-gateway")
            assert result.status_code == 200, result.text
            tokens = result.json()
            assert exchange("llm-gateway").json()["error"] == "invalid_grant"
            key = jwt.PyJWK.from_dict(admin.get(FLOW + "/jwks").json()["keys"][0]).key
            claims = jwt.decode(
                tokens["id_token"],
                key,
                algorithms=["RS256"],
                issuer=discovery["issuer"],
                audience="llm-gateway",
            )
            assert claims["sub"] == member_id and claims["nonce"] == "test-nonce"
            assert claims["platformRole"] == "member"
            assert claims["preferred_username"] == "viewer"
            authorization = {"Authorization": "Bearer " + tokens["access_token"]}
            assert (
                member.get(FLOW + "/userinfo", headers=authorization).json()[
                    "platformRole"
                ]
                == "member"
            )
            profile = member.get(FLOW + "/userinfo", headers=authorization).json()
            assert (
                profile["sub"] == member_id
                and profile["preferred_username"] == "viewer"
            )
            assert member.get("/api/v1/users", headers=authorization).status_code == 401
            membership = admin.post(
                "/api/v1/memberships",
                json={
                    "userId": member_id,
                    "roleId": "role_administrator",
                    "scope": {"type": "platform"},
                },
            )
            assert membership.status_code == 201, membership.text
            assert (
                member.get(FLOW + "/userinfo", headers=authorization).json()[
                    "platformRole"
                ]
                == "administrator"
            )
            assert (
                admin.patch(
                    "/api/v1/users/" + member_id, json={"status": "disabled"}
                ).status_code
                == 200
            )
            assert (
                member.get(FLOW + "/userinfo", headers=authorization).status_code == 401
            )
    finally:
        runtime.close()


def test_client_registration_rolls_back_when_secret_storage_fails(monkeypatch):
    runtime = Runtime(delay=0)
    settings = replace(runtime.settings, public_url="https://platform.test")
    app = create_app(store=runtime.store, settings=settings)
    body = {
        "client_id": "test-atomic",
        "redirect_uri": "https://portfolio.example.test/",
    }

    def fail_encryption(*_):
        raise DomainError("unavailable", "Secret storage is unavailable")

    try:
        with TestClient(app, base_url=settings.public_url) as admin:
            login = admin.post(
                "/api/v1/auth/login", json={"login": "admin", "password": PASSWORD}
            )
            admin.headers["X-CSRF-Token"] = login.json()["session"]["csrfToken"]
            with monkeypatch.context() as patch:
                patch.setattr(app.state.secrets.storage, "encrypt", fail_encryption)
                assert admin.post(CLIENTS, json=body).status_code == 503
            assert admin.get(CLIENTS).json() == []
            assert admin.get("/api/v1/secrets").json() == []
            assert admin.post(CLIENTS, json=body).status_code == 201
    finally:
        runtime.close()
