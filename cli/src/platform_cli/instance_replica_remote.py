"""Private host journal for one API/UI placement change; never changes workers."""

import base64
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
from ipaddress import IPv4Address, IPv4Network
from urllib.parse import unquote, urlsplit
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import urllib.error

import instance_remote as common
import instance_host_observer as host_observer
import instance_mesh_relay as mesh_relay

ROLES = ('api', 'ui')
FILES = frozenset(('PLATFORM_CACHE_CREDENTIALS_FILE', 'PLATFORM_SECRET_KEYRING_FILE',
    'PLATFORM_GITHUB_PRIVATE_KEY_FILE', 'PLATFORM_DOCUMENTATION_S3_CREDENTIALS_FILE'))
IDENTITIES = frozenset(('PLATFORM_VPS_ID', 'PLATFORM_HOST_ID', 'PLATFORM_NODE_ID', 'PLATFORM_REPLICA_ID'))
IMMUTABLE = re.compile(r'sha256:[a-f0-9]{64}')


def fingerprint(row):
    config, host = row['Config'], row['HostConfig']
    return common.digest(json.dumps({
        'image': row['Image'], 'environment': sorted(config['Env']),
        'labels': {k: v for k, v in (config.get('Labels') or {}).items() if not k.startswith('com.docker.compose.')},
        'process': {k: config.get(k) for k in ('Cmd', 'Entrypoint', 'User', 'WorkingDir', 'StopSignal')},
        'runtime': {k: v for k, v in host.items() if k not in ('ContainerIDFile',)},
        'mounts': sorted((m['Type'], m['Source'], m['Destination'], m['RW']) for m in row['Mounts']),
    }, sort_keys=True).encode())


def state_mount(row):
    mounts = [m for m in row['Mounts'] if m['Destination'] == '/state']
    assert len(mounts) == 1 and mounts[0]['Type'] == 'bind' and mounts[0]['RW'], 'Expected one writable state bind'
    path = Path(mounts[0]['Source'])
    assert path.is_absolute() and path.resolve() == path, 'Expected canonical state directory'
    return path


def rebase_environment(values, source, target):
    result = dict(values)
    for key in IDENTITIES:
        if key in result:
            assert result[key] == source['id'], 'Unexpected replica identity'
            result[key] = target['id']
    if 'OTEL_RESOURCE_ATTRIBUTES' in result:
        attributes = []
        for item in result['OTEL_RESOURCE_ATTRIBUTES'].split(','):
            key, separator, value = item.partition('=')
            assert separator, 'Ambiguous telemetry identity'
            if key in ('platform.vps.id', 'host.id', 'service.instance.id'):
                assert value in (source['id'], source['mesh']), 'Unexpected telemetry identity'
                value = target['id'] if value == source['id'] else target['mesh']
            attributes.append(key + '=' + value)
        result['OTEL_RESOURCE_ATTRIBUTES'] = ','.join(attributes)
    return result


def copy_files(environment, directory):
    """Export only explicit settings-file references; no directories or DB files."""
    result = {}
    for key in FILES:
        value = environment.get(key)
        if not value:
            continue
        relative = Path(value).relative_to('/state')
        assert relative.parts and '..' not in relative.parts and len(relative.parts) <= 4, 'Invalid state file reference'
        path = directory / relative
        assert path.resolve() == path, 'Referenced files must not traverse symlinks'
        raw, mode = common.closed_file(path, 1024 * 1024)
        result[str(relative)] = {'data': base64.b64encode(raw).decode(), 'hash': common.digest(raw), 'mode': mode}
    assert environment.get('PLATFORM_CACHE_ENABLED', 'false') != 'true' or environment.get('PLATFORM_CACHE_CREDENTIALS_FILE'), 'Enabled cache requires its credential file'
    return result


def rows(project):
    ids = common.command(['docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=' + project]).decode().split()
    values = json.loads(common.command(['docker', 'inspect', *ids])) if ids else []
    result = {v['Config']['Labels']['com.docker.compose.service']: v for v in values}
    assert len(result) == len(values), 'Ambiguous service placement'
    return result


def snapshot(current):
    return {role: {'id': value['Id'], 'started': value['State']['StartedAt'], 'running': value['State']['Running'],
        'fingerprint': fingerprint(value)} for role, value in current.items()}


