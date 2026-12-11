"""A firing and resolved alert fan out only to users authorized at delivery time."""

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from time import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from platform_backend.app import create_app
from platform_backend.infrastructure.database import metadata
from platform_backend.modules.identity.repository import security_state
from platform_backend.modules.observability.alert_repository import deliveries
from platform_backend.modules.observability.alert_worker import AlertWorker
from platform_backend.modules.vps.schema import initialize, versions
from sqlalchemy import create_engine, delete, insert, select

from mock.runtime import PASSWORD, Runtime

API = "/api/v1"
BOT = "123456:abcdefghijklmnopqrstuvwxyz_123456"
PROXY = "http://bot:secret@proxy.platform.test:3128"


class Bot:
    def __init__(self):
        self.inbox, self.sent = [], []

    def identity(self, token, proxy_url=None):
        assert token == BOT and proxy_url == PROXY
        return {"id": 123456, "is_bot": True, "username": "platform_alerts_bot"}

    def updates(self, token, offset, proxy_url=None):
        assert token == BOT and proxy_url == PROXY
        return [update for update in self.inbox if update["update_id"] >= offset]

    def send(self, token, chat, message, proxy_url=None):
        assert token == BOT and proxy_url == PROXY
        self.sent.append((chat, message))


class Metrics:
    def __init__(self):
        self.calls = []
        self.value = 40

    def query_zone(self, zone, tenant, route, params):
        self.calls.append((zone, tenant, route, params))
        return {
            "status": "success",
            "data": {
                "resultType": "vector",
                "result": (
                    [{"value": [1, str(self.value)]}] if self.value is not None else []
                ),
            },
        }


def login(client, user):
    result = client.post(
        API + "/auth/login", json={"login": user, "password": PASSWORD}
    )
    assert result.status_code == 200, result.text
    client.headers["X-CSRF-Token"] = result.json()["session"]["csrfToken"]
    return result.json()["user"]["id"]


def add_member(admin, client, project, role_id, name):
    created = admin.post(
        API + "/invitations",
        json={
            "memberships": [
                {
                    "roleId": role_id,
                    "scope": {"type": "project", "projectId": project},
                }
            ]
        },
    )
    assert created.status_code == 201, created.text
    token = parse_qs(urlsplit(created.json()["url"]).fragment)["token"][0]
    accepted = client.post(
        API + "/auth/invitations/accept",
        json={
            "token": token,
            "password": PASSWORD,
            "name": name,
            "login": name,
            "email": name + "@platform.invalid",
        },
    )
    assert accepted.status_code == 201, accepted.text
    user = login(client, name)
    membership = admin.get(API + "/memberships", params={"userId": user}).json()
    return membership[0]["id"]


@pytest.fixture(params=("sqlite", "postgresql"))
def alert_runtime(request):
    postgres_url = os.environ.get("PLATFORM_TEST_POSTGRES_URL")
    if request.param == "postgresql" and not postgres_url:
        pytest.skip("Set PLATFORM_TEST_POSTGRES_URL for PostgreSQL checks")
    fixture = Runtime(delay=0)
    original = fixture.store.engine
    try:
        if request.param == "sqlite":
            yield fixture
            return
        engine = create_engine(postgres_url)
        schema = "alerts_test_" + uuid4().hex
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE SCHEMA " + schema)
        try:
            isolated = engine.execution_options(schema_translate_map={None: schema})
            initialize(isolated)
            with original.connect() as source, isolated.begin() as destination:
                for table in metadata.sorted_tables:
                    if table is versions:
                        continue
                    rows = [
                        dict(row) for row in source.execute(select(table)).mappings()
                    ]
                    if table is security_state:
                        # initialize() seeds this singleton; the isolated fixture
                        # needs the source namespace/epoch, not a second row 1.
                        destination.execute(delete(table))
                    if rows:
                        destination.execute(insert(table), rows)
            fixture.store.engine = isolated
            yield fixture
        finally:
            fixture.store.engine = original
            with engine.begin() as connection:
                connection.exec_driver_sql("DROP SCHEMA " + schema + " CASCADE")
            engine.dispose()
    finally:
        fixture.close()


