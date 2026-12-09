import json
from types import SimpleNamespace
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.tests.support import store
from platform_backend.modules.observability.alert_repository import AlertRepository
from platform_backend.modules.observability.alerts import AlertService
from platform_backend.modules.observability.repository import MonitoringRepository
from platform_backend.modules.observability.tests.test_monitoring import zone
from platform_vps_worker.monitoring_bundle import telegram_config
from platform_vps_worker.notifications import set_telegram_delivery


ADMIN = Principal('admin', True)


def configured(store):
    ident = zone(store)
    repo = MonitoringRepository(store)
    repo.save(ident, 'vps_one', None, 0, '123:private-test-token', '123')
    return ident, repo, AlertService(AlertRepository(store.engine), None, store, None)


def test_toggle_preserves_collection_credentials_and_live_revision(store):
    ident, repo, service = configured(store)
    assert service.channel(ADMIN)['enabled']
    value = service.set_channel_enabled(ADMIN, False, 0)
    assert value['mode'] == 'alertmanager' and not value['enabled'] and value['pending']
    config = repo.get(ident)
    assert config.enabled and config.generation == 1 and config.telegramRevision == 1
    assert repo.credentials(ident)['token'] == '123:private-test-token'
    assert 'private-test-token' not in json.dumps(value)
    job = store.list_jobs()[0]
    assert job['kind'] == 'observability.telegram-delivery'
    with pytest.raises(DomainError):
        service.set_channel_enabled(Principal('reader', False), True, 1)
    with pytest.raises(DomainError, match='changed'):
        service.set_channel_enabled(ADMIN, True, 0)
    service.set_channel_enabled(ADMIN, True, 1)
    assert not repo.telegram_result(ident, 1)
    assert repo.telegram_result(ident, 2)
    assert not service.channel(ADMIN)['pending']
    repo.save(ident, 'vps_one', None, 1, '123:new-test-token', '123')
    assert repo.get(ident).telegramRevision == 2


def test_native_renderer_only_removes_telegram_integration():
    enabled = telegram_config()
    paused = telegram_config(False)
    assert enabled['route'] == paused['route']
    assert enabled['inhibit_rules'] == paused['inhibit_rules']
    assert paused['receivers'] == [{'name': 'telegram'}]


def test_worker_ignores_superseded_request_and_does_not_send_credentials(store):
    ident, repo, service = configured(store)
    service.set_channel_enabled(ADMIN, False, 0)
    job = store.list_jobs()[0]
    calls = []
    class Agent:
        def __init__(self, *args):
            pass
        def request(self, method, path, body):
            calls.append(body)
            return {'status': 'succeeded'}
        def close(self):
            pass
    result = set_telegram_delivery(store, job, client_factory=Agent)
    assert result['telegramEnabled'] is False
    assert calls[0]['argv'][-2] == 'false'
    assert 'private-test-token' not in json.dumps(calls)
    assert repo.get(ident).telegramAppliedRevision == 1
    service.set_channel_enabled(ADMIN, True, 1)
    assert set_telegram_delivery(store, job, client_factory=Agent) == {'superseded': True}
    assert len(calls) == 1
