"""One-command image rollout using local access and fresh live placement."""

import hashlib
import json
import time
from datetime import datetime, UTC
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlsplit

import httpx
from .client import ClientError, private_write
from . import instance_remote


def selected_roles(component, roles):
    if component == 'all': return list(roles)
    if component == 'workers': return [r for r in roles if r not in ('api', 'ui', 'vpn')]
    if component not in roles: raise ClientError('Service is not deployed here: ' + component)
    return [component]


def public_index(url, address):
    parsed = urlsplit(url)
    target = parsed.scheme + '://' + address + (':' + str(parsed.port) if parsed.port else '') + '/'
    with httpx.Client(timeout=20, trust_env=False) as http:
        response = http.get(target, headers={'Host': parsed.netloc},
                            extensions={'sni_hostname': parsed.hostname})
        response.raise_for_status()
        return hashlib.sha256(response.content).hexdigest()


def inspect_placement(node, live):
    return json.loads(node.read(live + '/compose.json'))


def ui_url(spec):
    for port in spec.get('ports', []):
        if isinstance(port, dict) and int(port.get('target', 0)) == 80:
            address, number = port.get('host_ip', '127.0.0.1'), port['published']
        elif isinstance(port, str) and port.rsplit(':', 1)[-1].split('/')[0] == '80':
            pieces = port.split(':'); address, number = (pieces[0], pieces[1]) if len(pieces) == 3 else ('127.0.0.1', pieces[0])
        else: continue
        return 'http://' + ('127.0.0.1' if address == '0.0.0.0' else address) + ':' + str(number)
    raise ClientError('UI has no published HTTP port')


def stage(node, root, archive, source, roles, api_image=None):
    node.command('mkdir', '-p', '-m', '0700', root)
    node.put(archive, root + '/source.tgz')
    expected = hashlib.sha256(archive.read_bytes()).hexdigest()
    node.command('sha256sum', '-c', '-', stdin=(expected + '  ' + root + '/source.tgz\n').encode())
    node.command('mkdir', '-p', root + '/source')
    node.command('tar', '--no-same-owner', '-xzf', root + '/source.tgz', '-C', root + '/source')
    images = {}
    if 'ui' in roles:
        tag = 'platform-install-ui:' + source
        print('Building UI image', flush=True)
        node.command('env', 'DOCKER_BUILDKIT=0', 'docker', 'build', '--memory=1g', '--cpu-quota=100000', '--label', 'platform.source=' + source,
                     '-t', tag, root + '/source/frontend', timeout=1200)
        node.command('docker', 'run', '--rm', '--network=none', '--memory=64m', '--user=nginx',
            '--entrypoint=/bin/sh', tag, '-c', 'test -r /usr/share/nginx/html/index.html && test -x /usr/share/nginx/html/assets && for f in /usr/share/nginx/html/assets/*; do test -r "$f" || exit 1; done')
        node.command('docker', 'run', '--rm', '--network=none', '--memory=64m',
            '--env', 'PLATFORM_API_UPSTREAM=127.0.0.1:8000', tag, 'nginx', '-t')
        images['ui'] = tag
    backend = [r for r in roles if r != 'ui']
    if backend:
        tag = 'platform-install-control:' + source
        print('Building control-plane image', flush=True)
        build = ['--target=installation', '-f', root + '/source/backend/Dockerfile']
        if backend == ['api'] and api_image:
            base = node.command('docker', 'image', 'inspect', api_image, '--format', '{{.Id}}').strip()
            paths = ['agent/pyproject.toml', 'backend/pyproject.toml']
            script = 'import hashlib,json,pathlib;print(json.dumps({p:hashlib.sha256(pathlib.Path("/app",p).read_bytes()).hexdigest() for p in '+repr(paths)+'}))'
            try:
                previous = json.loads(node.command('docker', 'run', '--rm', '--network=none',
                    '--entrypoint=python', base, '-c', script))
            except ClientError:
                previous = {}
            current = {p: hashlib.sha256(node.read(root + '/source/' + p)).hexdigest() for p in paths}
            same = previous == current
            print('Reusing API base; ' + ('dependencies unchanged' if same else 'resolving changed dependencies'), flush=True)
            build = ['--build-arg', 'BASE_IMAGE=' + base, '--build-arg',
                'DEPENDENCY_OPTIONS=' + ('--no-deps' if same else ''),
                '-f', root + '/source/deploy/installation/api-update.Dockerfile']
        node.command('env', 'DOCKER_BUILDKIT=0', 'docker', 'build', '--memory=1g', '--cpu-quota=100000', '--label', 'platform.source=' + source,
            '-t', tag, *build, root + '/source', timeout=1800)
        node.command('docker', 'run', '--rm', '--network=none', '--memory=768m',
            '--tmpfs', '/tmp:rw,size=64m', '--env', 'PLATFORM_TRACING_ENABLED=false', tag,
            'python', '-c', "import tempfile;from pathlib import Path;from cryptography.fernet import Fernet;from platform_backend.modules.vps.repository import Store;from platform_backend.app import create_app;p=Path(tempfile.mkdtemp());s=Store('sqlite:///'+str(p/'qa.db'),Fernet.generate_key(),p);assert create_app(s,'offline-test-control-token');s.engine.dispose()")
        images.update({r: tag for r in backend})
    node.put(Path(instance_remote.__file__), root + '/rollout.py')
    return images


