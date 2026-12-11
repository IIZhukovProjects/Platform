"""Fresh private registries accept only the verified public dependency artifact."""

from copy import deepcopy
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
import urllib.request

import pytest

from platform_cli import runtime_artifacts as artifacts


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    public = b'synthetic verified public dependency archive'
    monkeypatch.setattr(artifacts, 'ARCHIVE_BYTES', len(public))
    monkeypatch.setattr(artifacts, 'ARCHIVE_SHA256', hashlib.sha256(public).hexdigest())
    configuration = tmp_path / 'registry-client'; configuration.mkdir(mode=0o700)
    (configuration / 'config.json').write_text('{"auths":{"10.77.0.5:5443":{"auth":"qa-only-secret"}}}')
    (configuration / 'config.json').chmod(0o600)
    image = {'Id': artifacts.CONFIG, 'Os': 'linux', 'Architecture': 'amd64', 'Config': {'Labels': deepcopy(artifacts.LABELS)}}
    value = SimpleNamespace(root=tmp_path, configuration=configuration, image=image, body=public, events=[], pushed=artifacts.MANIFEST)
    class Response(BytesIO):
        status = 200
        def geturl(self): return 'https://release-assets.githubusercontent.com/owned-asset'
    def build(*handlers):
        assert any(isinstance(handler, urllib.request.ProxyHandler) and handler.proxies == {} for handler in handlers)
        assert not any(isinstance(handler, urllib.request.HTTPBasicAuthHandler) for handler in handlers)
        def open(url, timeout):
            assert isinstance(url, str) and url == artifacts.URL and 'qa-only-secret' not in url
            return Response(value.body)
        return SimpleNamespace(open=open)
    monkeypatch.setattr(artifacts.urllib.request, 'build_opener', build)
    monkeypatch.setattr(artifacts.shutil, 'disk_usage', lambda _: SimpleNamespace(free=8 * 1024**3))
    original_download = artifacts.download
    def download(stream):
        value.descriptor = stream.fileno()
        assert os.fstat(stream.fileno()).st_mode & 0o777 == 0o600
        original_download(stream)
    monkeypatch.setattr(artifacts, 'download', download)
    def docker(*args, stream=None):
        value.events.append(args)
        assert 'qa-only-secret' not in str(args)
        if args == ('load',):
            assert stream.fileno() == value.descriptor and stream.tell() == 0
            assert stream.read() == public
            return b'Loaded public image'
        if args[:2] == ('image', 'inspect'): return json.dumps([value.image]).encode()
        if args[0] == 'tag': return b''
        assert args == ('--config', str(configuration), 'push', '10.77.0.5:5443/platform/observability-alloy:v1.21.1-platform-wal1')
        return ('v1.21.1-platform-wal1: digest: ' + value.pushed + ' size: 1024\n').encode()
    monkeypatch.setattr(artifacts, 'docker', docker)
    return value


@pytest.mark.parametrize('identity', [artifacts.CONFIG, artifacts.MANIFEST])
def test_seed_uses_same_verified_descriptor_and_only_existing_private_push_auth(fixture, identity, capsys):
    fixture.image['Id'] = identity
    artifacts.seed_local('10.77.0.5:5443', str(fixture.configuration), str(fixture.root))
    assert fixture.events[0] == ('load',)
    assert fixture.events[-1][:3] == ('--config', str(fixture.configuration), 'push')
    assert json.loads(capsys.readouterr().out)['manifestDigest'] == artifacts.MANIFEST
    assert list(fixture.root.iterdir()) == [fixture.configuration]


@pytest.mark.parametrize('bad', ['sha', 'short', 'long', 'disk', 'credential-mode', 'credential-link', 'directory-mode'])
def test_bad_public_download_or_closed_config_never_reaches_docker(fixture, monkeypatch, bad):
    if bad == 'sha': fixture.body = b'x' * len(fixture.body)
    elif bad == 'short': fixture.body = fixture.body[:-1]
    elif bad == 'long': fixture.body += b'!'
    elif bad == 'disk': monkeypatch.setattr(artifacts.shutil, 'disk_usage', lambda _: SimpleNamespace(free=2 * 1024**3))
    elif bad == 'credential-mode': (fixture.configuration / 'config.json').chmod(0o644)
    elif bad == 'credential-link': os.link(fixture.configuration / 'config.json', fixture.configuration / 'hardlink')
    else: fixture.configuration.chmod(0o755)
    with pytest.raises(ValueError):
        artifacts.seed_local('10.77.0.5:5443', str(fixture.configuration), str(fixture.root))
    assert not fixture.events
    assert not [path for path in fixture.root.iterdir() if path != fixture.configuration]


@pytest.mark.parametrize('bad', ['identity', 'architecture', 'upstream-label', 'binary-label', 'push-conversion'])
def test_image_or_converted_push_cannot_open_runtime_gate(fixture, bad):
    if bad == 'identity': fixture.image['Id'] = 'sha256:' + '0' * 64
    elif bad == 'architecture': fixture.image['Architecture'] = 'arm64'
    elif bad.endswith('label'):
        key = 'platform.observability.' + ('upstream' if bad == 'upstream-label' else 'binary-sha256')
        fixture.image['Config']['Labels'][key] = 'wrong'
    else: fixture.pushed = 'sha256:' + '0' * 64
    with pytest.raises(ValueError): artifacts.seed_local('10.77.0.5:5443', str(fixture.configuration), str(fixture.root))
    if bad != 'push-conversion': assert not any('push' in event for event in fixture.events)