def probe(row, url):
    proof = json.loads(common.command(['docker', 'exec', '-i', row['Id'], 'python', '-c', common._DATABASE_PROBE],
        timeout=30, stdin=json.dumps({'canonicalDatabaseUrl': url}).encode()))
    assert set(proof) == {'database', 'systemId'} and proof['database'] == 'platform' and proof['systemId'].isdigit(), 'Invalid control database proof'
    return proof


def port(spec):
    bindings = spec.get('ports', [])
    assert len(bindings) == 1, 'Expected one UI port'
    value = bindings[0]
    if isinstance(value, str):
        address, number, container = value.split(':')
        assert container == '80'
        return address, int(number)
    assert set(value) <= {'host_ip', 'published', 'target', 'protocol'} and value['target'] == 80 and value.get('protocol', 'tcp') == 'tcp'
    return value['host_ip'], int(value['published'])


def ui_baseline(spec, row, image):
    assert set(spec) <= {'image', 'environment', 'labels', 'ports', 'restart', 'init', 'mem_limit', 'cpus', 'security_opt', 'volumes'}, 'Unsupported UI service'
    assert not spec.get('volumes') and not row['Mounts'], 'UI overlays require separate review'
    config, host = row['Config'], row['HostConfig']
    expected_env = dict(v.split('=', 1) for v in image.get('Env', [])); expected_env.update(common.environment(spec))
    assert dict(v.split('=', 1) for v in config['Env']) == expected_env, 'UI environment differs'
    labels = dict(image.get('Labels') or {}); labels.update(spec.get('labels', {}))
    assert {k: v for k, v in config['Labels'].items() if not k.startswith('com.docker.compose.')} == labels, 'UI labels differ'
    for field in ('Cmd', 'Entrypoint', 'User', 'WorkingDir', 'StopSignal'):
        assert (config.get(field) or None) == (image.get(field) or None), 'UI process differs'
    address, number = port(spec)
    assert host['PortBindings'] == {'80/tcp': [{'HostIp': address, 'HostPort': str(number)}]}, 'UI port differs'
    assert host.get('Memory', 0) == spec.get('mem_limit', 0) and host.get('NanoCpus', 0) == int(float(spec.get('cpus', 0)) * 1000000000), 'UI limits differ'
    assert bool(host.get('Init')) == bool(spec.get('init')), 'UI init differs'
    assert host.get('RestartPolicy') == {'Name': spec.get('restart', 'no'), 'MaximumRetryCount': 0}, 'UI restart differs'
    assert not any(host.get(k) for k in ('Privileged', 'ReadonlyRootfs', 'CapAdd', 'CapDrop', 'Devices', 'Tmpfs', 'GroupAdd', 'ExtraHosts', 'Dns', 'SecurityOpt')), 'Unsupported UI runtime'


def validate_selected(compose, current):
    for role in ROLES:
        spec, row = compose['services'][role], current[role]
        assert row['Image'] == spec['image'] and row['State']['Running'], 'Replica image or running state differs'
        image, = json.loads(common.command(['docker', 'image', 'inspect', spec['image']]))
        (common.configuration_baseline if role == 'api' else ui_baseline)(spec, row, image['Config'])


def same_selected(observed, expected):
    return {r: {k: v for k, v in value.items() if k != 'running'} for r, value in observed.items()} == {r: {k: v for k, v in value.items() if k != 'running'} for r, value in expected.items()}