def schedule(node, root, run_id, audit, host_id, recovery):
    argv = ['systemd-run', '--unit=platform-cli-' + run_id + '-apply', '--on-active=20s',
            '/usr/bin/python3', root + '/rollout.py', root, 'apply']
    if recovery:
        node.command(*argv)
        return {'mode': 'ssh-recovery', 'hostJournal': root}
    if not audit:
        raise ClientError('No local API credential. Configure instance access or use --recovery for an SSH recovery rollout.')
    response = audit.post('/api/v1/vps/' + host_id + '/commands', json={
        'argv': argv, 'timeoutSeconds': 60, 'maxOutputBytes': 4096},
        headers={'Idempotency-Key': 'platform-cli-' + run_id + '-' + host_id})
    response.raise_for_status()
    return {'mode': 'api', 'operationId': response.json()['data']['id']}


def wait_applied(node, item, topology, address, save):
    deadline = time.monotonic() + 600
    while True:
        try:
            status = json.loads(node.read(item['root'] + '/state.json'))
        except FileNotFoundError:
            status = {'state': 'prepared'}
        item['status'] = status; save()
        if status['state'] in ('applied', 'committed'): break
        if status['state'] == 'rolled-back': raise ClientError('Rollout was rolled back')
        if time.monotonic() > deadline: raise ClientError('Rollout did not finish; independent rollback timer retained')
        time.sleep(3)
    if status.get('indexHash') and public_index(topology.url, address) != status['indexHash']:
        raise ClientError('Public ingress serves another UI artifact')


def finish(nodes, receipt, save, state, profile=None):
    for address, item in receipt['hosts'].items():
        if (item['status']['state'] != 'committed' or 'cacheEnabled' in receipt
                or receipt.get('syncDatabaseEndpoint')):
            item['status'] = json.loads(nodes[address].command('python3', item['root'] + '/rollout.py', item['root'], 'confirm'))
            save()
    # Persist only a configuration all selected hosts have confirmed. Resume
    # repeats this safely after an interrupted local profile write.
    if 'cacheEnabled' in receipt:
        if profile is None:
            raise ClientError('Cache rollout requires the local access profile')
        profile.data['configuration'] = instance_remote.cache_environment(
            profile.configuration(), receipt['cacheEnabled'])
        profile.save()
    receipt['state'] = 'committed'; save()
    state.setdefault('componentCommits', {})[receipt['component']] = receipt['source']
    if receipt['component'] == 'all': state['commit'] = receipt['source']


def resume(args, topology, state, profile):
    directory = args.config_dir / 'rollouts' / topology.name
    if args.rollout == 'latest':
        candidates = sorted(directory.glob('*.json'))
        if not candidates: raise ClientError('No saved rollout exists')
        history = candidates[-1]
    else:
        if Path(args.rollout).name != args.rollout: raise ClientError('Invalid rollout ID')
        history = directory / (args.rollout + '.json')
    receipt = json.loads(history.read_text())
    if not receipt['hosts'] or any(not item.get('requesting') for item in receipt['hosts'].values()):
        raise ClientError('Rollout was not scheduled; start a new redeploy')
    save = lambda: private_write(history, json.dumps(receipt, indent=2) + '\n')
    with profile.connect(list(receipt['hosts']), pins=state.get('pins')) as nodes:
        for address, item in receipt['hosts'].items():
            wait_applied(nodes[address], item, topology, address, save)
        finish(nodes, receipt, save, state, profile)
    print('Resumed ' + receipt['id'] + '; source ' + receipt['source'] + '; receipt: ' + str(history))
    return receipt


