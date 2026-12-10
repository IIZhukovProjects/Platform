"""Remote image-only rollout. Shares the agent's lock/fence; preserves runtime data."""

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def write(path, value):
    raw = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True).encode()
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(raw); stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, path)


def command(argv, timeout=120):
    return subprocess.check_output(argv, stderr=subprocess.DEVNULL, timeout=timeout)


def code_volume(value):
    target = value.get('target', '') if isinstance(value, dict) else value.split(':')[1] if ':' in value else ''
    roots = ('/app/backend', '/app/agent', '/usr/share/nginx/html')
    if any(target == root or target.startswith(root + '/') for root in roots): return True
    prefix = '/usr/local/lib/python3.12/site-packages/'
    package = target[len(prefix):].split('/')[0] if target.startswith(prefix) else ''
    return package in ('agent', 'platform_backend', 'platform_vps_worker', 'platform_delivery_worker',
        'platform_projects_worker', 'platform_documentation_worker', 'platform_vpn_gateway',
        'platform_data_access_worker', 'platform_data_infra_worker')


def candidate(previous, images, source, remove_overrides=False):
    result = json.loads(json.dumps(previous))
    for role, image in images.items():
        spec = result['services'][role]
        overrides = [v for v in spec.get('volumes', []) if code_volume(v)]
        if overrides and not remove_overrides:
            raise ValueError('Selected service has source overrides; review --remove-source-overrides')
        spec['volumes'] = [v for v in spec.get('volumes', []) if not (remove_overrides and code_volume(v))]
        spec['image'] = image
        spec.setdefault('labels', {})['platform.source'] = source
    return result


