"""A hub API replaces only its installer-owned, API-only private relay."""

from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from platform_cli import instance_mesh_relay as relay


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    root = tmp_path / 'fleet'; directory = root / 'mesh-api'; directory.mkdir(parents=True, mode=0o700)
    request = {'project': 'pd-ctl-test', 'installationRoot': str(root),
        'source': {'mesh': '10.77.0.5'}, 'target': {'mesh': '10.77.0.1'}}
    config = directory / 'nginx.conf'; config.write_bytes(relay.configuration('10.77.0.1', ['10.77.0.5'])); config.chmod(0o644)
    image = {'Id': next(iter(relay.TRUSTED_IMAGES)), 'Config': {'Env': ['PATH=/bin'], 'Entrypoint': ['/docker-entrypoint.sh']}}
    row = {'Id': 'b' * 64, 'Name': '/ctl-test-mesh-api', 'Image': image['Id'],
        'Config': {**deepcopy(image['Config']), 'Cmd': ['nginx', '-c', '/mesh-api/nginx.conf', '-g', 'daemon off;'], 'Labels': {}},
        'HostConfig': {'NetworkMode': 'host', 'RestartPolicy': {'Name': 'unless-stopped', 'MaximumRetryCount': 0}},
        'Mounts': [{'Type': 'bind', 'Source': str(directory), 'Destination': '/mesh-api', 'RW': False}],
        'State': {'Running': False, 'StartedAt': '2026-01-01T00:00:00Z', 'Pid': 12}}
    def command(args, **kwargs):
        if args[:3] == ['docker', 'ps', '-aq']: return (row['Id'] + '\n').encode()
        if args[:3] == ['docker', 'image', 'inspect']: return json.dumps([image]).encode()
        if args[:2] == ['docker', 'inspect']: return json.dumps([row]).encode()
        raise AssertionError(args)
    return SimpleNamespace(request=request, row=row, image=image, config=config, command=command, owner=os.geteuid())


def test_exact_legacy_template_has_no_self_loop_or_extra_listeners(fixture):
    proof = relay.discover(fixture.request, fixture.command, owner=fixture.owner)
    assert proof['id'] == fixture.row['Id'] and not proof['running']
    with pytest.raises(AssertionError, match='Invalid private'):
        relay.configuration('10.77.0.1', ['10.77.0.1'])


@pytest.mark.parametrize('damage', ['name', 'extra-mount', 'writable', 'env', 'cmd', 'privileged', 'sql-listener', 'wrong-upstream', 'labels', 'symlink'])
def test_foreign_or_modified_relay_is_never_adopted(fixture, damage):
    row = fixture.row
    if damage == 'name': row['Name'] = '/foreign'
    elif damage == 'extra-mount': row['Mounts'].append({'Destination': '/state'})
    elif damage == 'writable': row['Mounts'][0]['RW'] = True
    elif damage == 'env': row['Config']['Env'].append('INJECT=1')
    elif damage == 'cmd': row['Config']['Cmd'] = ['sh', '-c', 'nginx']
    elif damage == 'privileged': row['HostConfig']['Privileged'] = True
    elif damage == 'sql-listener': fixture.config.write_bytes(fixture.config.read_bytes() + b'\nstream { server { listen 28000; } }\n')
    elif damage == 'wrong-upstream': fixture.config.write_bytes(relay.configuration('10.77.0.1', ['10.77.0.4']))
    elif damage == 'labels': row['Config']['Labels'] = {'owner': 'other'}
    elif damage == 'symlink':
        moved = fixture.config.with_suffix('.other'); fixture.config.rename(moved); fixture.config.symlink_to(moved)
    with pytest.raises(AssertionError): relay.discover(fixture.request, fixture.command, owner=fixture.owner)


def test_replaced_container_or_image_blocks_transition_before_stop(fixture):
    proof = relay.discover(fixture.request, fixture.command, owner=fixture.owner)
    fixture.row['Image'] = 'sha256:' + 'c' * 64
    fixture.image['Id'] = fixture.row['Image']
    with pytest.raises(AssertionError, match='trusted installer image'):
        relay.transition(fixture.request, proof, True, fixture.command, owner=fixture.owner)


def test_fresh_installation_with_hub_api_does_not_create_self_forwarding_proxy():
    from platform_cli.installation_edge import configure_mesh_api
    installation = SimpleNamespace(hub=object(), root='/opt/fleet', topology=SimpleNamespace(hub='node1', replicas=['node1']))
    configure_mesh_api(installation, {'node1': {'mesh': '10.77.0.1'}})