def redeploy(args, topology, state, profile, source, archive):
    component = args.component
    cache_setting = getattr(args, 'cache_enabled', None)
    if cache_setting is not None and component != 'api':
        raise ClientError('--cache-enabled requires --component api')
    cache_enabled = cache_setting == 'true' if cache_setting is not None else None
    sync_database = getattr(args, 'sync_database_endpoint', False)
    if sync_database and (component not in instance_remote.DATABASE_SYNC_ROLES or cache_enabled is not None):
        raise ClientError('--sync-database-endpoint requires one supported worker component')
    addresses = list(dict.fromkeys(args.on or (topology.replicas if component in ('ui', 'api', 'vpn') else topology.service_hosts)))
    if not addresses or set(addresses) - set(topology.hosts):
        raise ClientError('--on must select VPS addresses from this installation')
    api_host = topology.replicas[0]
    connected = list(dict.fromkeys([*addresses, *([] if args.recovery else [api_host])]))
    run_id = datetime.now(UTC).strftime('%Y%m%d%H%M%S') + '-' + uuid4().hex[:8]
    runtime_id = profile.data.get('runtimeId') or 'ctl-' + hashlib.sha256(topology.name.encode()).hexdigest()[:16]
    live = '/var/lib/platform-agent/data-runtime/instances/' + runtime_id
    history = args.config_dir / 'rollouts' / topology.name / (run_id + '.json')
    receipt = {'id': run_id, 'source': source, 'component': component, 'hosts': {}, 'state': 'preparing',
               'cliHelperHash': hashlib.sha256(Path(instance_remote.__file__).read_bytes()).hexdigest()}
    if cache_enabled is not None:
        receipt['cacheEnabled'] = cache_enabled
    if sync_database:
        receipt['syncDatabaseEndpoint'] = True
    save = lambda: private_write(history, json.dumps(receipt, indent=2) + '\n')
    save()
    with profile.connect(connected, pins=state.get('pins'), confirm=lambda host, key: input('Confirm SSH key ' + host + ' ' + key + ' [yes/no]: ') == 'yes') as nodes:
        # Prepare every target before mutating any running service.
        for address in addresses:
            node = nodes[address]
            placement = inspect_placement(node, live)
            roles = selected_roles(component, placement['services'])
            if 'api' in placement['services']:
                environment = placement['services']['api'].get('environment', {})
                profile.data['configuration'] = environment if isinstance(environment, dict) else dict(v.split('=', 1) for v in environment if '=' in v)
                profile.data['controlToken'] = profile.data['configuration'].get('PLATFORM_CONTROL_TOKEN') or profile.token()
                profile.save()
            if not roles: continue
            root = topology.root + '/cli-rollouts/' + run_id
            images = stage(node, root, archive, source, roles,
                           placement['services'].get('api', {}).get('image'))
            request = {'live': live, 'project': 'pd-' + runtime_id, 'source': source,
                'images': images, 'removeOverrides': args.remove_source_overrides,
                'uiUrl': ui_url(placement['services']['ui']) if 'ui' in roles else ''}
            if cache_enabled is not None:
                request.update(cacheEnabled=cache_enabled, installationRoot=topology.root)
            if sync_database:
                request.update(syncDatabaseEndpoint=True, installationRoot=topology.root)
            node.put(json.dumps(request), root + '/request.json')
            prepared = json.loads(node.command('python3', root + '/rollout.py', root, 'prepare'))
            receipt['hosts'][address] = {'root': root, 'prepared': prepared}
            save()
        if not receipt['hosts']:
            raise ClientError('No selected services exist on these VPS')
        receipt['state'] = 'prepared'; save()
        from contextlib import ExitStack
        with ExitStack() as stack:
            audit = None
            if not args.recovery and profile.token():
                port = stack.enter_context(nodes[api_host].forward('127.0.0.1', 8000))
                audit = stack.enter_context(httpx.Client(base_url='http://127.0.0.1:' + str(port),
                    headers={'Authorization': 'Bearer ' + profile.token()}, timeout=45, trust_env=False))
            for address, item in receipt['hosts'].items():
                node, root = nodes[address], item['root']
                item['requesting'] = True; save()
                try:
                    item['audit'] = schedule(node, root, run_id, audit,
                        state['hostsState'][address]['id'], args.recovery)
                    save()
                    wait_applied(node, item, topology, address, save)
                except BaseException:
                    receipt['state'] = 'needs_attention'; save()
                    # No blind resubmission. The independent timer owns uncertain changes.
                    raise
            # Keep all rollback timers armed until every selected host passed.
            finish(nodes, receipt, save, state, profile)
    print('Deployed ' + source + ' (' + component + '); receipt: ' + str(history))
    return receipt
