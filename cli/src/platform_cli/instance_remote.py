"""Remote image-only rollout. Shares the agent's lock/fence; preserves runtime data."""

import fcntl
import hashlib
import ipaddress
import json
import os
import re
import stat
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit
from pathlib import Path

_ROOT_UID = 0
CACHE_KEYS = frozenset(('PLATFORM_CACHE_ENABLED', 'PLATFORM_CACHE_CREDENTIALS_FILE'))
CACHE_CREDENTIALS_FILE = '/state/platform-cache.json'
DATABASE_SYNC_ROLES = frozenset(('data-infra', 'data-access', 'projects', 'documentation', 'delivery'))
REGISTRY_KEYS = frozenset(('PLATFORM_DELIVERY_REGISTRY', 'PLATFORM_DELIVERY_PULL_CREDENTIAL_FILE', 'PLATFORM_IMAGE_REGISTRY_CA_FILE'))
REGISTRY_FILES = {'credentials': ('registry-pull.json', 'PLATFORM_DELIVERY_PULL_CREDENTIAL_FILE', 16384),
                  'ca': ('registry-ca.crt', 'PLATFORM_IMAGE_REGISTRY_CA_FILE', 65536)}


def registry_environment(previous, server):
    try:
        host, port = server.split(':')
        address = ipaddress.IPv4Address(host)
        assert str(address) == host and address.is_private and not any((address.is_loopback,
            address.is_link_local, address.is_unspecified, address.is_multicast))
        assert port.isdecimal() and 1 <= int(port) <= 65535 and str(int(port)) == port
    except (ValueError, TypeError, AttributeError, AssertionError):
        raise ValueError('Expected a canonical private registry IPv4:port') from None
    return {**previous, 'PLATFORM_DELIVERY_REGISTRY': server,
            **{key: '/state/'+name for name, key, _ in REGISTRY_FILES.values()}}


def registry_file(path, *, private, owner, limit):
    path = Path(path)
    assert path.is_absolute() and path.resolve() == path, 'Registry file path is not canonical'
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        assert (stat.S_ISREG(info.st_mode) and info.st_uid in owner and info.st_nlink == 1
                and info.st_size <= limit and (stat.S_IMODE(info.st_mode) in (0o400, 0o600)
                    if private else not info.st_mode & 0o022)), 'Registry file ownership, mode or size is unsafe'
        raw = stream.read(limit+1)
        assert len(raw) <= limit, 'Registry file exceeds its byte bound'
    return raw, stat.S_IMODE(info.st_mode)


def registry_material(credentials, ca):
    try:
        value = json.loads(credentials)
        assert set(value) == {'username', 'password'} and all(isinstance(v, str) and 1 <= len(v) <= 4096
            and not any(c in v for c in '\r\n\0') for v in value.values()) and ':' not in value['username']
        text = ca.decode('ascii')
        assert 'PRIVATE KEY' not in text.upper() and text.lstrip().startswith('-----BEGIN CERTIFICATE-----')
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=text)
    except Exception:
        raise ValueError('Invalid registry credentials or public CA') from None


def registry_parent_guard(state):
    assert state.resolve() == state, 'Registry state path traverses a symlink'
    for path in (state, *state.parents):
        info = path.lstat()
        assert stat.S_ISDIR(info.st_mode) and info.st_uid in (0, _ROOT_UID) and not info.st_mode & 0o022, 'Unsafe registry state ancestor'
        if path == state:
            assert info.st_uid == _ROOT_UID and stat.S_IMODE(info.st_mode) == 0o700, 'Registry state directory must be root-private'


def registry_prepare(root, installation, manifest, current, previous):
    assert set(manifest) == {'server', 'credentialsHash', 'caHash'}, 'Unexpected registry manifest fields'
    registry_environment({}, manifest['server'])
    assert all(re.fullmatch(r'[a-f0-9]{64}', manifest[k]) for k in ('credentialsHash', 'caHash')), 'Invalid registry artifact hash'
    state = Path(installation)/'state'
    registry_parent_guard(state)
    mounts = [m for m in current['vps']['Mounts'] if m['Destination'] == '/state']
    assert len(mounts) == 1 and mounts[0]['Type'] == 'bind' and mounts[0]['Source'] == str(state) and mounts[0]['RW'], 'Existing worker state mount differs'
    assert (current['vps']['Config'].get('User') or 'root') in ('root', '0', '0:0'), 'Worker cannot read root-private registry files'
    files, material = {}, {}
    for kind, (name, key, limit) in REGISTRY_FILES.items():
        raw, _ = registry_file(root/('registry-input-'+kind), private=True, owner={_ROOT_UID}, limit=limit)
        assert digest(raw) == manifest[kind+'Hash'], 'Staged registry artifact differs'
        material[kind] = raw
        target = state/name
        before, mode = registry_file(target, private=kind == 'credentials', owner={_ROOT_UID}, limit=limit) if target.exists() or target.is_symlink() else (None, None)
        if before is not None:
            assert previous.get(key) == '/state/'+name or before == raw, 'Unreferenced existing registry file would be replaced'
            write(root/('registry-before-'+kind), before)
        for role, row in current.items():
            values = dict(item.split('=', 1) for item in row['Config']['Env'] if '=' in item)
            assert role == 'vps' or values.get(key) != '/state/'+name, 'Unselected service consumes a registry destination'
        files[kind] = {'path': str(target), 'beforeHash': digest(before) if before is not None else None,
                       'beforeMode': mode, 'candidateHash': digest(raw), 'limit': limit}
    registry_material(material['credentials'], material['ca'])
    return files


def registry_guard(root, files, *, phase=None):
    for kind, item in files.items():
        target = Path(item['path'])
        registry_parent_guard(target.parent)
        raw, mode = registry_file(target, private=kind == 'credentials', owner={_ROOT_UID}, limit=item['limit']) if target.exists() or target.is_symlink() else (None, None)
        actual = digest(raw) if raw is not None else None
        allowed = {item['beforeHash'], item['candidateHash']} if phase is None else {item['candidateHash' if phase else 'beforeHash']}
        assert actual in allowed, 'Registry destination changed concurrently'
        modes = {item['beforeMode'], 0o600} if phase is None else {0o600 if phase else item['beforeMode']}
        assert mode in modes, 'Registry destination mode changed concurrently'
        for suffix, expected in (('input', item['candidateHash']), ('before', item['beforeHash'])):
            if expected is not None:
                saved, _ = registry_file(root/('registry-'+suffix+'-'+kind), private=True, owner={_ROOT_UID}, limit=item['limit'])
                assert digest(saved) == expected, 'Saved registry artifact changed'


def registry_write(root, files, new):
    registry_guard(root, files)
    for kind, item in files.items():
        registry_guard(root, {kind: item})
        target = Path(item['path']); expected = item['candidateHash' if new else 'beforeHash']
        if expected is None:
            target.unlink(missing_ok=True)
        else:
            raw, _ = registry_file(root/('registry-'+('input' if new else 'before')+'-'+kind),
                                   private=True, owner={_ROOT_UID}, limit=item['limit'])
            write(target, raw); os.chmod(target, 0o600 if new else item['beforeMode'])


