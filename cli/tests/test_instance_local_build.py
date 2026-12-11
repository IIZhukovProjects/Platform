"""Local UI builds consume immutable source and preserve normal rollout guards."""

import copy
import hashlib
import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from platform_cli import instance_update as update
from platform_cli.client import ClientError
from platform_cli.main import parser


SOURCE = 'a' * 40
TAG = 'platform-install-ui:' + SOURCE
CONFIG = json.dumps(dict(architecture='amd64', os='linux',
    config={'Labels': {'platform.source': SOURCE}}, rootfs={'type': 'layers', 'diff_ids': []})).encode()
IDENTITY = 'sha256:' + hashlib.sha256(CONFIG).hexdigest()


def metadata(**changes):
    value = dict(Id=IDENTITY, Architecture='amd64', Os='linux',
                 Config={'Labels': {'platform.source': SOURCE}})
    value.update(changes)
    return [value]


def member(archive, name, content):
    info = tarfile.TarInfo(name)
    info.size = len(content)
    archive.addfile(info, io.BytesIO(content))


@pytest.fixture
def build(tmp_path, monkeypatch):
    archive = tmp_path / 'immutable.tgz'
    with tarfile.open(archive, 'w:gz') as saved:
        member(saved, 'frontend/package.json', b'{"from":"immutable-archive"}')
        member(saved, 'frontend/Dockerfile', b'FROM node:24-alpine AS build\nFROM nginx:stable-alpine\n')
    dirty = tmp_path / 'dirty-checkout'
    (dirty / 'frontend/node_modules').mkdir(parents=True)
    (dirty / 'frontend/dist').mkdir()
    (dirty / 'frontend/package.json').write_text('{"from":"dirty-checkout"}')
    monkeypatch.chdir(dirty)
    result = SimpleNamespace(archive=archive, calls=[], inspect=metadata(), damage=None)

    def run(argv, **kwargs):
        result.calls.append(argv)
        if argv[:2] == ['docker', 'build']:
            context = Path(argv[-1])
            assert context != dirty / 'frontend'
            assert context.joinpath('package.json').read_bytes() == b'{"from":"immutable-archive"}'
            assert not (context / 'node_modules').exists() and not (context / 'dist').exists()
            assert '--platform=linux/amd64' in argv
            assert '--label' in argv and 'platform.source=' + SOURCE in argv
            result.context = context
            return SimpleNamespace(returncode=0)
        assert argv[:3] == ['docker', 'image', 'save'] and argv[-1] == TAG
        destination = Path(argv[4])
        assert destination.stat().st_mode & 0o777 == 0o600
        manifest = [{'Config': 'config.json', 'RepoTags': [TAG], 'Layers': []}]
        if result.damage == 'tag':
            manifest[0]['RepoTags'] = ['unrelated-image:latest']
        elif result.damage == 'multiple':
            manifest.append(copy.deepcopy(manifest[0]))
        with tarfile.open(destination, 'w') as saved:
            member(saved, 'manifest.json', json.dumps(manifest).encode())
            member(saved, 'config.json', b'wrong-config' if result.damage == 'identity' else CONFIG)
        return SimpleNamespace(returncode=0)

    def output(argv, **kwargs):
        assert argv == ['docker', 'image', 'inspect', TAG]
        return json.dumps(result.inspect).encode()

    monkeypatch.setattr(update.subprocess, 'run', run)
    monkeypatch.setattr(update.subprocess, 'check_output', output)
    return result