def test_alerts_end_to_end_and_live_access_checks(alert_runtime):
    fixture = alert_runtime
    bot, metrics = Bot(), Metrics()
    app = create_app(fixture.store, alert_telegram_bot=bot)
    with ExitStack() as stack:
        admin, alice, revoked, guest = [
            stack.enter_context(TestClient(app)) for _ in range(4)
        ]
        login(admin, "admin")
        login(guest, "viewer")
        project = admin.post(API + "/projects", json={"name": "Alerts test"}).json()[
            "id"
        ]
        zone_response = admin.post(
            API + "/observability/zones",
            json={
                "name": "Alerts zone",
                "primary": {"vpsId": "vps_hub", "failureDomain": "test"},
            },
        )
        assert zone_response.status_code == 201, zone_response.text
        zone = zone_response.json()["id"]
        assert (
            admin.put(
                API + f"/projects/{project}/observability-zone",
                json={"zoneId": zone},
            ).status_code
            == 200
        )
        root = API + f"/projects/{project}/observability/alerts"
        tg = API + "/observability/alert-channels/telegram"
        chat = API + "/me/alert-telegram"
        assert guest.put(tg, json={"token": BOT}).status_code == 403
        configured = admin.put(tg, json={"token": BOT, "proxyUrl": PROXY})
        assert configured.json()["usesProxy"] and PROXY not in configured.text
        assert configured.status_code == 200 and BOT not in configured.text
        role = admin.post(
            API + "/roles",
            json={
                "key": "metric-alert-recipient",
                "name": "Metric alerts",
                "permissions": ["observability.alerts.receive"],
                "scopeTypes": ["project"],
            },
        ).json()["id"]
        add_member(admin, alice, project, role, "alice")
        membership = add_member(admin, revoked, project, role, "revoked")
        assert (
            guest.put(root + "/subscription", json={"enabled": True}).status_code == 403
        )
        assert (
            alice.put(root + "/subscription", json={"enabled": True}).status_code == 409
        )

        now = [time()]
        zones = app.state.observability_workloads.zones
        workers = [
            AlertWorker(
                fixture.store, zones, bot=bot, queries=metrics, clock=lambda: now[0]
            )
            for _ in range(2)
        ]
        for index, client in enumerate((admin, alice, revoked, guest), start=101):
            linked = client.post(chat + "/link")
            assert linked.status_code == 201, linked.text
            proof = parse_qs(urlsplit(linked.json()["url"]).query)["start"][0]
            active_chat = {"id": index, "type": "private"}
            sender = {"id": index, "is_bot": False}
            if index == 101:
                bot.inbox.append(
                    {
                        "update_id": 1,
                        "message": {
                            "chat": {"id": -5, "type": "group"},
                            "from": sender,
                            "text": "/start " + proof,
                        },
                    }
                )
            bot.inbox.append(
                {
                    "update_id": index,
                    "message": {
                        "chat": active_chat,
                        "from": sender,
                        "text": "/start " + proof,
                    },
                }
            )
        workers[0].poll_bot()
        for client in (admin, alice, revoked, guest):
            assert client.get(chat).json()["connected"]
            subscribed = client.put(root + "/subscription", json={"enabled": True})
            assert subscribed.status_code == (403 if client is guest else 200)

        body = {
            "name": "Error rate",
            "query": "rate(errors_total[5m])",
            "comparison": "gt",
            "threshold": 10,
            "forSeconds": 30,
            "intervalSeconds": 30,
        }
        assert alice.post(root, json=body).status_code == 403
        created = admin.post(root, json=body)
        assert created.status_code == 201, created.text
        now[0] = time() + 1
        with ThreadPoolExecutor() as executor:
            list(executor.map(lambda worker: worker.evaluate(), workers))
        assert metrics.calls == [(zone, project, "metrics", {"query": body["query"]})]
        assert admin.get(root).json()[0]["state"] == "pending"
        workers[1].notify()
        assert not bot.sent

        now[0] += 31
        workers[0].evaluate()
        assert admin.get(root).json()[0]["state"] == "firing"
        assert admin.delete(API + "/memberships/" + membership).status_code == 204
        with ThreadPoolExecutor() as executor:
            for _ in range(2):
                list(executor.map(lambda worker: worker.notify(), workers))
        assert sorted(chat_id for chat_id, _ in bot.sent) == ["101", "102"]
        assert all(msg.startswith("Алерт сработал") for _, msg in bot.sent)

        now[0] += 31
        metrics.value = None
        workers[0].evaluate()
        assert admin.get(root).json()[0]["evaluation"] == "no-data"
        assert admin.get(root).json()[0]["state"] == "firing"

        now[0] += 31
        metrics.value = 2
        workers[1].evaluate()
        for _ in range(3):
            workers[0].notify()
        resolved = [
            chat_id for chat_id, msg in bot.sent if msg.startswith("Алерт снят")
        ]
        assert sorted(resolved) == ["101", "102"]

        with fixture.store.engine.connect() as connection:
            assert sorted(connection.scalars(select(deliveries.c.status))) == [
                "sent",
                "sent",
                "sent",
                "sent",
                "skipped",
                "skipped",
            ]
