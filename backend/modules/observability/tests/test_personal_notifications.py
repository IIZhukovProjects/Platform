"""One private Telegram account. No network, production bot, or production login."""
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import insert, select, update
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.identity.repository import users
from platform_backend.modules.projects.repository import ProjectRepository, applications, repositories
from platform_backend.modules.vps.tests.support import store
from platform_backend.modules.observability import personal_notifications as personal
from platform_backend.modules.observability.alert_worker import AlertWorker
from platform_backend.modules.observability.monitoring_repository import MonitoringRepository
from .test_monitoring_token_reference import setup, configure, ADMIN, FIRST_TOKEN


class Bot:
    def __init__(self):
        self.sent = []
        self.proof = None

    def identity(self, token):
        assert token == FIRST_TOKEN
        return dict(is_bot=True, id=int(token.partition(':')[0]), username="fixture_bot")

    def updates(self, token, offset):
        assert token == FIRST_TOKEN
        return [dict(update_id=1, message=dict(text='/start '+self.proof,
                    chat=dict(id=42, type='private'), **{'from': dict(id=42, is_bot=False)}))]

    def send(self, token, chat, message):
        assert token == FIRST_TOKEN and chat == '42'
        self.sent.append(message)


@pytest.fixture
def native(setup):
    store, zone, platform, project, _, secret = setup
    configure(setup)
    repository = MonitoringRepository(store)
    catalog = ProjectRepository(store.engine)
    with catalog.transaction() as records:
        records.assign_observability_zone(project, zone)
    with store.engine.begin() as c:
        c.execute(insert(users).values(id='alice', name='Alice', is_admin=True, status='active', created_at=1))
        c.execute(insert(repositories).values(id='repo_test', payload='{}', next_sync_at=0))
        c.execute(insert(applications).values(id='app_test', project_id=project, repository_id='repo_test',
                                              slug='fixture', payload='{}'))
    bot = Bot()
    worker = AlertWorker(store, SimpleNamespace(projects=catalog), bot=bot, queries=object())
    return SimpleNamespace(worker=worker, bot=bot, repo=repository, actor=Principal('alice', True, session_id='session'),
                           service=worker.service, project=project, zone=zone, secret=secret.id)


def enable(n):
    n.repo.set_telegram(n.zone, True, 0, ADMIN)
    assert n.repo.authorize_telegram_enable(n.zone, 1)
    assert n.repo.telegram_result(n.zone, 1)
    config = n.repo.get(n.zone)
    link = n.service.link(n.actor)
    n.bot.proof = parse_qs(urlsplit(link['url']).query)['start'][0]
    personal.poll(n.worker, config)
    assert n.service.chat(n.actor)['connected']
    return config


def end(n, identity, status='succeeded', kind='deploy'):
    with n.worker.store.engine.begin() as c:
        personal.release_finished(c, dict(applicationId='app_test', id=identity, kind=kind,
                                         status=status, finishedAt=time.time()))


def test_native_pause_no_poll_no_secrets(native, monkeypatch):
    n = native
    monkeypatch.setattr('platform_backend.modules.observability.monitoring_tokens.reveal_token',
                        lambda *_: pytest.fail('must not resolve paused reference'))
    chat = n.service.chat(n.actor)
    assert chat['configured'] and chat['paused'] and not chat['available'] and not chat['enabled']
    assert FIRST_TOKEN not in str(chat) and n.secret not in str(chat)
    with pytest.raises(DomainError, match='paused'):
        n.service.link(n.actor)
    with pytest.raises(DomainError, match='managed'):
        n.service.configure_channel(n.actor, FIRST_TOKEN)
    with pytest.raises(DomainError):
        n.service.personal_enabled(ADMIN, True)
    denied = Principal('alice', False, (('project', n.project, ('observability.alerts.receive',)),), 'session')
    with pytest.raises(DomainError):
        n.service.subscription(denied, n.project, False, True)
    assert n.service.personal_enabled(n.actor, True)['enabled']
    assert n.service.subscription(n.actor, n.project, True, True)['releasesEnabled']
    end(n, 'ignored')
    with n.worker.store.engine.connect() as c:
        assert not c.scalar(select(personal.events.c.id))
    assert not n.bot.sent


def test_native_opt_in_and_release_gates(native):
    n = native
    config = enable(n)
    n.service.personal_enabled(n.actor, True)
    n.service.subscription(n.actor, n.project, True, True)
    assert n.service.subscription(n.actor, n.project, False)['releasesEnabled']
    end(n, 'build_skip', kind='build')
    end(n, 'deploy_ok')
    personal.notify(n.worker, config)
    assert len(n.bot.sent)==1 and 'deploy_ok' in n.bot.sent[0]
    end(n, 'pending', 'failed')
    n.service.personal_enabled(n.actor, False)
    personal.notify(n.worker, config)
    n.service.personal_enabled(n.actor, True)
    end(n, 'revoked')
    with n.worker.store.engine.begin() as c:
        c.execute(update(users).where(users.c.id=='alice').values(is_admin=False, status='disabled'))
    personal.notify(n.worker, config)
    assert len(n.bot.sent)==1


