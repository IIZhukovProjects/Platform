"""One-command image rollout using local access and fresh live placement."""

import hashlib
import json
import os
import re
import subprocess
import tarfile
import tempfile
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, UTC
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlsplit

import httpx
from .client import ClientError, private_write
from . import instance_remote


def registry_profile(profile):
    try:
        value = profile.data['registryPull']
        if not isinstance(value, dict) or set(value)-{'registry', 'credentialsFile', 'caFile', 'applied'}:
            raise ValueError()
        instance_remote.registry_environment({}, value['registry'])
        data = {}
        for kind, field in (('credentials', 'credentialsFile'), ('ca', 'caFile')):
            path = Path(value[field]).expanduser()
            if not path.is_absolute(): path = profile.path.parent/path
            data[kind], _ = instance_remote.registry_file(path, private=kind == 'credentials',
                owner={0, os.geteuid()}, limit=instance_remote.REGISTRY_FILES[kind][2])
        instance_remote.registry_material(data['credentials'], data['ca'])
        manifest = {'server': value['registry'], **{key+'Hash': hashlib.sha256(raw).hexdigest() for key, raw in data.items()}}
        return manifest, data
    except Exception:
        raise ClientError('Configure the private local profile registryPull file references and public CA') from None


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


def ui_image_identity(rows, source, expected_id=None):
    expected_ids = (expected_id,) if isinstance(expected_id, str) else expected_id
    if (len(rows) != 1 or rows[0].get('Architecture') != 'amd64' or rows[0].get('Os') != 'linux'
            or (rows[0].get('Config', {}).get('Labels') or {}).get('platform.source') != source
            or not re.fullmatch(r'sha256:[a-f0-9]{64}', rows[0].get('Id', ''))
            or expected_ids is not None and rows[0]['Id'] not in expected_ids):
        raise ClientError('UI image architecture, source or identity does not match')
    return rows[0]['Id']