def memory_available():
    return next(int(line.split()[1]) * 1024 for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:'))


def busy_cpu(seconds=10):
    assert seconds >= 10
    def counters():
        parts = next(line.split()[1:] for line in Path('/proc/stat').read_text().splitlines() if line.startswith('cpu '))
        values = list(map(int, parts))
        return sum(values[:8]), values[3] + values[4]
    start, idle = counters(); time.sleep(seconds); end, final_idle = counters()
    assert end > start, 'CPU observation window is invalid'
    return 1 - (final_idle - idle) / (end - start)


def disk_check(root, required):
    assert type(required) is int and required >= 2 * 1024**3, 'Invalid disk reservation'
    docker = Path(common.command(['docker', 'info', '--format', '{{.DockerRootDir}}']).decode().strip())
    assert docker.is_absolute(), 'Docker data root is ambiguous'
    assert shutil.disk_usage(root).free >= required and shutil.disk_usage(docker).free >= required, 'Insufficient image staging/layer disk and 2 GiB operational reserve'


def unmounted(paths, *, expected=None):
    identifiers = common.command(['docker', 'ps', '-aq', '--no-trunc']).decode().split()
    containers = json.loads(common.command(['docker', 'inspect', *identifiers])) if identifiers else []
    observers = {}
    for row in containers:
        for mount in row['Mounts']:
            source = Path(mount['Source'])
            if any(source == path or source in path.parents or path in source.parents for path in paths):
                # Only the exact pinned collector's root view is harmless.
                # Every direct credential/state bind remains a hard conflict.
                assert source == Path('/') and mount.get('Destination') == '/hostfs', 'Another container mounts retired configuration'
                observers[row['Id']] = host_observer.proof(row, paths, common.command, owner=common._ROOT_UID)
    assert expected is None or observers == expected, 'Host observer changed since preparation'
    return observers


def file_plan(capsule, request, *, retired, observers):
    directory = Path(request['installationRoot']) / 'state'
    canonical = rebase_environment(capsule['canonical'], request['source'], request['target'])
    desired = {str(directory / relative): {'data': item['data'], 'hash': item['hash'], 'mode': item['mode']} for relative, item in capsule['files'].items()}
    raw = ''.join(key + '=' + value + '\n' for key, value in canonical.items()).encode()
    desired[request['installationRoot'] + '/config.env'] = {'data': base64.b64encode(raw).decode(), 'hash': common.digest(raw), 'mode': 0o600}
    replace = request.get('replaceRetiredConfiguration', False)
    assert not replace or retired, 'Only a fully retired runtime may replace configuration'
    if replace:
        observers.update(unmounted([directory, Path(request['installationRoot']) / 'config.env']))
    result = {}
    for name, item in desired.items():
        path = Path(name)
        assert path.resolve() == path, 'Configuration path traverses a symlink'
        before, mode = common.closed_file(path) if path.exists() else (None, None)
        data = base64.b64decode(item['data'], validate=True)
        assert common.digest(data) == item['hash'], 'Credential manifest changed'
        assert before is None or before == data or replace, 'Existing target configuration differs; explicit retired replacement is required'
        result[name] = {'before': base64.b64encode(before).decode() if before is not None else None,
            'beforeHash': common.digest(before) if before is not None else None, 'beforeMode': mode, 'candidate': item}
    return result


def write_files(plan, request, *, new):
    def check_observers():
        if plan.get('retired') and request.get('replaceRetiredConfiguration'):
            unmounted([Path(request['installationRoot']) / 'state', Path(request['installationRoot']) / 'config.env'], expected=plan.get('observers', {}))
    check_observers()
    for name, item in plan.get('files', {}).items():
        path = Path(name)
        assert path.resolve() == path, 'Configuration path changed'
        actual = common.closed_file(path)[0] if path.exists() else None
        actual_hash = common.digest(actual) if actual is not None else None
        assert actual_hash in (item['beforeHash'], item['candidate']['hash']), 'Configuration changed outside this placement'
        desired = item['candidate']['data'] if new else item['before']
        check_observers()  # Recheck after file CAS, immediately before each write.
        if desired is None:
            if path.exists(): path.unlink()
        else:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            common.write(path, base64.b64decode(desired, validate=True))
            path.chmod(item['candidate']['mode'] if new else item['beforeMode'])
    check_observers()


def validate_files(capsule, directory):
    for relative, item in capsule['files'].items():
        target = directory / relative
        assert not Path(relative).is_absolute() and '..' not in Path(relative).parts and target.resolve() == target and directory in target.parents, 'Invalid credential destination'
        raw = base64.b64decode(item['data'], validate=True)
        assert common.digest(raw) == item['hash'] and item['mode'] in (0o400, 0o600), 'Invalid credential manifest'
        if target.exists():
            assert common.closed_file(target)[0] == raw, 'Target credentials differ'


def database_template(raw):
    """Keep every non-endpoint byte; accept explicit bounded libpq host lists."""
    assert isinstance(raw, str) and not any(c.isspace() for c in raw), 'Ambiguous database URL'
    parsed = urlsplit(raw)
    assert parsed.scheme in ('postgresql', 'postgresql+psycopg') and not parsed.fragment, 'Unsupported database URL'
    fields, tokens = {}, parsed.query.split('&') if parsed.query else []
    for index, token in enumerate(tokens):
        key, separator, value = token.partition('=')
        decoded = unquote(key)
        assert decoded not in ('hostaddr', 'service', 'servicefile'), 'Database endpoint overrides are unsupported'
        if decoded in ('host', 'port'):
            assert key == decoded and separator and decoded not in fields, 'Ambiguous database endpoint'
            fields[decoded] = (index, unquote(value))
    if not fields:
        return common.database_endpoint(raw)[0]
    assert set(fields) == {'host', 'port'}, 'Database host and port must both be explicit'
    addresses, ports = fields['host'][1].split(','), fields['port'][1].split(',')
    assert 1 <= len(addresses) <= 3 and len(set(addresses)) == len(addresses), 'Invalid database host list'
    for value in addresses:
        address = IPv4Address(value)
        assert str(address) == value and any(address in IPv4Network(n) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')), 'Database endpoints must be explicit private IPv4 addresses'
    assert len(ports) in (1, len(addresses)) and all(value.isdigit() and 1 <= int(value) <= 65535 for value in ports), 'Invalid database port list'
    template = list(tokens)
    for key in ('host', 'port'):
        template[fields[key][0]] = key + '={' + key + '}'
    return raw.partition('?')[0] + '?' + '&'.join(template)


def capture(request, live, current):
    assert set(ROLES) <= set(current), 'Source needs API and UI'
    compose = json.loads((live / 'compose.json').read_bytes())
    exported, sizes = {}, {}
    for role in ROLES:
        row, spec = current[role], compose['services'][role]
        assert row['State']['Running'] and not row['State'].get('Paused') and not row['State'].get('Restarting'), 'Source is not healthy'
        assert IMMUTABLE.fullmatch(row['Image']), 'Expected immutable image ID'
        image, = json.loads(common.command(['docker', 'image', 'inspect', row['Image']]))
        assert image['Id'] == row['Image']
        assert type(image['Size']) is int and image['Size'] > 0, 'Invalid immutable image size'
        sizes[row['Image']] = image['Size']
        if role == 'api':
            common.configuration_baseline(spec, row, image['Config'])
            assert len(row['Mounts']) == 1 and state_mount(row) == Path(request['installationRoot']) / 'state', 'Source overlays require separate review'
        else:
            ui_baseline(spec, row, image['Config'])
            assert port(spec)[0] == request['source']['mesh'], 'UI must bind its source mesh'
        value = deepcopy(spec)
        value['image'] = row['Image']
        value['environment'] = dict(v.split('=', 1) for v in row['Config']['Env'])
        exported[role] = value
    environment = exported['api']['environment']
    assert environment.get('PLATFORM_STATE_DIR') == '/state' and environment.get('DATABASE_URL', '').startswith('postgresql'), 'A shared PostgreSQL state is required'
    assert all(environment.get(key) for key in ('PLATFORM_ENCRYPTION_KEY', 'PLATFORM_CONTROL_TOKEN')), 'Explicit shared keys are required'
    canonical_raw, _ = common.closed_file(Path(request['installationRoot']) / 'config.env')
    canonical = common.configuration_values(canonical_raw)
    assert all(key == 'DATABASE_URL' or key.startswith('PLATFORM_') for key in canonical), 'Unsupported canonical configuration keys'
    assert all(environment.get(key) == value for key, value in canonical.items() if key != 'DATABASE_URL'), 'Source canonical configuration differs from running API'
    assert all(canonical.get(key) for key in ('DATABASE_URL', 'PLATFORM_ENCRYPTION_KEY', 'PLATFORM_CONTROL_TOKEN')), 'Incomplete canonical configuration'
    assert database_template(environment['DATABASE_URL']) == database_template(canonical['DATABASE_URL']), 'Database credentials or non-endpoint options differ'
    database = probe(current['api'], canonical['DATABASE_URL'])
    # The source snapshot still describes the actual running container. The new
    # replica uses the independently verified canonical endpoint, never a proxy
    # merely because an older replica has not yet been reconfigured.
    environment['DATABASE_URL'] = canonical['DATABASE_URL']
    with urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=10) as response:
        assert response.status == 200, 'Source API is not ready'
    return {'services': exported, 'files': copy_files(environment, state_mount(current['api'])), 'canonical': canonical,
        'canonicalHash': common.digest(canonical_raw), 'imageSizes': sizes,
        'source': snapshot({r: current[r] for r in ROLES}), 'composeHash': common.digest((live / 'compose.json').read_bytes()),
        'fence': int((live / 'fence').read_text()), 'database': database}


def restore_ingress(root, request):
    """Restore only the saved traffic CAS through the still-healthy source API."""
    if not (root / 'ingress.json').exists():
        return
    raw, _ = common.closed_file(root / 'ingress.json')
    change = json.loads(raw)
    assert re.fullmatch(r'[a-zA-Z0-9_-]+', change['id']), 'Invalid ingress pool'
    capsule = json.loads((root / 'capsule.json').read_bytes())
    token = capsule['services']['api']['environment']['PLATFORM_CONTROL_TOKEN']
    def api(method, path, body=None):
        call = urllib.request.Request('http://' + request['source']['mesh'] + ':8000/api/v1' + path,
            data=json.dumps(body).encode() if body is not None else None, method=method,
            headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
                'Idempotency-Key': 'replica-rollback-' + root.name})
        with urllib.request.urlopen(call, timeout=30) as response:
            return json.load(response)
    path = '/traffic/pools/' + change['id']
    current = api('GET', path)
    assert current['spec'] in (change['before'], change['after']), 'Ingress changed concurrently; keep runtime'
    if current['spec'] != change['before']:
        api('PUT', path, {'revision': current['revision'], 'spec': change['before']})
    for deployment in api('GET', path + '/deployments'):
        deadline = time.monotonic() + 180
        while True:
            operation = deployment['operationId']
            value = api('GET', '/operations/' + operation)['entities']['operations'][operation]
            assert value['status'] not in ('failed', 'cancelled', 'needs_attention', 'outcome-unknown'), 'Ingress rollback requires attention'
            if value['status'] == 'succeeded':
                break
            assert time.monotonic() < deadline, 'Ingress rollback not acknowledged; keep runtime'
            time.sleep(2)


