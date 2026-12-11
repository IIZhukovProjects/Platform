"""Adopt only the installer's API-only relay when its hub gains an API."""

import hashlib
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import stat


# Narrow legacy installer image proven independently before takeover.
# New installer images require a separately reviewed immutable binding.
TRUSTED_IMAGES = frozenset({'sha256:901e593c95dc85f5a729f5765516321366ef4ac401821431d408897e95287d0a'})


def configuration(address, upstreams):
    address = str(IPv4Address(address))
    upstreams = [str(IPv4Address(value)) for value in upstreams]
    assert upstreams and len(upstreams) == len(set(upstreams)) and address not in upstreams, 'Invalid private API relay endpoints'
    servers = ' '.join(f'server {value}:8000 max_fails=1 fail_timeout=5s;' for value in upstreams)
    return f"""
worker_processes 1;
events {{ worker_connections 1024; }}
http {{
    access_log off;
    upstream platform {{ {servers} }}
    server {{
        listen {address}:8000;
        location / {{
            proxy_pass http://platform;
            proxy_http_version 1.1;
            proxy_next_upstream error timeout http_502 http_503 http_504;
        }}
    }}
}}
""".encode()


def fingerprint(row):
    mounts = sorted(row['Mounts'], key=lambda item: item['Destination'])
    raw = json.dumps({'image': row['Image'], 'config': row['Config'], 'host': row['HostConfig'], 'mounts': mounts}, sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()


def discover(request, command, *, owner=0):
    """No mutation: unknown listeners or changed installer artifacts fail closed."""
    project = request['project']
    assert project.startswith('pd-') and re.fullmatch(r'[a-zA-Z0-9_-]+', project), 'Invalid installation project'
    name = project[3:] + '-mesh-api'
    identifiers = command(['docker', 'ps', '-aq', '--no-trunc', '--filter', 'name=^/' + name + '$']).decode().split()
    if not identifiers:
        return None
    assert len(identifiers) == 1, 'Ambiguous private API relay'
    row, = json.loads(command(['docker', 'inspect', identifiers[0]]))
    assert row['Id'] == identifiers[0] and re.fullmatch(r'[a-f0-9]{64}', row['Id']), 'Private API relay identity differs'
    assert row['Name'] == '/' + name, 'Private API relay name differs'
    assert row['Image'] in TRUSTED_IMAGES, 'Private API relay image is not a trusted installer image'
    image, = json.loads(command(['docker', 'image', 'inspect', row['Image']]))
    assert image['Id'] == row['Image'], 'Private API relay image differs'
    expected = image['Config']
    assert (row['Config'].get('Labels') or {}) == (expected.get('Labels') or {}), 'Private API relay labels differ from the trusted image'
    assert row['Config']['Cmd'] == ['nginx', '-c', '/mesh-api/nginx.conf', '-g', 'daemon off;'], 'Not an API-only relay process'
    for key in ('Entrypoint', 'Env', 'User', 'WorkingDir', 'StopSignal'):
        assert (row['Config'].get(key) or None) == (expected.get(key) or None), 'Private API relay process override'
    host = row['HostConfig']
    assert host['NetworkMode'] == 'host' and host['RestartPolicy'] == {'Name': 'unless-stopped', 'MaximumRetryCount': 0}, 'Private API relay runtime differs'
    assert not any(host.get(k) for k in ('Privileged', 'PidMode')) and host.get('IpcMode', 'private') == 'private', 'Private API relay namespace differs'
    assert not any(host.get(k) for k in ('CapAdd', 'Devices', 'VolumesFrom')), 'Private API relay has additional privileges'
    directory = Path(request['installationRoot']) / 'mesh-api'
    assert directory.resolve() == directory and directory.is_dir(), 'Private API relay directory differs'
    info = directory.stat()
    assert info.st_uid == owner and stat.S_IMODE(info.st_mode) == 0o700, 'Private API relay directory is not closed'
    assert len(row['Mounts']) == 1, 'Private API relay has extra mounts'
    mount, = row['Mounts']
    assert mount['Type'] == 'bind' and mount['Source'] == str(directory) and mount['Destination'] == '/mesh-api' and not mount['RW'], 'Private API relay bind differs'
    path = directory / 'nginx.conf'
    assert path.resolve() == path, 'Private API relay file traverses a symlink'
    info = path.stat()
    assert stat.S_ISREG(info.st_mode) and info.st_uid == owner and info.st_nlink == 1 and not info.st_mode & 0o022 and info.st_size <= 4096, 'Private API relay file is unsafe'
    raw = path.read_bytes()
    assert raw == configuration(request['target']['mesh'], [request['source']['mesh']]), 'Private API relay config is not the expected sole API upstream'
    state = row['State']
    assert not state.get('Paused') and not state.get('Restarting'), 'Private API relay is transitioning'
    if state['Running']:
        mounted = Path('/proc') / str(state['Pid']) / 'root/mesh-api/nginx.conf'
        actual = mounted.stat()
        assert (actual.st_dev, actual.st_ino) == (info.st_dev, info.st_ino) and mounted.read_bytes() == raw, 'Private API relay loaded file differs'
        listeners = command(['ss', '-H', '-ltnp', 'sport = :8000']).decode().splitlines()
        assert listeners, 'Private API relay has no listener'
        namespace = (Path('/proc') / str(state['Pid']) / 'ns/pid').stat().st_ino
        for line in listeners:
            fields = line.split()
            assert len(fields) >= 5 and fields[3] == request['target']['mesh'] + ':8000', 'Another listener occupies the API port'
            processes = re.findall(r'pid=([0-9]+)', line)
            assert processes and all((Path('/proc') / value / 'ns/pid').stat().st_ino == namespace for value in processes), 'API listener does not belong to the private relay'
        # Nginx keeps the parsed configuration in memory. Refuse a file changed
        # after process start rather than assuming it reloaded those bytes.
        from datetime import datetime
        started = datetime.fromisoformat(state['StartedAt'].replace('Z', '+00:00')).timestamp()
        assert max(info.st_mtime, info.st_ctime) <= started, 'Private API relay config changed after startup'
    return {'id': row['Id'], 'fingerprint': fingerprint(row), 'started': state['StartedAt'],
        'running': state['Running'], 'configurationHash': hashlib.sha256(raw).hexdigest()}


def checked(request, expected, command, *, owner=0):
    actual = discover(request, command, owner=owner)
    assert actual and {k: v for k, v in actual.items() if k != 'running'} == {k: v for k, v in expected.items() if k != 'running'}, 'Private API relay changed concurrently'
    return actual


def transition(request, expected, running, command, *, owner=0):
    actual = checked(request, expected, command, owner=owner)
    if actual['running'] != running:
        command(['docker', 'start', actual['id']] if running else ['docker', 'stop', '--time', '90', actual['id']], timeout=100)
        changed = discover(request, command, owner=owner)
        assert changed and changed['id'] == actual['id'] and changed['fingerprint'] == actual['fingerprint'] and changed['configurationHash'] == actual['configurationHash'] and changed['running'] == running, 'Private API relay transition differs'
        return changed
    return actual
