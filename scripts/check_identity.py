"""Run DATABASE_URL=... python scripts/check_identity.py; all writes use a temporary schema."""

import json, os, time
from uuid import uuid4
from pathlib import Path
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text, insert, update, inspect
from platform_backend.modules.vps.repository import (
    Store,
    hosts,
    jobs,
    set_host_projects,
)
from platform_backend.modules.identity.passwords import password_hash
from platform_backend.app import create_app
from fastapi.testclient import TestClient
from platform_backend.infrastructure.execution import guarded, LeaseLost, checkpoint
from platform_vps_worker.execution import JobExecution

url = os.environ["DATABASE_URL"]
engine = create_engine(url)
schema = "accept_" + uuid4().hex
with engine.begin() as c:
    c.exec_driver_sql("CREATE SCHEMA " + schema)
config = replace(
    __import__("platform_backend.settings", fromlist=["Settings"]).Settings.load({}),
    secure_cookies=False,
)
store = None
try:
    from urllib.parse import quote
    from sqlalchemy.engine import make_url

    scoped = make_url(url).update_query_dict({"options": "-csearch_path=" + schema})
    store = Store(
        scoped,
        Fernet.generate_key(),
        "/tmp/platform-identity-acceptance",
        config=config,
    )
    for identity, ip in [("one", "10.77.0.1"), ("two", "10.77.0.3")]:
        with store.engine.begin() as c:
            c.execute(
                insert(hosts).values(
                    id=identity,
                    name=identity,
                    mesh_ip=ip,
                    status="ready",
                    public=json.dumps(
                        {
                            "sshHost": "192.0.2.1",
                            "sshPort": 22,
                            "sshUser": "root",
                            "agentUrl": "http://agent",
                        }
                    ),
                    credential=store.encrypt(
                        {"agent_token": "test-only-token-long-enough"}
                    ),
                    observation="{}",
                    updated_at=time.time(),
                )
            )
    for identity in ("one", "two"):
        store.enqueue(identity, "vps.command", {"argv": ["true"]}, "command")
    with ThreadPoolExecutor(max_workers=8) as ex:
        claims = list(ex.map(lambda i: store.claim(str(i), lane="control"), range(8)))
    active = [c for c in claims if c]
    assert len(active) == 2 and {c["host_id"] for c in active} == {"one", "two"}
    old = active[0]
    with store.engine.begin() as c:
        c.execute(
            update(jobs)
            .where(jobs.c.id == old["id"])
            .values(lease_until=time.time() - 1)
        )
    replacement = store.claim("replacement", lane="control")
    with guarded(JobExecution(store, old)):
        try:
            store.save_host(old["host_id"], status="failed")
        except LeaseLost:
            pass
        else:
            raise AssertionError("Stale writer was accepted")
    assert store.host(old["host_id"])["status"] == "ready"
    for item in active[1:] + [replacement]:
        assert store.finish(item, "succeeded")
    a, b = store.network(), store.network()
    a["dns_records"] = {"a": "10.77.0.1"}
    store.save_network(a)
    try:
        store.save_network(b)
    except ValueError:
        pass
    else:
        raise AssertionError("Network CAS accepted stale value")
    apps = [create_app(store, settings=config), create_app(store, settings=config)]
    repo = apps[0].state.identity.repository
    with repo.transaction() as records:
        records.add(
            "users",
            id="admin",
            email="admin@example.org",
            login="admin",
            name="Admin",
            password_hash=password_hash("test-password-long-enough"),
            status="active",
            is_admin=True,
            email_verified=True,
            created_at=time.time(),
            revision=1,
        )
    set_host_projects(store, "one", ["lectify"])
    with TestClient(apps[0]) as admin:
        result = admin.post(
            "/api/v1/auth/login",
            json={"login": "admin", "password": "test-password-long-enough"},
        )
        assert result.status_code == 200, result.text
        admin.headers["X-CSRF-Token"] = result.json()["session"]["csrfToken"]
        invite = admin.post(
            "/api/v1/invitations",
            json={
                "memberships": [
                    {
                        "roleId": "role_vps_read",
                        "scope": {"type": "project", "projectId": "lectify"},
                    }
                ]
            },
        ).json()
        token = invite["url"].split("#token=")[1]

        def accept(i):
            with TestClient(apps[i]) as c:
                return c.post(
                    "/api/v1/auth/invitations/accept",
                    json={
                        "token": token,
                        "name": "Alice",
                        "login": "alice",
                        "email": "alice@example.org",
                        "password": "test-password-long-enough",
                    },
                ).status_code

        with ThreadPoolExecutor(max_workers=2) as ex:
            accepted = list(ex.map(accept, (0, 1)))
        assert sorted(accepted) == [201, 422], accepted
        with TestClient(apps[0]) as alice:
            result = alice.post(
                "/api/v1/auth/login",
                json={"login": "alice", "password": "test-password-long-enough"},
            )
            assert result.status_code == 200, result.text
            with TestClient(apps[1], cookies=dict(alice.cookies)) as replica:
                assert replica.get("/api/v1/session").status_code == 200
                assert replica.get("/api/v1/vps/one").status_code == 200
                assert replica.get("/api/v1/vps/two").status_code == 403
                member = repo.all("memberships", user_id=result.json()["user"]["id"])[0]
                assert (
                    admin.delete("/api/v1/memberships/" + member["id"]).status_code
                    == 204
                )
                assert replica.get("/api/v1/vps/one").status_code == 403
    print(
        json.dumps(
            {
                "postgresConcurrentHostClaims": True,
                "postgresStaleWriterFenced": True,
                "postgresNetworkCAS": True,
                "postgresInvitationSingleUse": True,
                "postgresSharedSessions": True,
                "postgresProjectIsolation": True,
                "postgresImmediatePermissionRevocation": True,
            }
        )
    )
finally:
    if store:
        store.engine.dispose()
    with engine.begin() as c:
        c.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
    engine.dispose()