def database_endpoint(raw):
    """Retain raw URL bytes outside exactly one explicit IPv4 host/port pair."""
    if not isinstance(raw, str) or any(c.isspace() for c in raw):
        raise ValueError('Database URL is ambiguous')
    parsed = urlsplit(raw)
    if parsed.scheme not in ('postgresql', 'postgresql+psycopg') or parsed.fragment:
        raise ValueError('Unsupported database URL')
    tokens = parsed.query.split('&') if parsed.query else []
    fields = {}
    for index, token in enumerate(tokens):
        key, separator, value = token.partition('=')
        decoded = unquote(key)
        if decoded in ('host', 'port', 'hostaddr', 'service'):
            if key != decoded or not separator or decoded in fields:
                raise ValueError('Database endpoint is ambiguous')
            fields[decoded] = (index, value)
    if 'hostaddr' in fields or 'service' in fields:
        raise ValueError('Database endpoint is ambiguous')
    if 'host' in fields:
        if 'port' not in fields:
            raise ValueError('Database endpoint must include a port')
        host, number = (unquote(fields[k][1]) for k in ('host', 'port'))
        template_tokens = list(tokens)
        for key in ('host', 'port'):
            template_tokens[fields[key][0]] = key + '={' + key + '}'
        prefix, separator, _ = raw.partition('?')
        assert separator
        template = prefix + '?' + '&'.join(template_tokens)
        def replaced(target_host, target_port):
            changed = list(tokens)
            changed[fields['host'][0]] = 'host=' + target_host
            changed[fields['port'][0]] = 'port=' + str(target_port)
            return prefix + '?' + '&'.join(changed)
    else:
        if 'port' in fields or parsed.hostname is None or parsed.port is None:
            raise ValueError('Database endpoint must include one host and port')
        host, number = parsed.hostname, str(parsed.port)
        userinfo, at, _ = parsed.netloc.rpartition('@')
        authority_prefix = userinfo + at
        prefix, separator, remainder = raw.partition('://')
        assert separator and remainder.startswith(parsed.netloc)
        suffix = remainder[len(parsed.netloc):]
        template = prefix + '://' + authority_prefix + '{host}:{port}' + suffix
        def replaced(target_host, target_port):
            return prefix + '://' + authority_prefix + target_host + ':' + str(target_port) + suffix
    address = ipaddress.IPv4Address(host)
    if not address.is_private or address.is_loopback or address.is_link_local:
        raise ValueError('Database endpoint must be a private mesh IPv4 address')
    if not number.isdigit() or not 1 <= int(number) <= 65535:
        raise ValueError('Database endpoint port is invalid')
    return template, str(address), int(number), replaced


def sync_database_endpoint(worker_url, api_url, canonical_url):
    worker, api, canonical = (database_endpoint(value) for value in (worker_url, api_url, canonical_url))
    if not worker[0] == api[0] == canonical[0]:
        raise ValueError('Database credentials, database or non-endpoint options differ')
    return worker[3](canonical[1], canonical[2])


_DATABASE_PROBE = '''import json,sys
from sqlalchemy import create_engine
from platform_backend.settings import Settings
try:
    canonical = json.load(sys.stdin)['canonicalDatabaseUrl']
    results = []
    for url in (Settings.load().database_url, canonical):
        engine = create_engine(url, connect_args={'connect_timeout': 3})
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql('SET TRANSACTION READ ONLY')
                connection.exec_driver_sql("SET LOCAL statement_timeout = '3s'")
                results.append(tuple(connection.exec_driver_sql(
                    'SELECT current_database(), system_identifier::text FROM pg_control_system()').one()))
        finally:
            engine.dispose()
    if results[0] != results[1]:
        raise ValueError('Different database identity')
    print(json.dumps({'database': results[0][0], 'systemId': results[0][1]}))
except Exception:
    print('{"error":"Database identity verification failed"}')
    sys.exit(1)
'''


def cache_environment(environment, enabled):
    if type(enabled) is not bool:
        raise ValueError('Cache toggle must be boolean')
    result = dict(environment)
    result['PLATFORM_CACHE_ENABLED'] = 'true' if enabled else 'false'
    result.pop('PLATFORM_CACHE_CREDENTIALS_FILE', None)
    if enabled:
        result['PLATFORM_CACHE_CREDENTIALS_FILE'] = CACHE_CREDENTIALS_FILE
    return result


def environment(specification):
    value = specification.get('environment', {})
    if isinstance(value, list):
        if any(not isinstance(item, str) or '=' not in item for item in value):
            raise ValueError('Cache toggle requires explicit service environment')
        value = dict(item.split('=', 1) for item in value)
    if not isinstance(value, dict) or any(not isinstance(v, str) for v in value.values()):
        raise ValueError('Cache toggle requires explicit service environment')
    return value


def configuration_baseline(spec, current, image):
    """Only the existing, explicit Core service recipe may be re-created."""
    supported = {'image', 'environment', 'labels', 'volumes', 'command', 'entrypoint',
        'network_mode', 'mem_limit', 'cpus', 'user', 'working_dir', 'stop_signal',
        'security_opt', 'init', 'restart'}
    assert not set(spec) - supported, 'Unsupported configuration-only service fields'
    config, host = current['Config'], current['HostConfig']
    expected_env = dict(v.split('=', 1) for v in image.get('Env', []) if '=' in v)
    expected_env.update(environment(spec))
    assert dict(v.split('=', 1) for v in config['Env'] if '=' in v) == expected_env, 'Effective worker environment differs from image and compose'
    expected_labels = dict(image.get('Labels') or {}); expected_labels.update(spec.get('labels') or {})
    user_labels = lambda values: {k: v for k, v in values.items() if not k.startswith('com.docker.compose.')}
    assert user_labels(config['Labels']) == user_labels(expected_labels), 'Effective worker labels differ from image and compose'
    mounts = []
    for volume in spec.get('volumes', []):
        if isinstance(volume, str):
            parts = volume.split(':')
            assert len(parts) in (2, 3) and (len(parts) == 2 or parts[2] in ('ro', 'rw')), 'Unsupported configuration-only bind options'
            source, target = parts[:2]; readonly = len(parts) == 3 and parts[2] == 'ro'
        else:
            assert isinstance(volume, dict) and not set(volume) - {'type', 'source', 'target', 'read_only'} and volume.get('type') == 'bind', 'Unsupported configuration-only mount'
            source, target, readonly = volume['source'], volume['target'], volume.get('read_only', False)
        assert source.startswith('/') and target.startswith('/') and type(readonly) is bool, 'Configuration-only requires explicit absolute binds'
        mounts.append(('bind', source, target, not readonly))
    actual_mounts = [(m['Type'], m['Source'], m['Destination'], m['RW']) for m in current['Mounts']]
    assert sorted(actual_mounts) == sorted(mounts), 'Effective worker mounts differ from compose'
    for field, key in (('Cmd', 'command'), ('Entrypoint', 'entrypoint')):
        expected = spec.get(key) if spec.get(key) is not None else image.get(field)
        assert expected is None or isinstance(expected, list) and all(isinstance(v, str) for v in expected), 'Configuration-only requires explicit list commands'
        assert config.get(field) == expected, 'Effective worker command differs from image and compose'
    for field, key in (('User', 'user'), ('WorkingDir', 'working_dir'), ('StopSignal', 'stop_signal')):
        expected = spec.get(key, image.get(field)) or ''
        assert (config.get(field) or '') == expected, 'Effective worker process settings differ from image and compose'
    assert spec.get('network_mode') == host['NetworkMode'] == 'host' and not host.get('PortBindings'), 'Unsupported configuration-only network baseline'
    assert type(spec.get('mem_limit', 0)) is int and host.get('Memory', 0) == spec.get('mem_limit', 0), 'Effective worker memory differs from compose'
    assert host.get('NanoCpus', 0) == int(float(spec.get('cpus', 0)) * 1_000_000_000), 'Effective worker CPU differs from compose'
    assert not any(host.get(k) for k in ('CpuQuota', 'CpuPeriod', 'CpuShares', 'CpusetCpus', 'CpusetMems',
        'Privileged', 'ReadonlyRootfs', 'CapAdd', 'CapDrop', 'Devices', 'Tmpfs', 'GroupAdd', 'ExtraHosts', 'Dns')), 'Unsupported effective worker runtime settings'
    normalize_security = lambda values: sorted('no-new-privileges=true' if v in
        ('no-new-privileges', 'no-new-privileges:true', 'no-new-privileges=true') else v for v in values or [])
    assert normalize_security(host.get('SecurityOpt')) == normalize_security(spec.get('security_opt')), 'Effective worker security differs from compose'
    assert bool(host.get('Init')) == bool(spec.get('init')), 'Effective worker init differs from compose'
    restart, _, retries = spec.get('restart', 'no').partition(':')
    assert restart in ('no', 'always', 'unless-stopped', 'on-failure'), 'Unsupported configuration-only restart policy'
    policy = host.get('RestartPolicy') or {}
    assert (policy.get('Name') or 'no', policy.get('MaximumRetryCount', 0)) == (restart, int(retries or 0)), 'Effective worker restart policy differs from compose'