@pytest.mark.parametrize('url', ['http://github.com/file', 'https://github.com.evil.test/file',
                                'https://user:password@github.com/file', 'https://127.0.0.1/file',
                                'https://release-assets.githubusercontent.com:444/file'])
def test_redirect_policy_cannot_send_public_request_elsewhere(url):
    with pytest.raises(ValueError): artifacts.public_url(url)


def test_public_redirect_never_forwards_auth_or_cookies():
    request = urllib.request.Request(artifacts.URL, headers={'Authorization': 'private', 'Cookie': 'private', 'Proxy-Authorization': 'private'})
    redirect = artifacts.PublicRedirects().redirect_request(request, None, 302, 'Found', {},
        'https://release-assets.githubusercontent.com/asset')
    assert all(not redirect.has_header(name) for name in ('Authorization', 'Cookie', 'Proxy-Authorization'))
    assert artifacts.PublicRedirects.max_redirections == 3


def test_slow_stream_stops_at_deadline_without_waiting_for_eof(monkeypatch):
    clock = [0]
    calls = []
    class Trickle:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def geturl(self): return artifacts.URL
        def read(self, _): pytest.fail('A whole-buffer read can accumulate forever')
        def read1(self, maximum):
            assert maximum == 1024 * 1024
            clock[0] += 31
            calls.append(clock[0])
            return b'x'  # Never EOF; the bounded reader must stop independently.
    monkeypatch.setattr(artifacts.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(artifacts.urllib.request, 'build_opener', lambda *_: SimpleNamespace(open=lambda *_a, **_kw: Trickle()))
    monkeypatch.setattr(artifacts, 'ARCHIVE_BYTES', 10000)
    with pytest.raises(artifacts.ArtifactError, match='download bound'):
        artifacts.download(BytesIO())
    assert len(calls) == 30 and clock[0] == 930


def test_initial_hook_uploads_only_dependency_helper_and_nonsecret_arguments(tmp_path):
    events = []
    node = SimpleNamespace(put=lambda *args: events.append(('put', args)), command=lambda *args: events.append(('command', args)))
    artifacts.seed_alloy(node, '10.77.0.5:5443', '/installation/registry-client', '/installation')
    assert events[0][1][0].name == 'runtime_artifacts.py' and events[0][1][2] == 0o600
    assert events[1] == ('command', ('python3', '/installation/runtime-artifacts.py', '10.77.0.5:5443', '/installation/registry-client', '/installation'))


def test_initial_registry_starts_before_dependency_seed(monkeypatch):
    from platform_cli.installation_edge import configure_builder
    events = []
    class Node:
        def __init__(self, name): self.name = name
        def command(self, *args, **kwargs):
            events.append((self.name, args))
            return 'synthetic public result'
        def read(self, _): return b'PUBLIC QA CA'
        def put(self, *args, **kwargs): pass
    nodes = {'registry': Node('registry'), 'builder': Node('builder')}
    installation = SimpleNamespace(topology=SimpleNamespace(hosts=list(nodes), worker_targets=['builder']),
        root='/installation', release_dir='/reviewed-release', nodes=nodes, builder='registry', build_worker='builder', id='qa')
    monkeypatch.setattr(artifacts, 'seed_alloy', lambda *args: events.append(('seed', args)))
    configure_builder(installation, '10.77.0.5:5443', 'qa-only-password', None)
    assert events[-1] == ('seed', (nodes['builder'], '10.77.0.5:5443', '/installation/registry-client', '/installation'))
    assert any(node == 'registry' and args[:2] == ('docker', 'run') for node, args in events[:-1])


def test_packaging_recipe_and_provenance_match_pinned_public_artifact():
    root = Path(__file__).parents[2]
    provenance = json.loads((root / 'deploy/observability/alloy/provenance.json').read_text())['verifiedArtifact']
    recipe = root / 'deploy/observability/alloy/package.Dockerfile'
    assert hashlib.sha256(recipe.read_bytes()).hexdigest() == provenance['packagingRecipeSha256']
    assert provenance['archiveSha256'] == artifacts.ARCHIVE_SHA256 and provenance['archiveBytes'] == artifacts.ARCHIVE_BYTES
    assert provenance['manifestDigest'] == artifacts.MANIFEST and provenance['configDigest'] == artifacts.CONFIG


@pytest.mark.parametrize('output', ['10.77.0.5:5443/platform/observability-alloy:v1.21.1-platform-wal1\n',
    'Layer already exists: ' + artifacts.MANIFEST, 'v1: digest: sha256:' + '0'*64 + ' size: 1024\n'])
def test_push_requires_a_manifest_digest_receipt_not_just_success_or_a_reference(fixture, monkeypatch, output):
    accepted = artifacts.docker
    def docker(*args, stream=None):
        if 'push' in args: return output.encode()
        return accepted(*args, stream=stream)
    monkeypatch.setattr(artifacts, 'docker', docker)
    with pytest.raises(artifacts.ArtifactError, match='manifest'):
        artifacts.seed_local('10.77.0.5:5443', str(fixture.configuration), str(fixture.root))