def main():
    os.umask(0o077)
    root, mode = Path(sys.argv[1]), sys.argv[2]
    request = json.loads((root / 'request.json').read_text())
    live = Path(request['live'])
    project, selected = request['project'], request['images']
    unit = 'platform-cli-' + root.name + '-rollback'
    # State files are replaced atomically. Status must remain readable while an
    # apply/rollback owns the exclusive runtime lock.
    if mode == 'status':
        print((root / 'state.json').read_text() if (root / 'state.json').exists() else json.dumps({'state': 'prepared'}))
        return

    def rows():
        ids = command(['docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=' + project]).decode().split()
        values = json.loads(command(['docker', 'inspect', *ids])) if ids else []
        result = {v['Config']['Labels']['com.docker.compose.service']: v for v in values}
        assert len(result) == len(values), 'Ambiguous service placement'
        return result

    def protected(values):
        return {k: {'id': v['Id'], 'image': v['Image'], 'started': v['State']['StartedAt']}
                for k, v in values.items() if k not in selected}

    def signature(row, specification):
        actual = dict(v.split('=', 1) for v in row['Config']['Env'] if '=' in v)
        wanted = specification.get('environment', {})
        keys = wanted if isinstance(wanted, dict) else [v.split('=', 1)[0] for v in wanted]
        return digest(json.dumps({'environment': {k: actual.get(k) for k in keys},
            'cmd': row['Config']['Cmd'], 'entrypoint': row['Config']['Entrypoint'],
            'network': row['HostConfig']['NetworkMode'], 'ports': row['HostConfig'].get('PortBindings'),
            'memory': row['HostConfig']['Memory'], 'cpu': row['HostConfig']['NanoCpus'],
            'mounts': sorted([(m['Type'], m['Source'], m['Destination'], m['RW']) for m in row['Mounts']
                if not (request['removeOverrides'] and code_volume({'target': m['Destination']}))])}, sort_keys=True).encode())

    def verify(plan, new):
        current = rows()
        assert protected(current) == plan['protected'], 'Unselected service changed'
        assert all(v['State']['Running'] for v in current.values()), 'Service is not running'
        for role in selected:
            value = current[role]
            assert value['Image'] == plan['images'][role]['new' if new else 'old'], 'Wrong image'
            if new:
                assert value['Config']['Labels'].get('platform.source') == request['source'], 'Wrong source'
            assert signature(value, plan['before']['services'][role]) == plan['signatures'][role], 'Runtime settings changed'
        if 'api' in current:
            with urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=10) as response:
                assert response.status == 200
        index_hash = None
        if 'ui' in selected:
            with urllib.request.urlopen(request['uiUrl'] + '/', timeout=10) as response:
                assert response.status == 200; index_hash = digest(response.read())
        return {'containers': {role: current[role]['Id'] for role in selected}, 'indexHash': index_hash}

    def apply(plan, new):
        state = json.loads((root / 'state.json').read_text())
        assert int((live / 'fence').read_text()) in (plan['fence'], state['fence']), 'Superseded rollout'
        assert digest((live / 'compose.json').read_bytes()) in (plan['beforeHash'], plan['candidateHash']), 'Compose changed'
        assert protected(rows()) == plan['protected'], 'Unselected service changed'
        raw = (root / ('candidate.json' if new else 'previous.json')).read_bytes()
        assert digest(raw) == plan['candidateHash' if new else 'beforeHash'], 'Saved compose artifact changed'
        if new:
            current = rows()
            for role in selected:
                assert current[role]['Id'] == plan['oldContainers'][role], 'Selected service changed'
                command(['docker', 'kill', '--signal=TERM', current[role]['Id']])
            deadline = time.monotonic() + 90
            while any(json.loads(command(['docker', 'inspect', current[r]['Id']]))[0]['State']['Running'] for r in selected):
                assert time.monotonic() < deadline, 'Services did not drain; no forced kill'
                time.sleep(1)
        fence = (int((live / 'fence').read_text()) // 1_000_000 + 1) * 1_000_000 + 1
        write(live / 'fence', str(fence).encode()); write(root / 'state.json', {**state, 'fence': fence})
        write(live / 'compose.json', raw)
        marker = live / 'bundle.hash'
        if marker.exists():
            assert not marker.is_symlink(); marker.unlink()
        with (root / 'compose.log').open('ab') as log:
            p = subprocess.run(['docker', 'compose', '--project-name', project, '--file', str(live / 'compose.json'),
                'up', '--detach', '--no-deps', '--no-build', '--pull', 'never', *selected],
                stdout=log, stderr=subprocess.STDOUT, timeout=180)
        assert p.returncode == 0, 'Compose failed; inspect private rollout log'
        deadline = time.monotonic() + 90
        while True:
            try:
                result = verify(plan, new); break
            except Exception:
                if time.monotonic() > deadline: raise
                time.sleep(2)
        value = {'state': 'applied' if new else 'rolled-back', 'fence': fence, **result}
        write(root / 'state.json', value)
        return value

    with (live / 'lock').open('rb') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if mode == 'prepare':
            assert not (root / 'plan.json').exists(), 'Already prepared'
            raw = (live / 'compose.json').read_bytes(); before = json.loads(raw); current = rows()
            assert set(before['services']) == set(current) and set(selected) <= set(current), 'Service placement changed'
            assert all(v['State']['Running'] for v in current.values()), 'Existing service is not running'
            images = {}
            for role, tag in selected.items():
                image = json.loads(command(['docker', 'image', 'inspect', tag]))[0]
                assert image['Config']['Labels'].get('platform.source') == request['source']
                images[role] = {'old': current[role]['Image'], 'new': image['Id']}
            value = candidate(before, selected, request['source'], request['removeOverrides'])
            write(root / 'previous.json', raw); write(root / 'candidate.json', value)
            plan = {'before': before, 'beforeHash': digest(raw), 'candidateHash': digest((root / 'candidate.json').read_bytes()),
                'requestHash': digest((root / 'request.json').read_bytes()),
                'images': images, 'protected': protected(current), 'fence': int((live / 'fence').read_text()),
                'oldContainers': {r: current[r]['Id'] for r in selected},
                'signatures': {r: signature(current[r], before['services'][r]) for r in selected}}
            write(root / 'plan.json', plan)
            print(json.dumps({'state': 'prepared', 'source': request['source'], 'roles': list(selected),
                              'protectedRoles': len(plan['protected']), 'images': images}))
            return
        plan = json.loads((root / 'plan.json').read_text())
        assert digest((root / 'request.json').read_bytes()) == plan['requestHash'], 'Rollout request changed'
        if mode == 'apply':
            assert not (root / 'state.json').exists(), 'Rollout was already started'
            assert digest((live / 'compose.json').read_bytes()) == plan['beforeHash']
            assert int((live / 'fence').read_text()) == plan['fence']
            assert protected(rows()) == plan['protected'], 'Unselected service changed'
            command(['systemd-run', '--unit', unit, '--on-active=15m', '/usr/bin/python3', __file__, str(root), 'rollback'])
            write(root / 'state.json', {'state': 'applying', 'fence': plan['fence']})
            try: result = apply(plan, True)
            except BaseException:
                apply(plan, False)
                raise
        elif mode == 'confirm':
            state = json.loads((root / 'state.json').read_text()); assert state['state'] == 'applied'
            result = verify(plan, True); assert result['containers'] == state['containers']
            result = {**state, 'state': 'committed'}; write(root / 'state.json', result)
            command(['systemctl', 'stop', unit + '.timer'])
        elif mode == 'rollback':
            state = json.loads((root / 'state.json').read_text())
            if state['state'] in ('committed', 'rolled-back'): return
            result = apply(plan, False)
        elif mode == 'status':
            result = json.loads((root / 'state.json').read_text()) if (root / 'state.json').exists() else {'state': 'prepared'}
        else: raise ValueError('Unknown rollout action')
        print(json.dumps(result))


if __name__ == '__main__':
    main()