def closed_file(path, max_bytes=1024 * 1024):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != _ROOT_UID
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
                or info.st_size > max_bytes):
            raise ValueError('Configuration file is not root-owned and private')
        value = stream.read(max_bytes + 1)
        if len(value) > max_bytes:
            raise ValueError('Configuration file is too large')
    return value, stat.S_IMODE(info.st_mode)


def configuration_values(raw):
    result = {}
    for line in raw.decode().splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        key, separator, value = line.partition('=')
        if not separator or not re.fullmatch('[A-Z_][A-Z0-9_]*', key) or key in result:
            raise ValueError('Canonical configuration is ambiguous')
        result[key] = value
    return result


def cache_configuration(raw, enabled):
    values = cache_environment(configuration_values(raw), enabled)
    keys = {key.encode() for key in CACHE_KEYS}
    unchanged = b''.join(line for line in raw.splitlines(keepends=True)
                         if line.partition(b'=')[0] not in keys)
    if unchanged and not unchanged.endswith(b'\n'):
        unchanged += b'\n'
    return unchanged + ''.join(key + '=' + values[key] + '\n'
        for key in sorted(CACHE_KEYS) if key in values).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def write(path, value):
    raw = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True).encode()
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(raw); stream.flush(); os.fsync(stream.fileno())
    os.replace(temporary, path)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def command(argv, timeout=120, stdin=None):
    return subprocess.check_output(argv, input=stdin, stderr=subprocess.DEVNULL, timeout=timeout)


def code_volume(value):
    target = value.get('target', '') if isinstance(value, dict) else value.split(':')[1] if ':' in value else ''
    roots = ('/app/backend', '/app/agent', '/usr/share/nginx/html')
    if any(target == root or target.startswith(root + '/') for root in roots): return True
    prefix = '/usr/local/lib/python3.12/site-packages/'
    package = target[len(prefix):].split('/')[0] if target.startswith(prefix) else ''
    return package in ('agent', 'platform_backend', 'platform_vps_worker', 'platform_delivery_worker',
        'platform_projects_worker', 'platform_documentation_worker', 'platform_vpn_gateway',
        'platform_data_access_worker', 'platform_data_infra_worker')


def observability_scope(values):
    if (not isinstance(values, list) or len(values) > 256 or len(set(v for v in values if isinstance(v, str))) != len(values)
            or any(not isinstance(v, str) or not re.fullmatch(r'vps_[0-9a-f]{32}', v) for v in values)):
        raise ValueError('Observability scope requires distinct explicit VPS IDs')
    return ','.join(values)


def verify_observability_scope_image(image, values):
    assert isinstance(image, str) and re.fullmatch(r'sha256:[a-f0-9]{64}', image), 'Expected immutable worker image ID'
    csv = observability_scope(values)
    probe = """import json,sys
from types import SimpleNamespace
from platform_backend.settings import Settings
from platform_backend.modules.observability.service import allows_host
expected=json.loads(sys.argv[1])
settings=Settings.load()
assert settings.observability_reconcile_vps_ids == frozenset(expected)
store=SimpleNamespace(config=settings)
assert all(allows_host(store, host) for host in expected)
unknown=next('vps_'+format(i,'032x') for i in range(len(expected)+1) if 'vps_'+format(i,'032x') not in expected)
assert not allows_host(store, unknown)
import importlib
for module,function,kwargs in (
 ('observability','deploy_zone_site',{}),
 ('observability_host','configure_host_collector',{}),
 ('monitoring','apply_monitoring',{}),
 ('monitoring','apply_monitoring',{'host':True}),
 ('notifications','set_telegram_delivery',{'client_factory':None}),
 ('observability_backups','run_journal_job',{}),
 ('observability_backups','prune_journal_backup',{}),
 ('observability_dns','publish_observability_dns',{}),
):
 worker=importlib.import_module('platform_vps_worker.'+module)
 outcome=getattr(worker,function)(store,{'host_id':unknown,'input':'not-json'},**kwargs)
 assert outcome == {'superseded':True,'reason':'observability-reconcile-scope','hostId':unknown}
print('observability-reconcile-scope-v1')
"""
    result = command(['docker', 'run', '--rm', '--network', 'none', '--read-only',
        '--memory', '384m', '--memory-swap', '384m', '--cpus', '0.5', '--pids-limit', '64',
        '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
        '--env', 'PYTHONDONTWRITEBYTECODE=1', '--env', 'PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS=' + csv,
        '--entrypoint', 'python', image, '-c', probe, json.dumps(values)], timeout=30)
    assert result.strip() == b'observability-reconcile-scope-v1', 'Worker image does not enforce observability scope'