def ui_archive_identities(path, source, identity, tag):
    """Prove one runtime image across classic Docker and containerd OCI IDs."""
    try:
        def require(condition):
            if not condition:
                raise ValueError('Invalid UI image graph')

        require(path.stat().st_size <= 256 * 1024**2)
        with tarfile.open(path) as saved:
            members = saved.getmembers()
            files = [member for member in members if member.isfile()]
            require(len(members) <= 4096 and len({m.name for m in files}) == len(files)
                    and all((m.isdir() or m.isfile()) and not m.name.startswith('/')
                            and '..' not in Path(m.name).parts for m in members))

            def read(name):
                member = saved.getmember(name)
                require(member.isfile() and member.size <= 1024**2)
                return saved.extractfile(member).read()

            def blob(descriptor, *, document=True):
                digest, size = descriptor['digest'], descriptor['size']
                require(re.fullmatch(r'sha256:[a-f0-9]{64}', digest)
                        and type(size) is int and 0 <= size <= 128 * 1024**2)
                member = saved.getmember('blobs/sha256/' + digest[7:])
                require(member.isfile() and member.size == size)
                with saved.extractfile(member) as stream:
                    require(hashlib.file_digest(stream, 'sha256').hexdigest() == digest[7:])
                return json.loads(read(member.name)) if document else None

            manifest = json.loads(read('manifest.json'))
            require(len(manifest) == 1 and manifest[0]['RepoTags'] == [tag])
            entry = manifest[0]
            config_raw = read(entry['Config'])
            config_id = 'sha256:' + hashlib.sha256(config_raw).hexdigest()
            config = json.loads(config_raw)
            require(config['os'] == 'linux' and config['architecture'] == 'amd64'
                    and config['config']['Labels']['platform.source'] == source
                    and config['rootfs']['type'] == 'layers'
                    and len(config['rootfs']['diff_ids']) == len(entry['Layers'])
                    and all(re.fullmatch(r'sha256:[a-f0-9]{64}', d) for d in config['rootfs']['diff_ids']))
            if 'index.json' not in saved.getnames():
                require(identity == config_id)
                for name, digest in zip(entry['Layers'], config['rootfs']['diff_ids']):
                    member = saved.getmember(name)
                    require(member.isfile() and member.size <= 128 * 1024**2)
                    with saved.extractfile(member) as stream:
                        require(hashlib.file_digest(stream, 'sha256').hexdigest() == digest[7:])
                return [config_id]

            index = json.loads(read('index.json'))
            require(index['schemaVersion'] == 2 and index['mediaType'] == 'application/vnd.oci.image.index.v1+json'
                    and len(index['manifests']) == 1)
            root = index['manifests'][0]
            require(root['annotations']['io.containerd.image.name'] == 'docker.io/library/' + tag
                    and root['annotations']['org.opencontainers.image.ref.name'] == source
                    and root['mediaType'] in ('application/vnd.oci.image.index.v1+json',
                        'application/vnd.oci.image.manifest.v1+json'))
            document = blob(root)
            require(document['schemaVersion'] == 2 and document['mediaType'] == root['mediaType'])
            if root['mediaType'] == 'application/vnd.oci.image.index.v1+json':
                require('config' not in document and 'layers' not in document)
                children = document['manifests']
            else:
                require('manifests' not in document)
                children = [root]
            require(isinstance(children, list))
            require(1 <= len(children) <= 5)
            runtime = [d for d in children if d is root or d.get('platform') == {'os': 'linux', 'architecture': 'amd64'}]
            require(len(runtime) == 1)
            runtime = runtime[0]
            require(runtime['mediaType'] == 'application/vnd.oci.image.manifest.v1+json')
            image = document if runtime is root else blob(runtime)
            require('manifests' not in image and image['schemaVersion'] == 2 and image['mediaType'] == runtime['mediaType']
                    and image['config']['mediaType'] == 'application/vnd.oci.image.config.v1+json'
                    and image['config']['digest'] == config_id
                    and entry['Config'] == 'blobs/sha256/' + config_id[7:]
                    and entry['Layers'] == ['blobs/sha256/' + d['digest'][7:] for d in image['layers']])
            blob(image['config'])
            for layer in image['layers']:
                require(layer['mediaType'] in ('application/vnd.oci.image.layer.v1.tar+gzip',
                    'application/vnd.oci.image.layer.v1.tar', 'application/vnd.docker.image.rootfs.diff.tar.gzip'))
                blob(layer, document=False)
            for child in children:
                if child is runtime:
                    continue
                require(child['platform'] == {'os': 'unknown', 'architecture': 'unknown'}
                        and child['mediaType'] == 'application/vnd.oci.image.manifest.v1+json'
                        and child['annotations']['vnd.docker.reference.type'] == 'attestation-manifest'
                        and child['annotations']['vnd.docker.reference.digest'] == runtime['digest'])
                attestation = blob(child)
                attestation_config = blob(attestation['config'])
                require(attestation_config['os'] == attestation_config['architecture'] == 'unknown'
                        and 1 <= len(attestation['layers']) <= 4)
                for layer in attestation['layers']:
                    require(layer['mediaType'] == 'application/vnd.in-toto+json')
                    statement = blob(layer)
                    require(statement['_type'] in ('https://in-toto.io/Statement/v0.1', 'https://in-toto.io/Statement/v1')
                            and statement['subject'] == [{'name': 'pkg:docker/platform-install-ui@' + source
                                + '?platform=linux%2Famd64', 'digest': {'sha256': runtime['digest'][7:]}}])
            identities = sorted({config_id, root['digest'], runtime['digest']})
            require(identity in identities)
            return identities
    except (OSError, tarfile.TarError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
        raise ClientError('Local UI archive must contain only the selected image') from None


@contextmanager
def build_ui_locally(archive, source):
    with tempfile.TemporaryDirectory(prefix='platform-ui-build-') as directory:
        root = Path(directory)
        with tarfile.open(archive, 'r:gz') as source_tar:
            source_tar.extractall(root / 'source', filter='data')
        tag = 'platform-install-ui:' + source
        subprocess.run(['docker', 'build', '--platform=linux/amd64', '--label', 'platform.source=' + source,
                        '-t', tag, str(root / 'source/frontend')], check=True, timeout=1200)
        identity = ui_image_identity(json.loads(subprocess.check_output(
            ['docker', 'image', 'inspect', tag], timeout=30)), source)
        image = root / 'ui-image.tar'
        image.touch(mode=0o600)
        subprocess.run(['docker', 'image', 'save', '--output', str(image), tag], check=True, timeout=300)
        os.chmod(image, 0o600)
        identities = ui_archive_identities(image, source, identity, tag)
        with image.open('rb') as stream:
            checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
        yield dict(path=image, imageId=identity, imageIds=identities, tag=tag, sha256=checksum, platform='linux/amd64')


def running_worker_base(node, project, role):
    if role not in ('vps', 'projects', 'data-access', 'data-infra', 'delivery', 'documentation'):
        raise ClientError('Incremental base requires one supported non-VPN worker')
    ids = node.command('docker', 'ps', '-q', '--no-trunc', '--filter',
        'label=com.docker.compose.project=' + project, '--filter',
        'label=com.docker.compose.service=' + role).split()
    if len(ids) != 1 or not re.fullmatch(r'[a-f0-9]{64}', ids[0]):
        raise ClientError('Expected one uniquely running worker')
    template = '{"id":{{json .Id}},"image":{{json .Image}},"running":{{json .State.Running}},"labels":{{json .Config.Labels}}}'
    row = json.loads(node.command('docker', 'inspect', ids[0], '--format', template))
    labels = row.get('labels') or {}
    if (row.get('id') != ids[0] or row.get('running') is not True
            or not re.fullmatch(r'sha256:[a-f0-9]{64}', row.get('image', ''))
            or labels.get('com.docker.compose.project') != project
            or labels.get('com.docker.compose.service') != role):
        raise ClientError('Running worker identity differs')
    return {'id': row['id'], 'image': row['image']}


def stage(node, root, archive, source, roles, api_image=None, *, ui_image=None, worker_image=None):
    if ui_image is not None and roles != ['ui']:
        raise ClientError('Local image staging requires UI only')
    node.command('mkdir', '-p', '-m', '0700', root)
    if ui_image is None:
        node.put(archive, root + '/source.tgz')
        expected = hashlib.sha256(archive.read_bytes()).hexdigest()
        node.command('sha256sum', '-c', '-', stdin=(expected + '  ' + root + '/source.tgz\n').encode())
        node.command('mkdir', '-p', root + '/source')
        node.command('tar', '--no-same-owner', '-xzf', root + '/source.tgz', '-C', root + '/source')
    images = {}
    if 'ui' in roles:
        tag = 'platform-install-ui:' + source
        if ui_image is None:
            print('Building UI image', flush=True)
            node.command('env', 'DOCKER_BUILDKIT=0', 'docker', 'build', '--memory=1g', '--cpu-quota=100000', '--label', 'platform.source=' + source,
                         '-t', tag, root + '/source/frontend', timeout=1200)
        else:
            node.put(ui_image['path'], root + '/ui-image.tar')
            node.command('sha256sum', '-c', '-', stdin=(ui_image['sha256'] + '  ' + root + '/ui-image.tar\n').encode())
            node.command('docker', 'image', 'load', '--input', root + '/ui-image.tar', timeout=600)
            tag = ui_image_identity(json.loads(node.command('docker', 'image', 'inspect', ui_image['tag'])),
                                    source, ui_image.get('imageIds', [ui_image['imageId']]))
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
        worker_paths = {'vps': 'vps', 'projects': 'projects', 'data-access': 'data_access',
                        'data-infra': 'data_infra', 'delivery': 'delivery', 'documentation': 'documentation'}
        worker = worker_paths.get(backend[0]) if len(backend) == 1 and worker_image else None
        if backend == ['api'] and api_image or worker:
            base_image = worker_image if worker else api_image
            base = node.command('docker', 'image', 'inspect', base_image, '--format', '{{.Id}}').strip()
            if not re.fullmatch(r'sha256:[a-f0-9]{64}', base):
                raise ClientError('Expected immutable backend base image')
            paths = ['agent/pyproject.toml', 'backend/pyproject.toml']
            if worker:
                paths.append('backend/workers/' + worker + '/pyproject.toml')
            script = 'import hashlib,json,pathlib;print(json.dumps({p:hashlib.sha256(pathlib.Path("/app",p).read_bytes()).hexdigest() for p in '+repr(paths)+'}))'
            try:
                previous = json.loads(node.command('docker', 'run', '--rm', '--network=none',
                    '--entrypoint=python', base, '-c', script))
            except ClientError:
                previous = {}
            current = {p: hashlib.sha256(node.read(root + '/source/' + p)).hexdigest() for p in paths}
            same = previous == current
            print('Reusing ' + (backend[0] if worker else 'API') + ' base; '
                  + ('dependencies unchanged' if same else 'resolving changed dependencies'), flush=True)
            build = ['--build-arg', 'BASE_IMAGE=' + base, '--build-arg',
                'DEPENDENCY_OPTIONS=' + ('--no-deps' if same else '')]
            if worker:
                build += ['--build-arg', 'WORKER_DIRECTORY=' + worker]
            build += ['-f', root + '/source/deploy/installation/'
                      + ('worker-update.Dockerfile' if worker else 'api-update.Dockerfile')]
        node.command('env', 'DOCKER_BUILDKIT=0', 'docker', 'build', '--memory=1g', '--cpu-quota=100000', '--label', 'platform.source=' + source,
            '-t', tag, *build, root + '/source', timeout=1800)
        node.command('docker', 'run', '--rm', '--network=none', '--memory=768m',
            '--tmpfs', '/tmp:rw,size=64m', '--env', 'PLATFORM_TRACING_ENABLED=false', tag,
            'python', '-c', "import tempfile;from pathlib import Path;from cryptography.fernet import Fernet;from platform_backend.modules.vps.repository import Store;from platform_backend.app import create_app;p=Path(tempfile.mkdtemp());s=Store('sqlite:///'+str(p/'qa.db'),Fernet.generate_key(),p);assert create_app(s,'offline-test-control-token');s.engine.dispose()")
        if worker:
            module = 'platform_' + worker + '_worker.main'
            node.command('docker', 'run', '--rm', '--network=none', '--memory=256m',
                tag, 'python', '-c', 'import importlib;importlib.import_module(' + repr(module) + ')')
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
        if status['state'] == 'aborted': raise ClientError('Rollout aborted before owned runtime changes')
        if status['state'] == 'needs_attention': raise ClientError('Compose outcome requires attention; inspect the saved rollout receipt')
        if time.monotonic() > deadline:
            if item.get('prepared', {}).get('rollbackTimer') is False:
                raise ClientError('Rollout did not finish. No rollback timer. Inspect the receipt and use instance resume.')
            raise ClientError('Rollout did not finish; independent rollback timer retained')
        time.sleep(3)
    if status.get('indexHash') and public_index(topology.url, address) != status['indexHash']:
        raise ClientError('Public ingress serves another UI artifact')


def finish(nodes, receipt, save, state, profile=None):
    for address, item in receipt['hosts'].items():
        if (item['status']['state'] != 'committed' or 'cacheEnabled' in receipt
                or receipt.get('syncDatabaseEndpoint') or receipt.get('registryPull')):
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
    if receipt.get('registryPull'):
        if profile is None:
            raise ClientError('Registry rollout requires the local access profile')
        profile.data['registryPull']['applied'] = receipt['registryPull']
        profile.save()
    receipt['state'] = 'committed'; save()
    if not receipt.get('configurationOnly'):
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
    with profile.connect(list(receipt['hosts']), pins=state.get('pins'), jump=getattr(topology, 'jump', '')) as nodes:
        for address, item in receipt['hosts'].items():
            wait_applied(nodes[address], item, topology, address, save)
        finish(nodes, receipt, save, state, profile)
    print(('Configured; code unchanged; helper ' + receipt['cliSource'] if receipt.get('configurationOnly')
           else 'Resumed ' + receipt['id'] + '; source ' + receipt['source']) + '; receipt: ' + str(history))
    return receipt


def redeploy(args, topology, state, profile, source, archive, *, helper=None):
    component = args.component
    disable_timer = getattr(args, 'no_auto_rollback', False)
    registry_input = None
    configure_registry = getattr(args, 'configure_registry_pull', False)
    if configure_registry:
        if (component != 'vps' or getattr(args, 'configuration_only', False) or args.recovery
                or args.remove_source_overrides or getattr(args, 'sync_database_endpoint', False)):
            raise ClientError('--configure-registry-pull requires an audited VPS-worker image rollout without mount changes')
    raw_scope = getattr(args, 'observability_reconcile_vps_ids', None)
    reconcile_scope = None
    if raw_scope is not None:
        if component != 'vps' or getattr(args, 'configuration_only', False):
            raise ClientError('--observability-reconcile-vps-ids requires a VPS-worker code rollout')
        reconcile_scope = raw_scope.split(',') if raw_scope else []
        try:
            instance_remote.observability_scope(reconcile_scope)
        except (ValueError, TypeError):
            raise ClientError('Use distinct comma-separated VPS IDs; an empty value disables host reconciliation') from None
    build_locally = getattr(args, 'build_locally', False)
    if build_locally and component != 'ui':
        raise ClientError('--build-locally requires --component ui')
    cache_setting = getattr(args, 'cache_enabled', None)
    if cache_setting is not None and component != 'api':
        raise ClientError('--cache-enabled requires --component api')
    cache_enabled = cache_setting == 'true' if cache_setting is not None else None
    sync_database = getattr(args, 'sync_database_endpoint', False)
    if sync_database and (component not in instance_remote.DATABASE_SYNC_ROLES or cache_enabled is not None):
        raise ClientError('--sync-database-endpoint requires one supported worker component')
    addresses = list(dict.fromkeys(args.on or (topology.replicas if component in ('ui', 'api', 'vpn') else topology.service_hosts)))
    configuration_only = getattr(args, 'configuration_only', False)
    if configuration_only and (not sync_database or len(addresses) != 1 or build_locally
            or cache_setting is not None or args.remove_source_overrides or helper is None):
        raise ClientError('--configuration-only requires one worker/VPS, --sync-database-endpoint and committed helper only')
    if not addresses or set(addresses) - set(topology.hosts):
        raise ClientError('--on must select VPS addresses from this installation')
    if disable_timer and len(addresses) != 1:
        raise ClientError('--no-auto-rollback requires a single target. Select one host with --on.')
    if configure_registry and len(addresses) != 1:
        raise ClientError('--configure-registry-pull requires exactly one selected VPS')
    if configure_registry:
        registry_input = registry_profile(profile)
    api_host = topology.replicas[0]
    connected = list(dict.fromkeys([*addresses, *([] if args.recovery else [api_host])]))
    run_id = datetime.now(UTC).strftime('%Y%m%d%H%M%S') + '-' + uuid4().hex[:8]
    runtime_id = profile.data.get('runtimeId') or 'ctl-' + hashlib.sha256(topology.name.encode()).hexdigest()[:16]
    live = '/var/lib/platform-agent/data-runtime/instances/' + runtime_id
    history = args.config_dir / 'rollouts' / topology.name / (run_id + '.json')
    receipt = {'id': run_id, 'source': source, 'component': component, 'hosts': {}, 'state': 'preparing',
               'cliHelperHash': hashlib.sha256(Path(helper or instance_remote.__file__).read_bytes()).hexdigest()}
    if disable_timer:
        receipt['rollbackTimer'] = False
        print(f'Warning: {run_id} has no automatic rollback timer. '
              f'After interruption check the rollout and use platform instance resume {topology.name} {run_id}.',
              flush=True)
    if configuration_only:
        receipt.update(configurationOnly=True, codeUpdated=False, cliSource=receipt.pop('source'))
    if cache_enabled is not None:
        receipt['cacheEnabled'] = cache_enabled
    if reconcile_scope is not None:
        receipt['observabilityReconcileVpsIds'] = reconcile_scope
    if sync_database:
        receipt['syncDatabaseEndpoint'] = True
    if registry_input is not None:
        receipt['registryPull'] = registry_input[0]
    save = lambda: private_write(history, json.dumps(receipt, indent=2) + '\n')
    save()
    local_build = build_ui_locally(archive, source) if build_locally else nullcontext(None)
    with local_build as ui_image, profile.connect(connected, pins=state.get('pins'), jump=getattr(topology, 'jump', ''), confirm=lambda host, key: input('Confirm SSH key ' + host + ' ' + key + ' [yes/no]: ') == 'yes') as nodes:
        if ui_image is not None:
            receipt['localBuild'] = {key: ui_image[key] for key in ('imageId', 'imageIds', 'sha256', 'platform')}
            save()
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
            options = {'ui_image': ui_image} if ui_image is not None else {}
            base_containers = {}
            if not configuration_only and len(roles) == 1 and roles[0] in ('vps', 'projects', 'data-access', 'data-infra', 'delivery', 'documentation'):
                proof = running_worker_base(node, 'pd-' + runtime_id, roles[0])
                options['worker_image'] = proof['image']
                base_containers[roles[0]] = proof
            if configuration_only:
                node.command('mkdir', '-p', '-m', '0700', root)
                node.put(helper, root + '/rollout.py')
                images = {component: '@current'}
            else:
                images = stage(node, root, archive, source, roles,
                               placement['services'].get('api', {}).get('image'), **options)
            request = {'live': live, 'project': 'pd-' + runtime_id, 'source': source,
                'images': images, 'removeOverrides': args.remove_source_overrides,
                'uiUrl': ui_url(placement['services']['ui']) if 'ui' in roles else ''}
            if disable_timer:
                request['rollbackTimer'] = False
            if base_containers:
                request['baseContainers'] = base_containers
            if configuration_only:
                request.update(configurationOnly=True, cliSource=request.pop('source'))
            if cache_enabled is not None:
                request.update(cacheEnabled=cache_enabled, installationRoot=topology.root)
            if reconcile_scope is not None:
                request['observabilityReconcileVpsIds'] = reconcile_scope
            if sync_database:
                request.update(syncDatabaseEndpoint=True, installationRoot=topology.root)
            if registry_input is not None:
                manifest, data = registry_input
                for kind, raw in data.items():
                    node.put(raw, root+'/registry-input-'+kind, 0o600)
                request.update(registryPull=manifest, installationRoot=topology.root)
            node.put(json.dumps(request), root + '/request.json')
            prepared = json.loads(node.command('python3', root + '/rollout.py', root, 'prepare'))
            if disable_timer and prepared.get('rollbackTimer') is not False:
                raise ClientError('Remote helper did not acknowledge --no-auto-rollback. No apply scheduled.')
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
                    # The saved receipt retains the last verified rollout state.
                    raise
            # Keep all rollback timers armed until every selected host passed.
            finish(nodes, receipt, save, state, profile)
    print(('Configured ' + component + '; code unchanged; helper ' if configuration_only else 'Deployed ') + source
          + (' (' + component + ')' if not configuration_only else '') + '; receipt: ' + str(history))
    return receipt