def test_global_pause_cancels_stale_attempt(native):
    n = native
    config = enable(n)
    n.service.personal_enabled(n.actor, True)
    n.service.subscription(n.actor, n.project, False, True)
    end(n, 'never')
    n.repo.set_telegram(n.zone, False, 1, ADMIN)
    personal.notify(n.worker, config)
    assert not n.bot.sent
    assert n.service.chat(n.actor)['connected'] and n.service.chat(n.actor)['paused']
    n.service.unlink(n.actor)
    assert not n.service.chat(n.actor)['connected'] and not n.service.chat(n.actor)['enabled']


def test_single_alert_per_cycle(native, monkeypatch):
    n = native
    config = enable(n)
    n.service.personal_enabled(n.actor, True)
    n.service.subscription(n.actor, n.project, True)
    alert = SimpleNamespace(id='a', name='HighLatency', projectId=n.project, state='firing', severity='warning')
    alerts = [alert]
    monkeypatch.setattr('platform_backend.modules.observability.active_alerts.read_active_alerts',
                        lambda *a, **k: alerts)
    for _ in range(2):
        personal.collect_alerts(n.worker, config)
        personal.notify(n.worker, config)
    assert len(n.bot.sent)==1 and 'HighLatency' in n.bot.sent[0]
    alerts.clear()
    personal.collect_alerts(n.worker, config)
    alerts.append(alert)
    personal.collect_alerts(n.worker, config)
    personal.notify(n.worker, config)
    assert len(n.bot.sent) == 1
    alerts.clear()
    personal.collect_alerts(n.worker, config)
    future = n.worker.clock() + 121
    n.worker.clock = lambda: future
    personal.collect_alerts(n.worker, config)
    alerts.append(alert)
    personal.collect_alerts(n.worker, config)
    personal.notify(n.worker, config)
    assert len(n.bot.sent) == 2


def test_expired_deploy_lease_and_outbox_retention(native):
    from platform_backend.modules.delivery.repository import DeliveryRepository, jobs
    n = native
    config = enable(n)
    n.service.personal_enabled(n.actor, True)
    n.service.subscription(n.actor, n.project, True, True)
    repo = DeliveryRepository(n.worker.store.engine)
    with repo.transaction(write=True) as records:
        records.add(jobs, 'expired', dict(id='expired', kind='deploy', status='running',
                    applicationId='app_test', environmentId='env_test'), application='app_test',
                    status='running', lease=1, created=1, environment='env_test')
    assert repo.claim('worker') is None
    assert repo.claim('worker') is None
    personal.notify(n.worker, config)
    assert len(n.bot.sent) == 1 and 'needs_attention' in n.bot.sent[0]
    n.worker.repository.prune(time.time() + 15 * 86400)
    with repo.engine.connect() as c:
        assert not c.scalar(select(personal.events.c.id))


def test_native_http_preferences_while_paused(native, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from platform_backend.api.observability.alerts import create_router

    n = native
    monkeypatch.setattr('platform_backend.modules.observability.monitoring_tokens.reveal_token',
                        lambda *_: pytest.fail('must not resolve paused reference'))
    app = FastAPI()
    app.include_router(create_router(n.service))

    @app.middleware("http")
    async def signed_in(request, call_next):
        request.state.principal = n.actor
        return await call_next(request)

    profile = '/api/v1/me/alert-telegram'
    preferences = f'/api/v1/projects/{n.project}/observability/alerts/subscription'
    with TestClient(app) as client:
        chat = client.get(profile).json()
        assert chat['configured'] and chat['paused'] and not chat['connected']
        assert client.put(profile, json={'enabled': True}).json()['enabled']
        assert client.put(preferences, json=dict(enabled=True, releasesEnabled=True)).json()['subscribed']
        assert client.put(preferences, json=dict(releasesEnabled=False)).json()['subscribed']
        assert client.put(preferences, json=dict(releasesEnabled=True)).json()['subscribed']
        assert client.put(preferences, json=dict(enabled=False)).json()['releasesEnabled']
        assert client.delete(profile).status_code == 204
        assert not client.get(preferences).json()['releasesEnabled']
        assert not client.get(profile).json()['enabled']
    assert not n.bot.sent


def test_ambiguous_platform_bot_is_rejected(native):
    n = native
    config = n.repo.get(n.zone)
    class Ambiguous:
        def execute(self, query):
            return SimpleNamespace(all=lambda: [
                SimpleNamespace(zone_id=zone, payload=config.model_copy(update=dict(zoneId=zone)).model_dump_json())
                for zone in (n.zone, "second")
            ])
    with pytest.raises(DomainError, match="Ambiguous"):
        personal.platform_bot(Ambiguous())


def test_release_only_permission_does_not_change_alert_preference(native):
    n = native
    actor = Principal('alice', False, (('project', n.project, (
        'observability.alerts.receive', 'application.read')),), 'session')
    n.service.subscription(n.actor, n.project, True, False)
    with pytest.raises(DomainError):
        n.service.subscription(actor, n.project, True)
    state = n.service.subscription(actor, n.project, releases=True)
    assert state['releasesEnabled'] and state['subscribed']
    state = n.service.subscription(actor, n.project, enabled=False)
    assert state['releasesEnabled'] and not state['subscribed']
    assert not n.bot.sent