def candidate(previous, images, source, remove_overrides=False, cache_enabled=None,
              sync_database=False, canonical_database_url=None, api_database_url=None, configuration_only=False,
              observability_reconcile_vps_ids=None, registry_server=None):
    if registry_server is not None and (set(images) != {'vps'} or configuration_only or sync_database or remove_overrides):
        raise ValueError('Registry files require one VPS-worker image rollout without mount changes')
    if observability_reconcile_vps_ids is not None:
        if set(images) != {'vps'} or configuration_only:
            raise ValueError('Observability reconcile scope requires a VPS-worker code rollout')
        observability_scope(observability_reconcile_vps_ids)
    if cache_enabled is not None and (type(cache_enabled) is not bool or set(images) != {'api'}):
        raise ValueError('Cache configuration requires an API-only rollout')
    if sync_database and (cache_enabled is not None or len(images) != 1
                          or not set(images) <= DATABASE_SYNC_ROLES):
        raise ValueError('Database endpoint sync requires one supported worker')
    if configuration_only and (not sync_database or remove_overrides):
        raise ValueError('Configuration-only requires a supported worker database sync without code changes')
    result = json.loads(json.dumps(previous))
    for role, image in images.items():
        spec = result['services'][role]
        overrides = [v for v in spec.get('volumes', []) if code_volume(v)]
        if overrides and not remove_overrides and not configuration_only:
            raise ValueError('Selected service has source overrides; review --remove-source-overrides')
        if not configuration_only:
            spec['volumes'] = [v for v in spec.get('volumes', []) if not (remove_overrides and code_volume(v))]
        spec['image'] = image
        if not configuration_only:
            spec.setdefault('labels', {})['platform.source'] = source
        if cache_enabled is not None:
            spec['environment'] = cache_environment(environment(spec), cache_enabled)
        if observability_reconcile_vps_ids is not None:
            spec['environment'] = {**environment(spec), 'PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS': observability_scope(observability_reconcile_vps_ids)}
        if sync_database:
            values = dict(environment(spec))
            values['DATABASE_URL'] = sync_database_endpoint(values['DATABASE_URL'],
                api_database_url, canonical_database_url)
            spec['environment'] = values
        if registry_server is not None:
            spec['environment'] = registry_environment(environment(spec), registry_server)
    return result


def base_container_guard(request, current):
    proofs = request.get('baseContainers', {})
    if not proofs:
        return
    assert len(proofs) == 1 and set(proofs) == set(request['images']), 'Invalid worker base proof'
    for role, proof in proofs.items():
        assert role in ('vps', 'projects', 'data-access', 'data-infra', 'delivery', 'documentation'), 'Unsupported worker base'
        assert set(proof) == {'id', 'image'} and re.fullmatch(r'[a-f0-9]{64}', proof['id']) and re.fullmatch(r'sha256:[a-f0-9]{64}', proof['image']), 'Invalid worker base identity'
        assert role in current and current[role]['Id'] == proof['id'] and current[role]['Image'] == proof['image'] and current[role]['State']['Running'], 'Worker base changed during build or before apply'