def test_local_build_is_immutable_amd64_single_image_and_private_with_cleanup(build):
    with update.build_ui_locally(build.archive, SOURCE) as artifact:
        assert artifact['imageId'] == IDENTITY and artifact['platform'] == 'linux/amd64'
        assert artifact['tag'] == TAG
        path = artifact['path']
        assert path.stat().st_mode & 0o777 == 0o600
        assert artifact['sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert build.context.is_dir()
    assert not path.exists() and not build.context.exists()
    assert len(build.calls) == 2


@pytest.mark.parametrize('damage', ['tag', 'multiple', 'identity'])
def test_local_archive_rejects_unrelated_or_multiple_images(build, damage):
    build.damage = damage
    with pytest.raises(ClientError, match='only the selected image'):
        with update.build_ui_locally(build.archive, SOURCE):
            pytest.fail('Unsafe image archive accepted')
    assert not build.context.exists()


@pytest.mark.parametrize('changes', [
    {'Architecture': 'arm64'}, {'Os': 'windows'}, {'Id': 'sha256:' + 'b' * 64},
    {'Config': {'Labels': {'platform.source': 'b' * 40}}}, {'Config': {'Labels': None}},
])
def test_remote_identity_rejects_wrong_architecture_source_or_image(changes):
    with pytest.raises(ClientError, match='does not match'):
        update.ui_image_identity(metadata(**changes), SOURCE, IDENTITY)


def test_bad_local_architecture_stops_before_save(build):
    build.inspect = metadata(Architecture='arm64')
    with pytest.raises(ClientError):
        with update.build_ui_locally(build.archive, SOURCE):
            pytest.fail('Wrong architecture accepted')
    assert len(build.calls) == 1 and not build.context.exists()


def test_archive_cannot_escape_temporary_source_directory(build):
    with tarfile.open(build.archive, 'w:gz') as saved:
        member(saved, '../outside', b'bad')
    with pytest.raises(tarfile.FilterError):
        with update.build_ui_locally(build.archive, SOURCE):
            pytest.fail('Archive traversal accepted')
    assert not build.calls


class Node:
    def __init__(self, *, inspect=None, checksum_fails=False):
        self.calls, self.uploads = [], []
        self.inspect, self.checksum_fails = inspect or metadata(), checksum_fails

    def put(self, source, destination):
        self.uploads.append((source, destination))

    def command(self, *argv, **kwargs):
        self.calls.append((argv, kwargs))
        if argv[:3] == ('docker', 'image', 'inspect'):
            return json.dumps(self.inspect)
        if argv[:2] == ('sha256sum', '-c') and self.checksum_fails:
            raise ClientError('Checksum failed')
        return ''


def test_local_stage_loads_only_verified_image_and_keeps_nginx_guards(build):
    node = Node()
    with update.build_ui_locally(build.archive, SOURCE) as artifact:
        images = update.stage(node, '/private/run', build.archive, SOURCE, ['ui'], ui_image=artifact)
        assert images == {'ui': IDENTITY}
        verify = next(kwargs['stdin'] for argv, kwargs in node.calls if argv[:2] == ('sha256sum', '-c'))
        assert verify == (artifact['sha256'] + '  /private/run/ui-image.tar\n').encode()
    argv = [call for call, _ in node.calls]
    assert ('docker', 'image', 'load', '--input', '/private/run/ui-image.tar') in argv
    assert all('/source.tgz' not in destination for _, destination in node.uploads)
    assert not any('build' in call or call[0] == 'tar' for call in argv)
    checks = [call for call in argv if call[:2] == ('docker', 'run')]
    assert len(checks) == 2 and all(IDENTITY in call for call in checks)
    assert any('--user=nginx' in call for call in checks)
    assert any(call[-2:] == ('nginx', '-t') for call in checks)


@pytest.mark.parametrize('failure', ['checksum', 'identity'])
def test_invalid_transport_never_reaches_runtime_checks(build, failure):
    node = Node(checksum_fails=failure == 'checksum',
                inspect=metadata(Id='sha256:' + 'b' * 64) if failure == 'identity' else None)
    with update.build_ui_locally(build.archive, SOURCE) as artifact:
        with pytest.raises(ClientError):
            update.stage(node, '/private/run', build.archive, SOURCE, ['ui'], ui_image=artifact)
    assert not any(argv[:2] == ('docker', 'run') for argv, _ in node.calls)
    if failure == 'checksum':
        assert not any(argv[:3] == ('docker', 'image', 'load') for argv, _ in node.calls)


def test_default_stage_retains_remote_build_compatibility(build):
    node = Node()
    assert update.stage(node, '/private/run', build.archive, SOURCE, ['ui']) == {'ui': TAG}
    assert any('build' in argv for argv, _ in node.calls)
    assert any(destination.endswith('/source.tgz') for _, destination in node.uploads)


@pytest.mark.parametrize('component', ['api', 'all', 'workers', 'vpn', 'data-infra'])
def test_local_build_flag_rejects_every_non_ui_component_before_connection(component):
    with pytest.raises(ClientError, match='requires --component ui'):
        update.redeploy(SimpleNamespace(component=component, build_locally=True), None, {}, None, SOURCE, None)


def test_parser_and_stage_require_explicit_ui_scope(build):
    assert parser().parse_args(['instance', 'redeploy', 'prod', '--component', 'ui', '--build-locally']).build_locally
    assert not parser().parse_args(['instance', 'redeploy', 'prod', '--component', 'ui']).build_locally
    with update.build_ui_locally(build.archive, SOURCE) as artifact:
        with pytest.raises(ClientError, match='UI only'):
            update.stage(Node(), '/private/run', build.archive, SOURCE, ['ui', 'api'], ui_image=artifact)


def oci_archive(path, damage=None, *, attestation=True, root_manifest=False):
    blobs = {}
    media = 'application/vnd.oci.image.'

    def descriptor(value, kind):
        raw = json.dumps(value, separators=(',', ':')).encode()
        digest = hashlib.sha256(raw).hexdigest()
        blobs['blobs/sha256/' + digest] = raw
        return {'digest': 'sha256:' + digest, 'size': len(raw), 'mediaType': kind}

    config = json.loads(CONFIG)
    if damage == 'config-source':
        config['config']['Labels']['platform.source'] = 'b' * 40
    elif damage == 'config-arch':
        config['architecture'] = 'arm64'
    elif damage == 'config-rootfs':
        config['rootfs']['diff_ids'] = ['sha256:' + 'b' * 64]
    config_desc = descriptor(config, media + 'config.v1+json')
    runtime = descriptor({'schemaVersion': 2, 'mediaType': media + 'manifest.v1+json',
                          'config': config_desc, 'layers': []}, media + 'manifest.v1+json')
    runtime['platform'] = {'os': 'linux', 'architecture': 'amd64'}
    children = [runtime]
    if attestation:
        subject_digest = 'b' * 64 if damage == 'attestation-subject' else runtime['digest'][7:]
        subject_name = 'unrelated-image' if damage == 'attestation-name' else 'pkg:docker/platform-install-ui@' + SOURCE + '?platform=linux%2Famd64'
        statement = descriptor({'_type': 'https://in-toto.io/Statement/v0.1',
            'subject': [{'name': subject_name, 'digest': {'sha256': subject_digest}}]}, 'application/vnd.in-toto+json')
        attestation_config = descriptor(dict(os='unknown', architecture='unknown'), media + 'config.v1+json')
        child = descriptor({'schemaVersion': 2, 'mediaType': media + 'manifest.v1+json',
            'config': attestation_config, 'layers': [statement]}, media + 'manifest.v1+json')
        child['platform'] = {'os': 'unknown', 'architecture': 'unknown'}
        child['annotations'] = {'vnd.docker.reference.type': 'attestation-manifest',
            'vnd.docker.reference.digest': 'sha256:' + 'b' * 64 if damage == 'attestation-reference' else runtime['digest']}
        children.append(child)
    if damage == 'second-runtime':
        children.append(copy.deepcopy(runtime))
    elif damage == 'unrelated-architecture':
        unrelated = copy.deepcopy(runtime)
        unrelated['platform'] = {'os': 'linux', 'architecture': 'arm64'}
        children.append(unrelated)
    root = copy.deepcopy(runtime) if root_manifest else descriptor({'schemaVersion': 2,
        'mediaType': media + 'index.v1+json', 'manifests': children}, media + 'index.v1+json')
    if damage == 'manifest-root-with-children':
        unverified_config = copy.deepcopy(config)
        unverified_config['config']['Cmd'] = ['/unverified-command']
        unverified = descriptor(unverified_config, media + 'config.v1+json')
        root = descriptor({'schemaVersion': 2, 'mediaType': media + 'manifest.v1+json',
            'config': unverified, 'layers': [], 'manifests': [runtime]}, media + 'manifest.v1+json')
    root['annotations'] = {'io.containerd.image.name': 'docker.io/library/' + TAG,
                           'org.opencontainers.image.ref.name': SOURCE}
    if damage == 'index-tag':
        root['annotations']['io.containerd.image.name'] = 'docker.io/library/unrelated:latest'
    index = {'schemaVersion': 2, 'mediaType': media + 'index.v1+json', 'manifests': [root]}
    if damage == 'second-root':
        index['manifests'].append(copy.deepcopy(root))
    if damage == 'root-digest':
        blobs['blobs/sha256/' + root['digest'][7:]] += b' '
    elif damage == 'root-size':
        root['size'] += 1
    with tarfile.open(path, 'w') as saved:
        member(saved, 'manifest.json', json.dumps([{'Config': 'blobs/sha256/' + config_desc['digest'][7:],
            'RepoTags': [TAG], 'Layers': []}]).encode())
        member(saved, 'index.json', json.dumps(index).encode())
        for name, raw in blobs.items():
            member(saved, name, raw)
    return [config_desc['digest'], root['digest'], runtime['digest']]


@pytest.mark.parametrize('attestation,root_manifest', [(True, False), (False, False), (False, True)])
def test_oci_index_and_manifest_ids_prove_the_exact_runtime_image(tmp_path, attestation, root_manifest):
    path = tmp_path / 'oci.tar'
    ids = oci_archive(path, attestation=attestation, root_manifest=root_manifest)
    assert update.ui_archive_identities(path, SOURCE, ids[1], TAG) == sorted(set(ids))
    # A legacy Docker storage ID is the same config digest from this graph.
    assert update.ui_archive_identities(path, SOURCE, ids[0], TAG) == sorted(set(ids))
    with pytest.raises(ClientError):
        update.ui_archive_identities(path, SOURCE, 'sha256:' + 'b' * 64, TAG)


@pytest.mark.parametrize('damage', [
    'config-source', 'config-arch', 'config-rootfs', 'attestation-subject',
    'attestation-name', 'attestation-reference', 'second-runtime',
    'unrelated-architecture', 'index-tag', 'second-root', 'root-digest', 'root-size',
    'manifest-root-with-children',
])
def test_oci_graph_rejects_unrelated_or_tampered_content(tmp_path, damage):
    path = tmp_path / 'oci.tar'
    ids = oci_archive(path, damage)
    with pytest.raises(ClientError, match='only the selected image'):
        update.ui_archive_identities(path, SOURCE, ids[1], TAG)


def test_stage_accepts_only_ids_proved_by_this_oci_archive(tmp_path):
    path = tmp_path / 'oci.tar'
    ids = oci_archive(path)
    proved = update.ui_archive_identities(path, SOURCE, ids[1], TAG)
    artifact = dict(path=path, imageId=ids[1], imageIds=proved, tag=TAG,
                    sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    for engine_id in proved:
        node = Node(inspect=metadata(Id=engine_id))
        assert update.stage(node, '/private/run', path, SOURCE, ['ui'], ui_image=artifact) == {'ui': engine_id}
    with pytest.raises(ClientError, match='identity does not match'):
        update.stage(Node(inspect=metadata(Id='sha256:' + 'b' * 64)), '/private/run', path, SOURCE, ['ui'], ui_image=artifact)


@pytest.mark.parametrize('tampered', [False, True])
def test_classic_layers_are_bound_to_rootfs_diff_ids(tmp_path, tampered):
    path = tmp_path / 'classic.tar'
    layer = b'qa-only-layer-bytes'
    config = json.loads(CONFIG)
    config['rootfs']['diff_ids'] = ['sha256:' + hashlib.sha256(layer).hexdigest()]
    raw = json.dumps(config).encode()
    identity = 'sha256:' + hashlib.sha256(raw).hexdigest()
    with tarfile.open(path, 'w') as saved:
        member(saved, 'manifest.json', json.dumps([{'Config': 'config.json', 'RepoTags': [TAG], 'Layers': ['layer.tar']}]).encode())
        member(saved, 'config.json', raw)
        member(saved, 'layer.tar', b'tampered' if tampered else layer)
    if tampered:
        with pytest.raises(ClientError):
            update.ui_archive_identities(path, SOURCE, identity, TAG)
    else:
        assert update.ui_archive_identities(path, SOURCE, identity, TAG) == [identity]
