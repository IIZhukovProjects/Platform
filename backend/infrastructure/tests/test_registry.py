"""Infrastructure image credentials stay bounded and inside typed agent payloads."""

import json
import os
from types import SimpleNamespace

import pytest

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.registry import bundle_registry
from platform_backend.infrastructure.data.agent import AgentTasks
from platform_backend.settings import Settings

SERVER = '10.77.0.5:5443'
IMAGE = SERVER + '/platform/observability-alloy@sha256:' + 'a' * 64
SECRET = 'qa-only-registry-secret'


@pytest.fixture
def config(tmp_path):
    credential = tmp_path / 'pull.json'; credential.write_text(json.dumps({'username': 'qa-user', 'password': SECRET})); credential.chmod(0o600)
    ca = tmp_path / 'ca.crt'; ca.write_text('synthetic public CA'); ca.chmod(0o644)
    return Settings(image_registry=SERVER, image_registry_credentials_file=str(credential), image_registry_ca_file=str(ca))


def payload(image=IMAGE):
    return {'files': {'compose.json': json.dumps({'services': {'logs': {'image': image}}})}}


def test_settings_are_captured_once_with_existing_env_alias():
    env = {'PLATFORM_DELIVERY_REGISTRY': SERVER, 'PLATFORM_DELIVERY_PULL_CREDENTIAL_FILE': '/state/registry-pull.json',
           'PLATFORM_IMAGE_REGISTRY_CA_FILE': '/state/registry-ca.crt'}
    settings = Settings.load(env); env['PLATFORM_DELIVERY_REGISTRY'] = 'changed'
    assert settings.image_registry == SERVER and settings.image_registry_credentials_file == '/state/registry-pull.json'


def test_only_configured_private_digest_image_gets_transient_credentials(config):
    body = payload(); before = json.dumps(body)
    value = bundle_registry(config, body)
    assert value == {'server': SERVER, 'username': 'qa-user', 'password': SECRET, 'caPem': 'synthetic public CA'}
    assert json.dumps(body) == before and SECRET not in before
    assert bundle_registry(config, payload('docker.io/library/busybox:1.37.0')) is None
    with pytest.raises(DomainError): bundle_registry(config, payload(SERVER + '/image:latest'))


def test_wrong_ca_file_cannot_send_private_key_to_agent(config):
    from pathlib import Path
    Path(config.image_registry_ca_file).write_text('-----BEGIN PRIVATE KEY-----\nsynthetic-private-key')
    with pytest.raises(DomainError): bundle_registry(config, payload())


@pytest.mark.parametrize('unsafe', ['mode', 'symlink', 'hardlink', 'fifo', 'large', 'malformed', 'extra-key', 'username-colon'])
def test_credentials_fail_closed_before_blocking_read_or_leaking_errors(config, unsafe):
    from pathlib import Path
    path = Path(config.image_registry_credentials_file)
    if unsafe == 'mode': path.chmod(0o644)
    elif unsafe == 'symlink':
        original = path.with_suffix('.original'); path.rename(original); path.symlink_to(original)
    elif unsafe == 'fifo': path.unlink(); os.mkfifo(path, 0o600)
    elif unsafe == 'hardlink': os.link(path, path.with_suffix('.hardlink'))
    elif unsafe == 'large': path.write_bytes(b'x' * 16385)
    elif unsafe == 'malformed': path.write_text(SECRET)
    elif unsafe == 'extra-key': path.write_text(json.dumps({'username': 'qa-user', 'password': SECRET, 'server': 'evil'}))
    else: path.write_text(json.dumps({'username': 'qa:user', 'password': SECRET}))
    with pytest.raises(DomainError) as error: bundle_registry(config, payload())
    assert SECRET not in str(error.value)


@pytest.mark.parametrize('capable', [False, True])
def test_old_agent_fails_before_post_and_new_payload_is_not_durable(config, monkeypatch, capable):
    events = []
    class Client:
        def request(self, method, path, *body):
            events.append((method, path, body))
            if method == 'GET':
                return {'version': 1, 'features': ['bundle-group-writable-directories', *(['bundle-registry-pull-v1'] if capable else [])]}
            assert json.loads(body[0]['payload'])['registry']['password'] == SECRET
            return {'status': 'succeeded', 'result': {'applied': True}}
        def close(self): pass
    tasks = AgentTasks(SimpleNamespace(config=config))
    monkeypatch.setattr(tasks, 'client', lambda _: Client())
    context = SimpleNamespace(check=lambda: None, job={'id': 'qa-job', 'fence': 1, 'generation': 1})
    arguments = (SimpleNamespace(instanceId='qa', vpsId='vps-qa'), 'apply', payload(), context, 'qa-step')
    if capable:
        assert tasks.call(*arguments, feature='bundle-group-writable-directories') == {'applied': True}
    else:
        with pytest.raises(DomainError, match='bundle-registry-pull-v1'): tasks.call(*arguments)
        assert all(event[0] != 'POST' for event in events)