def main():
    os.umask(0o077)
    root, mode = Path(sys.argv[1]), sys.argv[2]
    request = json.loads((root / 'request.json').read_text())
    live = Path(request['live'])
    project, selected = request['project'], request['images']
    cache_enabled = request.get('cacheEnabled')
    if cache_enabled is not None and (type(cache_enabled) is not bool or set(selected) != {'api'}):
        raise ValueError('Cache configuration requires an API-only rollout')
    sync_database = request.get('syncDatabaseEndpoint', False)
    if (type(sync_database) is not bool or sync_database and
            (cache_enabled is not None or len(selected) != 1 or not set(selected) <= DATABASE_SYNC_ROLES)):
        raise ValueError('Database endpoint sync requires one supported worker')
    configuration_only = request.get('configurationOnly', False)
    if (type(configuration_only) is not bool or configuration_only and
            (not sync_database or request['removeOverrides'] or set(selected.values()) != {'@current'})):
        raise ValueError('Configuration-only requires a supported worker database sync with its current image')
    registry_manifest = request.get('registryPull')
    if 'registryPull' in request:
        if (not isinstance(registry_manifest, dict) or set(selected) != {'vps'} or configuration_only
                or sync_database or cache_enabled is not None or request['removeOverrides']):
            raise ValueError('Registry files require one VPS-worker image rollout without mount changes')
        registry_environment({}, registry_manifest.get('server'))
    strict_selected = configuration_only or registry_manifest is not None
    reconcile_scope = request.get('observabilityReconcileVpsIds')
    if 'observabilityReconcileVpsIds' in request:
        if reconcile_scope is None or set(selected) != {'vps'} or configuration_only:
            raise ValueError('Observability reconcile scope requires a VPS-worker code rollout')
        observability_scope(reconcile_scope)
    unit = 'platform-cli-' + root.name + '-rollback'
    # State files are replaced atomically. Status must remain readable while an
    # apply/rollback owns the exclusive runtime lock.
    if mode == 'status':
        print((root / 'state.json').read_text() if (root / 'state.json').exists() else json.dumps({'state': 'prepared'}))
        return

    def placement(timeout=120):
        ids = command(['docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=' + project],
                      timeout=timeout).decode().split()
        return json.loads(command(['docker', 'inspect', *ids], timeout=timeout)) if ids else []

    def rows(timeout=120):
        values = placement(timeout)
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
        if strict_selected:
            keys = actual
        if cache_enabled is not None:
            keys = set(keys) | CACHE_KEYS
        if reconcile_scope is not None:
            keys = set(keys) | {'PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS'}
        return digest(json.dumps({'environment': {k: actual.get(k) for k in keys},
            'labels': {k: v for k, v in row['Config']['Labels'].items() if not k.startswith('com.docker.compose.')}
                if strict_selected else None,
            'process': {k: row['Config'].get(k) for k in ('User', 'WorkingDir', 'StopSignal')} if strict_selected else None,
            'runtime': {k: row['HostConfig'].get(k) for k in ('SecurityOpt', 'Init', 'RestartPolicy', 'CpuQuota', 'CpuPeriod',
                'CpuShares', 'CpusetCpus', 'CpusetMems', 'Privileged', 'ReadonlyRootfs', 'CapAdd', 'CapDrop', 'Devices', 'Tmpfs',
                'GroupAdd', 'ExtraHosts', 'Dns')} if strict_selected else None,
            'cmd': row['Config']['Cmd'], 'entrypoint': row['Config']['Entrypoint'],
            'network': row['HostConfig']['NetworkMode'], 'ports': row['HostConfig'].get('PortBindings'),
            'memory': row['HostConfig']['Memory'], 'cpu': row['HostConfig']['NanoCpus'],
            'mounts': sorted([(m['Type'], m['Source'], m['Destination'], m['RW']) for m in row['Mounts']
                if not (request['removeOverrides'] and code_volume({'target': m['Destination']}))])}, sort_keys=True).encode())

    def configuration_guard(plan, *, before_only=False):
        configuration = plan.get('configuration')
        if not configuration:
            return
        current, _ = closed_file(Path(configuration['path']))
        allowed = {configuration['beforeHash']}
        if not before_only:
            allowed.add(configuration['candidateHash'])
        assert digest(current) in allowed, 'Canonical configuration changed'

    def database_guard(plan, current, *, probe=False):
        reference = plan.get('databaseReference')
        if not reference:
            return
        raw, _ = closed_file(Path(reference['path']))
        assert digest(raw) == reference['hash'], 'Canonical database reference changed'
        assert current['api']['Id'] == reference['apiContainer'], 'API database reference container changed'
        if probe:
            payload = json.dumps({'canonicalDatabaseUrl': configuration_values(raw)['DATABASE_URL']}).encode()
            identity = json.loads(command(['docker', 'exec', '-i', current['api']['Id'],
                'python', '-c', _DATABASE_PROBE], timeout=30, stdin=payload))
            assert identity == reference['identity'], 'Database identity changed'

    def credentials_guard(plan, current):
        configuration = plan.get('configuration')
        if not configuration or cache_enabled is not True:
            return
        installation_root = Path(request['installationRoot'])
        mounts = [m for m in current['api']['Mounts'] if m['Destination'] == '/state']
        assert (len(mounts) == 1 and mounts[0]['Type'] == 'bind'
                and mounts[0]['Source'] == str(installation_root / 'state')), 'API state mount does not match installation'
        raw, _ = closed_file(installation_root / 'state' / 'platform-cache.json', 16384)
        assert digest(raw) == configuration['credentialsHash'], 'Cache credential file changed'

    def selected_guard(plan, current, *, owned=False):
        if not strict_selected:
            return
        state = json.loads((root / 'state.json').read_text()) if owned else {}
        for role in selected:
            assert role in current, 'Selected service disappeared'
            value = current[role]
            if value['Id'] == plan['oldContainers'][role]:
                expected_image, expected_signature = plan['images'][role]['old'], plan['signatures'][role]
            else:
                assert value['Id'] == state.get('ownedContainers', {}).get(role), 'Selected service ownership changed'
                candidate_phase = state.get('ownedPhase') == 'candidate'
                expected_image = plan['images'][role]['new' if candidate_phase else 'old']
                expected_signature = plan['candidateSignatures'][role] if candidate_phase else plan['signatures'][role]
            assert value['Image'] == expected_image, 'Selected service image changed'
            assert signature(value, plan['before']['services'][role]) == expected_signature, 'Selected runtime changed'

    def verify(plan, new, *, placement_timeout=120):
        current = rows(placement_timeout)
        assert protected(current) == plan['protected'], 'Unselected service changed'
        selected_guard(plan, current, owned=True)
        assert all(v['State']['Running'] for v in current.values()), 'Service is not running'
        for role in selected:
            value = current[role]
            assert value['Image'] == plan['images'][role]['new' if new else 'old'], 'Wrong image'
            if new and not configuration_only:
                assert value['Config']['Labels'].get('platform.source') == request['source'], 'Wrong source'
            signatures = plan.get('candidateSignatures', plan['signatures']) if new else plan['signatures']
            assert signature(value, plan['before']['services'][role]) == signatures[role], 'Runtime settings changed'
        configuration_guard(plan)
        if plan.get('registryFiles'):
            registry_guard(root, plan['registryFiles'], phase=new)
        if plan.get('configuration'):
            raw, _ = closed_file(Path(plan['configuration']['path']))
            expected = plan['configuration']['candidateHash' if new else 'beforeHash']
            assert digest(raw) == expected, 'Wrong canonical configuration'
        database_guard(plan, current)
        if new:
            credentials_guard(plan, current)
        if 'api' in current:
            with urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=10) as response:
                assert response.status == 200
        index_hash = None
        if 'ui' in selected:
            with urllib.request.urlopen(request['uiUrl'] + '/', timeout=10) as response:
                assert response.status == 200; index_hash = digest(response.read())
        return {'containers': {role: current[role]['Id'] for role in selected}, 'indexHash': index_hash}

    def settle_pending_compose(plan, state):
        pending = state['pendingCompose']
        new = pending['candidate']
        phase = 'new' if new else 'old'
        expected_hash = plan['candidateHash'] if new else plan.get('rollbackHash', plan['beforeHash'])
        expected_signatures = plan.get('candidateSignatures', plan['signatures']) if new else plan['signatures']
        deadline = time.monotonic() + 30
        previous = None
        seen_candidates = {}
        while time.monotonic() < deadline:
            assert int((live / 'fence').read_text()) == state['fence'], 'Superseded rollout'
            assert digest((live / 'compose.json').read_bytes()) == expected_hash, 'Compose changed'
            configuration_guard(plan)
            if plan.get('registryFiles'):
                registry_guard(root, plan['registryFiles'], phase=new)
            try:
                values = placement(timeout=min(3, max(0.1, deadline - time.monotonic())))
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                # Compose can remove a container between ps and inspect. This
                # is no evidence about either the selected or protected roles.
                previous = None
                time.sleep(1)
                continue
            unselected = {}
            matches = {}
            for value in values:
                labels = value['Config']['Labels']
                role = labels['com.docker.compose.service']
                if role not in selected:
                    assert role not in unselected, 'Ambiguous unselected service placement'
                    unselected[role] = value
                    continue
                origin = pending['origin'][role]
                runtime_signature = signature(value, plan['before']['services'][role])
                intended = (value['Image'] == plan['images'][role][phase]
                            and runtime_signature == expected_signatures[role]
                            and (not new or configuration_only or labels.get('platform.source') == request['source']))
                name = value.get('Name', '').removeprefix('/')
                canonical_names = (f'{project}-{role}-1', f'{project}_{role}_1')
                owned = (labels.get('com.docker.compose.project') == project
                         and labels.get('com.docker.compose.container-number') == '1'
                         and labels.get('com.docker.compose.oneoff', '').lower() == 'false')
                if value['Id'] == origin['id']:
                    assert value['Image'] == origin['image'] and runtime_signature == origin['signature'], 'Selected origin changed'
                else:
                    # Compose v2 renames the old-ID-prefixed replacement after
                    # removing the previous container.
                    temporary_names = tuple(f"{origin['id'][:12]}_{item}" for item in canonical_names)
                    predecessor_names = {f'{role}-1', f'{role}_1', *canonical_names}
                    replacement = labels.get('com.docker.compose.replace') in predecessor_names
                    assert owned and intended and replacement and name in (*canonical_names, *temporary_names), (
                        'Unexpected selected service during Compose recovery')
                    assert seen_candidates.setdefault(role, value['Id']) == value['Id'], 'Selected replacement changed'
                matches.setdefault(role, []).append((value, intended and owned and name in canonical_names))
                assert len(matches[role]) <= 2, 'Ambiguous selected service placement'
            assert protected(unselected) == plan['protected'] and all(
                value['State']['Running'] for value in unselected.values()), 'Unselected service changed'
            database_guard(plan, unselected)
            ready = {}
            for role, records in matches.items():
                if len(records) != 1:
                    continue
                value, intended = records[0]
                status = value['State']
                if intended and status['Running'] and status['Status'] == 'running' and not (
                        status.get('Paused') or status.get('Restarting')):
                    ready[role] = (value['Id'], status['StartedAt'])
            if ready.keys() == selected.keys() and ready == previous:
                assert int((live / 'fence').read_text()) == state['fence'], 'Superseded rollout'
                assert digest((live / 'compose.json').read_bytes()) == expected_hash, 'Compose changed'
                return {role: identity[0] for role, identity in ready.items()}
            previous = ready
            time.sleep(1)
        raise RuntimeError('Compose outcome is unresolved; captured rollout requires attention')

    def complete_apply(plan, new, fence):
        deadline = time.monotonic() + 90
        while True:
            try:
                result = verify(plan, new)
                break
            except Exception:
                if time.monotonic() > deadline:
                    raise
                time.sleep(2)
        value = {'state': 'applied' if new else 'rolled-back', 'fence': fence, **result}
        if strict_selected:
            value.update(ownedMutation=True, ownedPhase='candidate' if new else 'rollback', ownedContainers=result['containers'])
        write(root / 'state.json', value)
        return value

    def recover_pending_compose(plan, state):
        try:
            owned = settle_pending_compose(plan, state)
            new = state['pendingCompose']['candidate']
            if strict_selected:
                state = {**state, 'ownedPhase': 'candidate' if new else 'rollback', 'ownedContainers': owned}
                write(root / 'state.json', state)
            # Verify readiness, runtime signature and exact recovered container
            # identity before permitting subsequent mutation.
            result = verify(plan, new, placement_timeout=3)
            assert result['containers'] == owned, 'Selected service changed during Compose recovery'
            expected_hash = plan['candidateHash'] if new else plan.get('rollbackHash', plan['beforeHash'])
            assert int((live / 'fence').read_text()) == state['fence'], 'Superseded rollout'
            assert digest((live / 'compose.json').read_bytes()) == expected_hash, 'Compose changed'
        except Exception:
            write(root / 'state.json', {**state, 'state': 'needs_attention'})
            raise
        value = {'state': 'applied' if new else 'rolled-back', 'fence': state['fence'], **result}
        if strict_selected:
            value.update(ownedMutation=True, ownedPhase='candidate' if new else 'rollback', ownedContainers=owned)
        write(root / 'state.json', value)
        return value

    def apply(plan, new, *, recovered=None):
        state = json.loads((root / 'state.json').read_text())
        assert int((live / 'fence').read_text()) in (plan['fence'], state['fence']), 'Superseded rollout'
        allowed_hashes = (plan['beforeHash'], plan['candidateHash'], plan.get('rollbackHash', plan['beforeHash']))
        assert digest((live / 'compose.json').read_bytes()) in allowed_hashes, 'Compose changed'
        current = rows()
        assert protected(current) == plan['protected'], 'Unselected service changed'
        selected_guard(plan, current, owned=not new)
        if recovered is not None:
            assert {role: current[role]['Id'] for role in selected} == recovered, 'Recovered service changed'
        configuration_guard(plan)
        if plan.get('registryFiles'):
            registry_guard(root, plan['registryFiles'])
        database_guard(plan, rows())
        raw = (root / ('candidate.json' if new else 'previous.json')).read_bytes()
        expected_hash = plan['candidateHash'] if new else plan.get('rollbackHash', plan['beforeHash'])
        assert digest(raw) == expected_hash, 'Saved compose artifact changed'
        config_raw = None
        if plan.get('configuration'):
            configuration = plan['configuration']
            config_raw = (root / ('candidate.env' if new else 'previous.env')).read_bytes()
            assert digest(config_raw) == configuration['candidateHash' if new else 'beforeHash'], 'Saved configuration changed'
        if new or registry_manifest is not None:
            current = rows()
            if new:
                credentials_guard(plan, current)
            selected_guard(plan, current, owned=not new)
            if strict_selected:
                # Durable mutation intent precedes TERM; every later recovery
                # still requires the captured container IDs and runtime state.
                state['ownedMutation'] = True
                write(root / 'state.json', state)
            for role in selected:
                if new:
                    assert current[role]['Id'] == plan['oldContainers'][role], 'Selected service changed'
                if current[role]['State']['Running']:
                    command(['docker', 'kill', '--signal=TERM', current[role]['Id']])
            deadline = time.monotonic() + 90
            while any(json.loads(command(['docker', 'inspect', current[r]['Id']]))[0]['State']['Running'] for r in selected):
                assert time.monotonic() < deadline, 'Services did not drain; no forced kill'
                time.sleep(1)
        # A drain may take 90 seconds. Recheck every shared artifact immediately
        # before replacement so a concurrent operator edit is never overwritten.
        assert int((live / 'fence').read_text()) in (plan['fence'], state['fence']), 'Superseded rollout'
        assert digest((live / 'compose.json').read_bytes()) in allowed_hashes, 'Compose changed'
        current = rows()
        assert protected(current) == plan['protected'], 'Unselected service changed'
        selected_guard(plan, current, owned=not new)
        configuration_guard(plan)
        if plan.get('registryFiles'):
            registry_guard(root, plan['registryFiles'])
        database_guard(plan, current)
        if recovered is not None:
            assert {role: current[role]['Id'] for role in selected} == recovered, 'Recovered service changed'
        fence = (int((live / 'fence').read_text()) // 1_000_000 + 1) * 1_000_000 + 1
        write(live / 'fence', str(fence).encode()); write(root / 'state.json', {**state, 'fence': fence})
        if plan.get('configuration'):
            configuration = plan['configuration']
            write(Path(configuration['path']), config_raw)
            os.chmod(configuration['path'], configuration['mode'])
        if plan.get('registryFiles'):
            registry_write(root, plan['registryFiles'], new)
        write(live / 'compose.json', raw)
        marker = live / 'bundle.hash'
        if marker.exists():
            assert not marker.is_symlink(); marker.unlink()
        journal = {**state, 'fence': fence, 'pendingCompose': {
            'candidate': new,
            'origin': {role: {'id': current[role]['Id'], 'image': current[role]['Image'],
                              'started': current[role]['State']['StartedAt'],
                              'signature': signature(current[role], plan['before']['services'][role])}
                       for role in selected},
        }}
        write(root / 'state.json', journal)
        try:
            with (root / 'compose.log').open('ab') as log:
                p = subprocess.run(['docker', 'compose', '--project-name', project, '--file', str(live / 'compose.json'),
                    'up', '--detach', '--no-deps', '--no-build', '--pull', 'never', *selected],
                    stdout=log, stderr=subprocess.STDOUT, timeout=180)
        except subprocess.TimeoutExpired:
            return recover_pending_compose(plan, journal)
        if p.returncode != 0:
            try:
                observed = rows()
                assert protected(observed) == plan['protected'], 'Unselected service changed'
                selected_guard(plan, observed, owned=True)
                for role, origin in journal['pendingCompose']['origin'].items():
                    value = observed[role]
                    assert (value['Id'], value['Image'], value['State']['StartedAt'],
                            signature(value, plan['before']['services'][role])) == (
                            origin['id'], origin['image'], origin['started'], origin['signature']), 'Selected service changed'
            except Exception:
                write(root / 'state.json', {**journal, 'state': 'needs_attention'})
                raise
            # A returned failure with the entire original placement observed
            # permits the existing compensation. A timeout never reaches here.
        journal.pop('pendingCompose')
        write(root / 'state.json', journal)
        assert p.returncode == 0, 'Compose failed; inspect private rollout log'
        if strict_selected:
            observed = rows()
            expected_signatures = plan['candidateSignatures'] if new else plan['signatures']
            for role in selected:
                assert observed[role]['Image'] == plan['images'][role]['new' if new else 'old'], 'Unexpected image after compose'
                assert signature(observed[role], plan['before']['services'][role]) == expected_signatures[role], 'Unexpected runtime after compose'
            journal = json.loads((root / 'state.json').read_text())
            write(root / 'state.json', {**journal, 'ownedPhase': 'candidate' if new else 'rollback',
                'ownedContainers': {r: observed[r]['Id'] for r in selected}})
            selected_guard(plan, rows(), owned=True)
        return complete_apply(plan, new, fence)

    with (live / 'lock').open('rb') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if mode == 'prepare':
            base_container_guard(request, rows())
            assert not (root / 'plan.json').exists(), 'Already prepared'
            raw = (live / 'compose.json').read_bytes(); before = json.loads(raw); current = rows()
            assert set(before['services']) == set(current) and set(selected) <= set(current), 'Service placement changed'
            assert all(v['State']['Running'] for v in current.values()), 'Existing service is not running'
            images, image_configurations = {}, {}
            for role, tag in selected.items():
                image = json.loads(command(['docker', 'image', 'inspect', current[role]['Image'] if configuration_only else tag]))[0]
                if configuration_only:
                    assert image['Id'] == current[role]['Image'], 'Current worker image changed'
                    configuration_baseline(before['services'][role], current[role], image['Config'])
                else:
                    assert image['Config']['Labels'].get('platform.source') == request['source']
                    if registry_manifest is not None:
                        old_image = json.loads(command(['docker', 'image', 'inspect', current[role]['Image']]))[0]
                        configuration_baseline(before['services'][role], current[role], old_image['Config'])
                        probe = "from platform_backend.settings import Settings;from platform_backend.infrastructure.registry import bundle_registry;assert {'image_registry','image_registry_credentials_file','image_registry_ca_file'}<=set(Settings.__dataclass_fields__);assert callable(bundle_registry);print('registry-pull-settings-v1')"
                        observed = command(['docker', 'run', '--rm', '--network=none', '--memory=128m', '--entrypoint=python', image['Id'], '-c', probe], timeout=30)
                        assert observed.strip() == b'registry-pull-settings-v1', 'Worker image lacks registry pull settings'
                images[role] = {'old': current[role]['Image'], 'new': image['Id']}
                image_configurations[role] = image['Config']
                if reconcile_scope is not None:
                    verify_observability_scope_image(image['Id'], reconcile_scope)
            database_reference, canonical_database_url, api_database_url = None, None, None
            if sync_database:
                assert 'api' in current and 'api' in before['services'], 'Database endpoint sync requires a colocated API reference'
                installation_root = Path(request['installationRoot'])
                assert installation_root.is_absolute() and installation_root.resolve() == installation_root, 'Invalid installation root'
                config_path = installation_root / 'config.env'
                config_raw, _ = closed_file(config_path)
                canonical_database_url = configuration_values(config_raw)['DATABASE_URL']
                api_database_url = dict(v.split('=', 1) for v in current['api']['Config']['Env'] if '=' in v)['DATABASE_URL']
                assert api_database_url == environment(before['services']['api'])['DATABASE_URL'], 'API database reference differs from compose'
                # Check raw non-endpoint components before any connection. The
                # URL is sent only through private stdin, never argv or output.
                role = next(iter(selected))
                sync_database_endpoint(environment(before['services'][role])['DATABASE_URL'],
                    api_database_url, canonical_database_url)
                identity = json.loads(command(['docker', 'exec', '-i', current['api']['Id'],
                    'python', '-c', _DATABASE_PROBE], timeout=30,
                    stdin=json.dumps({'canonicalDatabaseUrl': canonical_database_url}).encode()))
                assert (set(identity) == {'database', 'systemId'} and isinstance(identity['database'], str)
                        and isinstance(identity['systemId'], str) and identity['systemId'].isdigit()), 'Invalid database identity proof'
                database_reference = {'path': str(config_path), 'hash': digest(config_raw),
                    'apiContainer': current['api']['Id'], 'identity': identity}
            pinned = {role: image['new'] for role, image in images.items()}
            value = candidate(before, pinned, request.get('source'), request['removeOverrides'], cache_enabled,
                sync_database, canonical_database_url, api_database_url, configuration_only, reconcile_scope,
                registry_manifest['server'] if registry_manifest is not None else None)
            configuration = None
            if cache_enabled is not None:
                installation_root = Path(request['installationRoot'])
                assert installation_root.is_absolute() and installation_root.resolve() == installation_root, 'Invalid installation root'
                config_path = installation_root / 'config.env'
                config_raw, config_mode = closed_file(config_path)
                canonical, api_environment = configuration_values(config_raw), environment(before['services']['api'])
                assert all(canonical.get(k) == api_environment.get(k) for k in CACHE_KEYS), 'Canonical cache configuration does not match API'
                changed_raw = cache_configuration(config_raw, cache_enabled)
                write(root / 'previous.env', config_raw); write(root / 'candidate.env', changed_raw)
                configuration = {'path': str(config_path), 'beforeHash': digest(config_raw),
                    'candidateHash': digest(changed_raw), 'mode': config_mode}
                if cache_enabled:
                    mounts = [m for m in current['api']['Mounts'] if m['Destination'] == '/state']
                    assert (len(mounts) == 1 and mounts[0]['Type'] == 'bind'
                            and mounts[0]['Source'] == str(installation_root / 'state')), 'API state mount does not match installation'
                    secret, _ = closed_file(installation_root / 'state' / 'platform-cache.json', 16384)
                    configuration['credentialsHash'] = digest(secret)
            rollback = json.loads(raw)
            for role, image in images.items():
                rollback['services'][role]['image'] = image['old']
            write(root / 'original.json', raw)
            write(root / 'previous.json', rollback); write(root / 'candidate.json', value)
            plan = {'before': before, 'beforeHash': digest(raw), 'candidateHash': digest((root / 'candidate.json').read_bytes()),
                'rollbackHash': digest((root / 'previous.json').read_bytes()),
                'requestHash': digest((root / 'request.json').read_bytes()),
                'images': images, 'protected': protected(current), 'fence': int((live / 'fence').read_text()),
                'oldContainers': {r: current[r]['Id'] for r in selected},
                'signatures': {r: signature(current[r], before['services'][r]) for r in selected}}
            if configuration:
                plan['configuration'] = configuration
                planned = json.loads(json.dumps(current['api']))
                actual = dict(v.split('=', 1) for v in planned['Config']['Env'] if '=' in v)
                planned['Config']['Env'] = [k + '=' + v for k, v in cache_environment(actual, cache_enabled).items()]
                plan['candidateSignatures'] = {'api': signature(planned, before['services']['api'])}
            if database_reference:
                plan['databaseReference'] = database_reference
                role = next(iter(selected))
                planned = json.loads(json.dumps(current[role]))
                values = dict(v.split('=', 1) for v in planned['Config']['Env'] if '=' in v)
                expected_before = environment(before['services'][role])['DATABASE_URL']
                assert values.get('DATABASE_URL') == expected_before, 'Worker database reference differs from compose'
                values['DATABASE_URL'] = environment(value['services'][role])['DATABASE_URL']
                planned['Config']['Env'] = [k + '=' + v for k, v in values.items()]
                plan['candidateSignatures'] = {role: signature(planned, before['services'][role])}
            if registry_manifest is not None:
                plan['registryFiles'] = registry_prepare(root, request['installationRoot'], registry_manifest, current,
                                                        environment(before['services']['vps']))
                planned = json.loads(json.dumps(current['vps']))
                values = dict(item.split('=', 1) for item in image_configurations['vps'].get('Env', []) if '=' in item)
                values.update(environment(value['services']['vps']))
                planned['Config']['Env'] = [key+'='+item for key, item in values.items()]
                planned['Config']['Labels'] = {**(image_configurations['vps'].get('Labels') or {}),
                                              **value['services']['vps'].get('labels', {})}
                plan['candidateSignatures'] = {'vps': signature(planned, before['services']['vps'])}
            elif reconcile_scope is not None:
                planned = json.loads(json.dumps(current['vps']))
                values = dict(item.split('=', 1) for item in planned['Config']['Env'] if '=' in item)
                values['PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS'] = observability_scope(reconcile_scope)
                planned['Config']['Env'] = [key+'='+item for key, item in values.items()]
                plan['candidateSignatures'] = {'vps': signature(planned, before['services']['vps'])}
            write(root / 'plan.json', plan)
            provenance = {'configurationOnly': True, 'codeUpdated': False, 'cliSource': request['cliSource']} if configuration_only else {'source': request['source']}
            print(json.dumps({'state': 'prepared', **provenance, 'roles': list(selected),
                              'protectedRoles': len(plan['protected']), 'images': images}))
            return
        plan = json.loads((root / 'plan.json').read_text())
        assert digest((root / 'request.json').read_bytes()) == plan['requestHash'], 'Rollout request changed'
        if mode == 'adopt':
            assert configuration_only and len(selected) == 1 and set(selected) <= DATABASE_SYNC_ROLES, 'Adoption requires one configuration-only worker'
            assert len(sys.argv) == 4 and re.fullmatch(r'[a-f0-9]{64}', sys.argv[3]), 'Adoption requires an explicit full container ID'
            identifier, role = sys.argv[3], next(iter(selected))
            state = json.loads((root / 'state.json').read_text())
            assert state['state'] == 'applying' and state.get('ownedMutation') is True, 'No interrupted owned mutation to adopt'
            assert not state.get('ownedContainers') and not state.get('containers'), 'Container ownership is already recorded'
            assert type(state['fence']) is int and state['fence'] > plan['fence'], 'No owned candidate fence'
            assert int((live / 'fence').read_text()) == state['fence'], 'Superseded rollout'
            assert digest((live / 'compose.json').read_bytes()) == plan['candidateHash'], 'Compose changed'
            raw_candidate = (root / 'candidate.json').read_bytes()
            assert digest(raw_candidate) == plan['candidateHash'], 'Saved compose artifact changed'
            assert not command(['docker', 'ps', '-aq', '--no-trunc', '--filter', 'id=' + plan['oldContainers'][role]]).strip(), 'Original container still exists'
            current = rows()
            assert protected(current) == plan['protected'], 'Unselected service changed'
            assert current[role]['Id'] == identifier and current[role]['State']['Running'] is True, 'Explicit candidate is not running'
            assert current[role]['State']['Status'] == 'running' and not current[role]['State'].get('Paused') and not current[role]['State'].get('Restarting'), 'Candidate is not stably running'
            assert current[role]['Image'] == plan['images'][role]['old'] == plan['images'][role]['new'], 'Candidate image differs'
            image = json.loads(command(['docker', 'image', 'inspect', current[role]['Image']]))[0]
            assert image['Id'] == current[role]['Image'], 'Candidate image changed'
            configuration_baseline(json.loads(raw_candidate)['services'][role], current[role], image['Config'])
            assert signature(current[role], plan['before']['services'][role]) == plan['candidateSignatures'][role], 'Candidate runtime differs'
            configuration_guard(plan)
            assert plan.get('databaseReference'), 'No database identity reference'
            database_guard(plan, current, probe=True)
            latest = rows()
            assert latest[role]['Id'] == identifier and latest[role]['State']['Running'] is True, 'Candidate changed during proof'
            assert latest[role]['Image'] == image['Id'] and latest[role]['State']['Status'] == 'running' and not latest[role]['State'].get('Paused') and not latest[role]['State'].get('Restarting'), 'Candidate changed during proof'
            assert protected(latest) == plan['protected'] and signature(latest[role], plan['before']['services'][role]) == plan['candidateSignatures'][role], 'Runtime changed during proof'
            assert int((live / 'fence').read_text()) == state['fence'] and digest((live / 'compose.json').read_bytes()) == plan['candidateHash'], 'Rollout changed during proof'
            database_guard(plan, latest)
            adopted = {**state, 'ownedPhase': 'candidate', 'ownedContainers': {role: identifier},
                'adoptedAt': datetime.now(timezone.utc).isoformat(), 'helperHash': digest(Path(__file__).read_bytes())}
            write(root / 'state.json', adopted)
            result = verify(plan, True)
            result = {**adopted, **result, 'state': 'applied'}
            write(root / 'state.json', result)
        elif mode == 'apply':
            base_container_guard(request, rows())
            assert not (root / 'state.json').exists(), 'Rollout was already started'
            assert digest((live / 'compose.json').read_bytes()) == plan['beforeHash']
            assert int((live / 'fence').read_text()) == plan['fence']
            assert protected(rows()) == plan['protected'], 'Unselected service changed'
            selected_guard(plan, rows())
            configuration_guard(plan, before_only=True)
            credentials_guard(plan, rows())
            database_guard(plan, rows(), probe=True)
            command(['systemd-run', '--unit', unit, '--on-active=15m', '/usr/bin/python3', __file__, str(root), 'auto-rollback'])
            write(root / 'state.json', {'state': 'applying', 'fence': plan['fence']})
            try: result = apply(plan, True)
            except BaseException:
                journal = json.loads((root / 'state.json').read_text())
                if journal.get('pendingCompose'):
                    write(root / 'state.json', {**journal, 'state': 'needs_attention'})
                elif strict_selected and not journal.get('ownedMutation'):
                    write(root / 'state.json', {**journal, 'state': 'aborted'})
                    command(['systemctl', 'stop', unit + '.timer'])
                else:
                    apply(plan, False)
                raise
        elif mode == 'confirm':
            state = json.loads((root / 'state.json').read_text()); assert state['state'] in ('applied', 'committed')
            assert int((live / 'fence').read_text()) == state['fence'], 'Superseded rollout'
            assert digest((live / 'compose.json').read_bytes()) == plan['candidateHash'], 'Compose changed'
            result = verify(plan, True); assert result['containers'] == state['containers']
            if state['state'] == 'committed':
                print(json.dumps(state))
                return
            result = {**state, 'state': 'committed'}; write(root / 'state.json', result)
            command(['systemctl', 'stop', unit + '.timer'])
        elif mode in ('rollback', 'auto-rollback'):
            recovered = None
            state = json.loads((root / 'state.json').read_text())
            if state['state'] in ('committed', 'rolled-back', 'aborted'): return
            if state.get('pendingCompose'):
                if mode == 'auto-rollback':
                    write(root / 'state.json', {**state, 'state': 'needs_attention'})
                    return
                state = recover_pending_compose(plan, state)
                if state['state'] == 'rolled-back':
                    print(json.dumps(state))
                    return
                recovered = state['containers']
            if strict_selected and not state.get('ownedMutation'):
                write(root / 'state.json', {**state, 'state': 'aborted'})
                return
            result = apply(plan, False, recovered=recovered)
        elif mode == 'status':
            result = json.loads((root / 'state.json').read_text()) if (root / 'state.json').exists() else {'state': 'prepared'}
        else: raise ValueError('Unknown rollout action')
        print(json.dumps(result))


if __name__ == '__main__':
    main()