def candidate(before, capsule, request):
    result = deepcopy(before)
    if request.get('adoptRetiredRuntime'):
        assert request['action'] == 'add', 'Retired adoption only supports adding a replica'
        result['services'] = {}
    if request['action'] == 'remove':
        assert set(ROLES) <= set(before['services']), 'Target replica is absent'
        for role in ROLES:
            del result['services'][role]
        return result
    assert not set(ROLES) & set(result['services']), 'Target replica already exists'
    source, target = request['source'], request['target']
    for role in ROLES:
        spec = deepcopy(capsule['services'][role])
        spec['environment'] = rebase_environment(spec['environment'], source, target)
        spec['labels'] = {key: target['id'] if value == source['id'] else value for key, value in spec.get('labels', {}).items()}
        if role == 'api':
            spec['volumes'] = [request['installationRoot'] + '/state:/state']
        else:
            _, number = port(spec)
            spec['ports'] = [target['mesh'] + ':' + str(number) + ':80']
            assert spec['environment'].get('PLATFORM_API_UPSTREAM') == source['mesh'] + ':8000', 'Unexpected UI upstream'
            spec['environment']['PLATFORM_API_UPSTREAM'] = target['mesh'] + ':8000'
        result['services'][role] = spec
    return result


def main():
    os.umask(0o077)
    root, mode = Path(sys.argv[1]), sys.argv[2]
    request = json.loads((root / 'request.json').read_text())
    live, project = Path(request['live']), request['project']
    if mode == 'status':
        print((root / 'state.json').read_text() if (root / 'state.json').exists() else '{"state":"prepared"}')
        return
    with (live / 'lock').open('rb') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = rows(project)
        if mode == 'disk-check':
            assert len(sys.argv) == 4
            disk_check(root, int(sys.argv[3])); print('{"state":"verified"}'); return
        if mode == 'capture':
            value = capture(request, live, current)
            common.write(root / 'export.json', value)
            print(json.dumps({'exportHash': common.digest((root / 'export.json').read_bytes())}))
            return
        if mode == 'check-source':
            value = json.loads((root / 'export.json').read_bytes())
            assert value['source'] == snapshot({r: current[r] for r in ROLES}), 'Source runtime changed'
            assert value['composeHash'] == common.digest((live / 'compose.json').read_bytes()) and value['fence'] == int((live / 'fence').read_text()), 'Source placement changed'
            assert value['files'] == copy_files(value['services']['api']['environment'], state_mount(current['api'])), 'Source credentials changed'
            assert value['canonicalHash'] == common.digest(common.closed_file(Path(request['installationRoot']) / 'config.env')[0]), 'Source canonical configuration changed'
            assert value['database'] == probe(current['api'], value['services']['api']['environment']['DATABASE_URL']), 'Source database changed'
            print('{"state":"verified"}')
            return
        if mode in ('prepare', 'preflight'):
            assert request['action'] in ('add', 'remove') and not (root / 'plan.json').exists()
            original = (live / 'compose.json').read_bytes()
            before = json.loads(original)
            retired = request.get('adoptRetiredRuntime', False)
            assert not request.get('replaceRetiredConfiguration') or retired, 'Retired replacement requires explicit adoption'
            assert (not current if retired else set(current) == set(before['services'])), 'Runtime placement differs; retired adoption requires every project container to be absent'
            capsule = json.loads((root / 'capsule.json').read_bytes())
            assert common.digest((root / 'capsule.json').read_bytes()) == request['capsuleHash'], 'Source capsule changed'
            value = candidate(before, capsule, request)
            relay = mesh_relay.discover(request, common.command, owner=common._ROOT_UID)
            if relay:
                assert relay['running'] == (request['action'] == 'add'), 'Private API relay conflicts with existing replica'
            elif request.get('targetIsHub') and request['action'] == 'remove':
                raise AssertionError('Hub replica removal requires a retained private API relay')
            observers = {}
            configuration = file_plan(capsule, request, retired=retired, observers=observers) if request['action'] == 'add' else {}
            if request['action'] == 'add':
                # Admission reservations never silently change the source's
                # actual CPU/memory limits or other runtime configuration.
                total = sum(max(request[role + 'Memory'], value['services'][role].get('mem_limit', 0)) for role in ROLES)
                available = memory_available()
                assert available >= total * 1.2, 'Insufficient free memory for replica admission'
                reserved = sum(v['HostConfig'].get('NanoCpus', 0) for v in current.values()) / 1000000000
                extra_cpu = sum(max(request[role + 'Cpu'], float(value['services'][role].get('cpus', 0))) for role in ROLES)
                assert max(reserved, busy_cpu() * os.cpu_count()) + extra_cpu <= 0.6 * os.cpu_count(), 'CPU admission would exceed 60 percent of observed host capacity'
                for number in (8000, port(value['services']['ui'])[1]):
                    occupied = common.command(['ss', '-H', '-ltn', 'sport = :' + str(number)]).strip()
                    assert not occupied or (number == 8000 and relay and relay['running']), 'Replica port is occupied'
                missing = []
                for image_id in dict.fromkeys(value['services'][role]['image'] for role in ROLES):
                    try:
                        image, = json.loads(common.command(['docker', 'image', 'inspect', image_id]))
                    except subprocess.CalledProcessError:
                        missing.append(image_id)
                    else:
                        assert image['Id'] == image_id, 'Image transfer differs'
                if mode == 'preflight':
                    assert all(type(capsule['imageSizes'].get(image)) is int and capsule['imageSizes'][image] > 0 for image in missing), 'Missing exact image sizes'
                    required = 3 * sum(capsule['imageSizes'][image] for image in missing) + 2 * 1024**3
                    disk_check(root, required)
                    print(json.dumps({'missingImages': missing, 'requiredDisk': required})); return
                assert not missing, 'Required immutable images are absent'
            else:
                assert all(current[r]['State']['Running'] for r in ROLES), 'Target replica is not running'
                assert current['api']['Config']['Env'] and dict(v.split('=', 1) for v in current['api']['Config']['Env']).get('PLATFORM_ENCRYPTION_KEY') == capsule['services']['api']['environment']['PLATFORM_ENCRYPTION_KEY'], 'Target belongs to another installation'
                retained = deepcopy(before)
                for role in ROLES:
                    retained['services'][role]['image'] = current[role]['Image']
                validate_selected(retained, current)
                before = retained
            common.write(root / 'original.json', original)
            common.write(root / 'previous.json', original if retired else before)
            common.write(root / 'candidate.json', value)
            plan = {'beforeHash': common.digest(original), 'previousHash': common.digest((root / 'previous.json').read_bytes()),
                'candidateHash': common.digest((root / 'candidate.json').read_bytes()), 'fence': int((live / 'fence').read_text()),
                'requestHash': common.digest((root / 'request.json').read_bytes()), 'capsuleHash': request['capsuleHash'],
                'protected': snapshot({r: v for r, v in current.items() if r not in ROLES}),
                'selected': snapshot({r: v for r, v in current.items() if r in ROLES}), 'relay': relay, 'retired': retired, 'files': configuration, 'observers': observers}
            common.write(root / 'plan.json', plan)
            print('{"state":"prepared"}')
            return
        plan = json.loads((root / 'plan.json').read_bytes())
        assert common.digest((root / 'request.json').read_bytes()) == plan['requestHash'], 'Request changed'
        assert common.digest((root / 'capsule.json').read_bytes()) == plan['capsuleHash'], 'Source capsule changed'
        assert snapshot({r: v for r, v in current.items() if r not in ROLES}) == plan['protected'], 'Unselected service changed'
        state = json.loads((root / 'state.json').read_text()) if (root / 'state.json').exists() else None
        assert int((live / 'fence').read_text()) == (state or plan)['fence'], 'Superseded placement'
        timer = 'platform-cli-' + root.name + '-rollback'

        def verify(new):
            observed = rows(project)
            assert snapshot({r: v for r, v in observed.items() if r not in ROLES}) == plan['protected'], 'Unselected service changed'
            present = (request['action'] == 'add') == new and not (plan.get('retired') and not new)
            for name, item in plan.get('files', {}).items():
                path = Path(name)
                expected = item['candidate']['hash'] if new else item['beforeHash']
                actual = common.digest(common.closed_file(path)[0]) if path.exists() else None
                assert actual == expected, 'Canonical configuration or credential file differs'
            if plan.get('relay'):
                relay = mesh_relay.checked(request, state.get('relay', plan['relay']), common.command, owner=common._ROOT_UID)
                assert relay['running'] != present, 'Private API relay and API placement disagree'
            if present:
                assert set(ROLES) <= set(observed), 'Replica did not start'
                assert same_selected(snapshot({r: observed[r] for r in ROLES}), state['owned']), 'Replica ownership changed'
                assert all(observed[r]['State']['Running'] for r in ROLES), 'Replica stopped'
                validate_selected(json.loads((root / ('candidate.json' if new else 'previous.json')).read_bytes()), observed)
                url = json.loads((root / 'capsule.json').read_bytes())['services']['api']['environment']['DATABASE_URL']
                assert probe(observed['api'], url) == json.loads((root / 'capsule.json').read_bytes())['database'], 'Replica database differs'
                for address in ('http://127.0.0.1:8000/readyz', 'http://' + request['target']['mesh'] + ':' + str(port(json.loads((root / ('candidate.json' if new else 'previous.json')).read_bytes())['services']['ui'])[1]) + '/'):
                    with urllib.request.urlopen(address, timeout=10) as response:
                        assert response.status == 200
            else:
                assert not set(ROLES) & set(observed), 'Removed replica still exists'
            return {'state': 'applied' if new else 'rolled-back', 'fence': state['fence'], 'owned': state.get('owned', {})}

        def verify_ready(new):
            deadline = time.monotonic() + 90
            while True:
                try:
                    return verify(new)
                except (urllib.error.URLError, TimeoutError):
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(2)

        if mode == 'confirm':
            assert state and state['state'] in ('applied', 'committed')
            assert common.digest((live / 'compose.json').read_bytes()) == plan['candidateHash'], 'Compose changed'
            verify(True)
            state['state'] = 'committed'; common.write(root / 'state.json', state)
            common.command(['systemctl', 'stop', timer + '.timer'])
        elif mode in ('apply', 'rollback'):
            new = mode == 'apply'
            if not new and state and state['state'] in ('committed', 'rolled-back'):
                return
            assert (new and state is None) or (not new and state), 'Invalid placement phase'
            allowed = (plan['beforeHash'],) if new else (plan['beforeHash'], plan['candidateHash'], plan['previousHash'])
            assert common.digest((live / 'compose.json').read_bytes()) in allowed, 'Compose changed'
            selected = snapshot({r: v for r, v in current.items() if r in ROLES})
            assert same_selected(selected, plan['selected'] if new else state.get('owned', plan['selected'])), 'Replica ownership changed'
            artifact = root / ('candidate.json' if new else 'previous.json')
            assert common.digest(artifact.read_bytes()) == plan['candidateHash' if new else 'previousHash'], 'Saved compose changed'
            if not new and request['action'] == 'add':
                restore_ingress(root, request)
            if new:
                common.command(['systemd-run', '--unit', timer, '--on-active=15m', '/usr/bin/python3', __file__, str(root), 'rollback'])
                state = {'state': 'applying', 'fence': plan['fence'], 'owned': selected}
                common.write(root / 'state.json', state)
            if request['action'] == 'add' and new:
                for name, item in plan['files'].items():
                    path = Path(name)
                    actual = common.digest(common.closed_file(path)[0]) if path.exists() else None
                    assert actual == item['beforeHash'], 'Configuration changed before apply'
            for role in ROLES:
                if role in current:
                    common.command(['docker', 'kill', '--signal=' + (current[role]['Config'].get('StopSignal') or 'TERM'), current[role]['Id']])
            deadline = time.monotonic() + 90
            while any(v['State']['Running'] for r, v in rows(project).items() if r in ROLES):
                assert time.monotonic() < deadline, 'Replica did not drain; no forced kill'
                time.sleep(1)
            # Check IDs/config again after the drain without treating stopped as drift.
            stopped = rows(project)
            assert same_selected(snapshot({r: v for r, v in stopped.items() if r in ROLES}), selected), 'Replica changed while draining'
            assert snapshot({r: v for r, v in stopped.items() if r not in ROLES}) == plan['protected'], 'Unselected service changed'
            assert int((live / 'fence').read_text()) == state['fence'] and common.digest((live / 'compose.json').read_bytes()) in allowed, 'Placement changed during drain'
            fence = (state['fence'] // 1000000 + 1) * 1000000 + 1
            state['fence'] = fence; common.write(root / 'state.json', state); common.write(live / 'fence', str(fence).encode())
            common.write(live / 'compose.json', artifact.read_bytes())
            marker = live / 'bundle.hash'
            if marker.exists():
                assert not marker.is_symlink(); marker.unlink()
            present = (request['action'] == 'add') == new
            if present:
                if new:
                    write_files(plan, request, new=True)
                if plan.get('relay'):
                    state['relay'] = mesh_relay.transition(request, state.get('relay', plan['relay']), False, common.command, owner=common._ROOT_UID)
                    common.write(root / 'state.json', state)
                assert not common.command(['ss', '-H', '-ltn', 'sport = :8000']).strip(), 'API port occupied after relay drain'
                with (root / 'compose.log').open('ab') as log:
                    result = subprocess.run(['docker', 'compose', '--project-name', project, '--file', str(live / 'compose.json'),
                        'up', '--detach', '--no-deps', '--no-build', '--pull', 'never', *ROLES], stdout=log, stderr=subprocess.STDOUT, timeout=180)
                assert result.returncode == 0, 'Compose failed; inspect private journal'
                observed = rows(project)
                validate_selected(json.loads(artifact.read_bytes()), observed)
                state['owned'] = snapshot({r: observed[r] for r in ROLES})
                common.write(root / 'state.json', state)
            else:
                for role in ROLES:
                    if role in stopped:
                        common.command(['docker', 'rm', stopped[role]['Id']])
                state['owned'] = {}; common.write(root / 'state.json', state)
                if not new:
                    write_files(plan, request, new=False)
                if plan.get('relay'):
                    state['relay'] = mesh_relay.transition(request, state.get('relay', plan['relay']), True, common.command, owner=common._ROOT_UID)
                    common.write(root / 'state.json', state)
            result = verify_ready(new)
            if not new and request['action'] == 'remove':
                restore_ingress(root, request)
            state.update(result); common.write(root / 'state.json', state)
        else:
            raise ValueError('Unknown replica mode')
        print(json.dumps({'state': state['state'], 'fence': state['fence']}))


if __name__ == '__main__':
    main()
