"""Add/remove one existing VPS's API/UI pair without rebuilding Platform."""

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import datetime, UTC
import hashlib
import json
import math
from pathlib import Path
import subprocess
import tempfile
import shutil
import stat
import time
from uuid import uuid4

import httpx

from .client import ClientError, private_write
from .instance_update import schedule, wait_applied


def placement(args, topology):
    source, target = args.source, args.address
    if source not in topology.replicas or target not in topology.hosts or source == target:
        raise ClientError('Select a healthy existing source replica and a different existing VPS')
    if args.replica_action == 'add' and target in topology.replicas:
        raise ClientError('Replica already exists; use instance redeploy to update it')
    if args.replica_action == 'remove' and (target not in topology.replicas or len(topology.replicas) < 2):
        raise ClientError('Select an existing replica and retain at least one other replica')
    return source, target


def ingress_spec(pool, target_id, ui_port, *, enabled):
    """Change only this VPS in Platform UI/public-object backend pools."""
    result = deepcopy(pool['spec'])
    found = False
    for backend in result['backends']:
        if backend['id'] not in ('platform-ui', 'platform-public-s3'):
            continue
        found = found or backend['id'] == 'platform-ui'
        replicas = backend['replicas']
        wanted = ui_port if backend['id'] == 'platform-ui' else 8000
        other = [r for r in replicas if r['vpsId'] != target_id]
        if not any(r.get('state', 'ready') == 'ready' for r in other):
            raise ClientError('Ingress must retain another ready Platform replica')
        previous = next((r for r in replicas if r['vpsId'] == target_id), None)
        if previous and previous['port'] != wanted:
            raise ClientError('Existing ingress endpoint requires explicit reconciliation')
        if enabled:
            backend['replicas'] = other + [{**(previous or {'id': target_id + '-' + backend['id'], 'vpsId': target_id,
                'port': wanted, 'weight': 1}), 'state': 'ready'}]
        else:
            backend['replicas'] = other + ([{**previous, 'state': 'draining'}] if previous else [])
    if not found:
        raise ClientError('Platform UI ingress backend is missing')
    return result


def traffic(api, target_id, ui_port, *, enabled, record=lambda value: None):
    pools = api.request('GET', '/traffic/pools')
    matches = [p for p in pools if p['spec']['name'] == 'Platform ingress']
    if len(matches) != 1:
        raise ClientError('Expected exactly one Platform ingress pool')
    before = matches[0]
    spec = ingress_spec(before, target_id, ui_port, enabled=enabled)
    path = '/traffic/pools/' + before['id']
    change = {'id': before['id'], 'before': before['spec'], 'after': spec}
    record(change)
    if spec != before['spec']:
        after = api.request('PUT', path, {'revision': before['revision'], 'spec': spec})
    else:
        after = before
    for deployment in api.request('GET', path + '/deployments'):
        api.wait({'data': {'id': deployment['operationId']}}, 'operations')
    return change


def restore_traffic(api, change):
    path = '/traffic/pools/' + change['id']
    current = api.request('GET', path)
    if current['spec'] == change['before']:
        return
    if current['spec'] != change['after']:
        raise ClientError('Ingress changed concurrently; keep runtime and reconcile the saved receipt')
    api.request('PUT', path, {'revision': current['revision'], 'spec': change['before']})
    for item in api.request('GET', path + '/deployments'):
        api.wait({'data': {'id': item['operationId']}}, 'operations')


def helpers(repo, commit, directory):
    if commit and (not isinstance(commit, str) or commit.startswith('-') or any(c.isspace() for c in commit)):
        raise ClientError('Expected a Git commit or ref, not an option')
    def git(*args, check=True):
        try:
            return subprocess.run(['git', '-C', str(repo), *args], check=check,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.CalledProcessError):
            raise ClientError('Cannot resolve or fetch the selected CLI helper revision') from None
    if not commit:
        git('fetch', '--', 'origin', 'refs/heads/main')
        selected = 'FETCH_HEAD'
    else:
        selected = commit
        known = git('rev-parse', '--verify', '--quiet', '--end-of-options', selected + '^{commit}', check=False)
        if known.returncode:
            git('fetch', '--', 'origin', selected)
            selected = 'FETCH_HEAD'
    sha = git('rev-parse', '--verify', '--end-of-options', selected + '^{commit}').stdout.decode().strip()
    if len(sha) != 40 or any(c not in '0123456789abcdef' for c in sha):
        raise ClientError('Expected an immutable helper revision')
    result = {}
    for name in ('instance_remote.py', 'instance_replica_remote.py', 'instance_host_observer.py', 'instance_mesh_relay.py'):
        try:
            raw = subprocess.check_output(['git', '-C', str(repo), 'show', sha + ':cli/src/platform_cli/' + name], stderr=subprocess.DEVNULL)
        except (OSError, subprocess.CalledProcessError):
            raise ClientError('Selected revision must include both committed replica CLI helpers and the host-observer proof') from None
        file = Path(directory) / ('rollout.py' if name == 'instance_replica_remote.py' else name)
        private_write(file, raw.decode())
        result[file.name] = file
    return sha, result


IMAGE_TRANSFER_TIMEOUT = 7200


@contextmanager
def preparation_progress(receipt, save):
    def checkpoint(stage, **values):
        # Only stage names, immutable image IDs and byte counts belong here.
        # Never persist an argv, capsule, environment or server error body.
        receipt['preparation'] = {'stage': stage, 'updatedAt': datetime.now(UTC).isoformat(), **values}
        save()
    try:
        yield checkpoint
    except BaseException:
        if receipt['state'] == 'preparing':
            receipt['state'] = 'needs_attention'
            receipt.setdefault('preparation', {})['outcome'] = 'unknown'
            save()
        raise


def transfer_image(source, target, root, image, temporary, *, progress=None, timeout=IMAGE_TRANSFER_TIMEOUT):
    if not image.startswith('sha256:') or len(image) != 71:
        raise ClientError('Source image is not immutable')
    if not math.isfinite(timeout) or timeout <= 0:
        raise ClientError('Expected a finite positive image transfer timeout')
    remote = root + '/' + image[7:] + '.tar'
    deadline = time.monotonic() + timeout

    def remaining(cap=None):
        value = deadline - time.monotonic()
        if value <= 0:
            raise ClientError('Image transfer timed out; remote outcome is unknown; inspect the saved rollout receipt before retrying')
        return min(cap, value) if cap else value

    last_progress = None
    last_reported = 0

    def report(stage, transferred=None, total=None):
        nonlocal last_progress, last_reported
        now = time.monotonic()
        if progress and (stage != last_progress or transferred == total or now - last_reported >= 1):
            values = {'image': image}
            if transferred is not None:
                values.update(bytesTransferred=transferred, totalBytes=total)
            progress(stage, **values)
            last_progress, last_reported = stage, now

    report('export')
    source.command('docker', 'image', 'save', '--output', remote, image, timeout=remaining(600))
    source.command('chmod', '0600', remote, timeout=remaining(1800))
    path = Path(temporary) / (image[7:] + '.tar')
    # SFTP streams the archive; never hold a control-plane image in memory.
    report('download')
    with source.sftp(timeout=remaining()) as sftp, sftp.open(remote, 'rb') as stream, path.open('wb') as output:
        path.chmod(0o600)
        before = stream.stat()  # FSTAT the open handle, not a second pathname.
        size, mode = getattr(before, 'st_size', None), getattr(before, 'st_mode', None)
        if type(size) is not int or size <= 0 or type(mode) is not int or not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
            raise ClientError('Source image archive is not a private regular file with a known size')
        for offset in range(0, size, 1024 * 1024):
            length = min(1024 * 1024, size - offset)
            blocks = iter(stream.readv([(offset, length)], max_concurrent_prefetch_requests=32))
            block = next(blocks, b'')
            if len(block) != length or next(blocks, None) is not None:
                raise ClientError('Source image archive returned a short or unexpected read')
            output.write(block)
            report('download', offset + length, size)
        after = stream.stat()
        if (after.st_size, after.st_mode, getattr(after, 'st_mtime', None)) != (size, mode, getattr(before, 'st_mtime', None)):
            raise ClientError('Source image archive changed during transfer')
    with path.open('rb') as stream:
        checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
    report('upload', 0, size)
    target.put(path, remote, timeout=remaining(), progress=lambda count: report('upload', count, size))
    report('checksum')
    target.command('sha256sum', '-c', '-', stdin=(checksum + '  ' + remote + '\n').encode(), timeout=remaining(1800))
    report('load')
    target.command('docker', 'image', 'load', '--input', remote, timeout=remaining(600))
    report('verify')
    row, = json.loads(target.command('docker', 'image', 'inspect', image, timeout=remaining(1800)))
    if row['Id'] != image:
        raise ClientError('Transferred image differs')
    report('cleanup')
    source.command('rm', '--', remote, timeout=remaining(1800))
    target.command('rm', '--', remote, timeout=remaining(1800))
    report('complete')


def run(args, topology, state, profile, repo):
    from .instance import Control
    source_address, target_address = placement(args, topology)
    source, target = state['hostsState'][source_address], state['hostsState'][target_address]
    run_id = datetime.now(UTC).strftime('%Y%m%d%H%M%S') + '-' + uuid4().hex[:8]
    root = topology.root + '/cli-rollouts/' + run_id
    history = args.config_dir / 'rollouts' / topology.name / (run_id + '.json')
    receipt = {'id': run_id, 'kind': 'replica-placement', 'action': args.replica_action, 'sourceAddress': source_address,
        'targetAddress': target_address, 'root': root, 'state': 'preparing', 'codeUpdated': False}
    save = lambda: private_write(history, json.dumps(receipt, indent=2) + '\n')
    runtime_id = profile.data.get('runtimeId') or 'ctl-' + hashlib.sha256(topology.name.encode()).hexdigest()[:16]
    request = {'action': args.replica_action, 'project': 'pd-' + runtime_id,
        'live': '/var/lib/platform-agent/data-runtime/instances/' + runtime_id, 'installationRoot': topology.root,
        'source': source, 'target': target, 'apiMemory': args.api_memory, 'uiMemory': args.ui_memory,
        'apiCpu': args.api_cpus, 'uiCpu': args.ui_cpus, 'targetIsHub': target_address == topology.hub,
        'adoptRetiredRuntime': getattr(args, 'adopt_retired_runtime', False),
        'replaceRetiredConfiguration': getattr(args, 'replace_retired_configuration', False)}
    if request['replaceRetiredConfiguration'] and not request['adoptRetiredRuntime']:
        raise ClientError('--replace-retired-configuration requires --adopt-retired-runtime')
    if min(args.api_memory, args.ui_memory) < 64 * 1024**2 or min(args.api_cpus, args.ui_cpus) <= 0:
        raise ClientError('Explicit positive CPU and memory admission limits are required')
    with preparation_progress(receipt, save) as checkpoint, tempfile.TemporaryDirectory(prefix='platform-replica-') as temporary:
        checkpoint('helpers')
        revision, files = helpers(repo, args.commit, temporary)
        receipt['cliSource'] = revision
        receipt['helperHashes'] = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()}
        save()
        with profile.connect([source_address, target_address], pins=state.get('pins'), jump=topology.jump) as nodes:
            origin, destination = nodes[source_address], nodes[target_address]
            checkpoint('helper-upload')
            for node in (origin, destination):
                node.command('mkdir', '-p', '-m', '0700', root)
                for name, path in files.items():
                    node.put(path, root + '/' + name)
                node.put(json.dumps(request), root + '/request.json')
            checkpoint('capture')
            origin.command('python3', root + '/rollout.py', root, 'capture')
            raw = origin.read(root + '/export.json')
            capsule = json.loads(raw)
            environment = capsule['services']['api']['environment']
            canonical = profile.configuration()
            if any(not canonical.get(k) or canonical[k] != environment[k] for k in ('PLATFORM_ENCRYPTION_KEY', 'PLATFORM_CONTROL_TOKEN')):
                raise ClientError('Healthy source keys differ from the local installation profile')
            receipt.update(images={r: capsule['services'][r]['image'] for r in ('api', 'ui')},
                capsuleHash=hashlib.sha256(raw).hexdigest(), database=capsule['database'])
            save()
            request['capsuleHash'] = receipt['capsuleHash']
            destination.put(raw.decode(), root + '/capsule.json')
            destination.put(json.dumps(request), root + '/request.json')
            if args.replica_action == 'add':
                checkpoint('preflight')
                admission = json.loads(destination.command('python3', root + '/rollout.py', root, 'preflight'))
                needed = admission['requiredDisk']
                if shutil.disk_usage(temporary).free < needed:
                    raise ClientError('Insufficient local free disk for image staging and 2 GiB operational reserve')
                origin.command('python3', root + '/rollout.py', root, 'disk-check', str(needed))
                for image in admission['missingImages']:
                    transfer_image(origin, destination, root, image, temporary,
                        progress=lambda stage, **values: checkpoint('image-' + stage, **values))
            checkpoint('prepare')
            destination.command('python3', root + '/rollout.py', root, 'prepare')
            receipt['state'] = 'prepared'; save()
            checkpoint('prepared')
            ui_bind = capsule['services']['ui']['ports'][0]
            ui_port = int(ui_bind.split(':')[1]) if isinstance(ui_bind, str) else int(ui_bind['published'])
            with origin.forward('127.0.0.1', 8000) as forwarded, httpx.Client(base_url='http://127.0.0.1:' + str(forwarded),
                    headers={'Authorization': 'Bearer ' + environment['PLATFORM_CONTROL_TOKEN']}, timeout=45, trust_env=False) as http:
                api = Control(http, topology.name)
                def remember_ingress(change):
                    receipt['ingress'] = change; save()
                    destination.put(json.dumps(change), root + '/ingress.json')
                origin.command('python3', root + '/rollout.py', root, 'check-source')
                if args.replica_action == 'remove' and topology.domain:
                    receipt['ingress'] = traffic(api, target['id'], ui_port, enabled=False, record=remember_ingress); save()
                receipt['requesting'] = True; save()
                receipt['audit'] = schedule(destination, root, run_id, http, target['id'], False); save()
                item = {'root': root}
                try:
                    wait_applied(destination, item, topology, target_address, lambda: None)
                    origin.command('python3', root + '/rollout.py', root, 'check-source')
                    if args.replica_action == 'add' and topology.domain:
                        receipt['ingress'] = traffic(api, target['id'], ui_port, enabled=True, record=remember_ingress); save()
                    receipt['runtime'] = json.loads(destination.command('python3', root + '/rollout.py', root, 'confirm'))
                except BaseException:
                    receipt['state'] = 'needs_attention'; save()
                    # Preserve an uncertain runtime. Restore only a known ingress CAS;
                    # the independent host timer owns unconfirmed runtime recovery.
                    if args.replica_action == 'add' and receipt.get('ingress'):
                        restore_traffic(api, receipt['ingress'])
                    raise
            replicas = list(topology.replicas)
            if args.replica_action == 'add':
                replicas.append(target_address)
            else:
                replicas.remove(target_address)
            if state.get('worker_hosts') is None:
                state['worker_hosts'] = list(topology.worker_targets)
            if not state.get('builder_host'):
                state['builder_host'] = topology.builder_host or topology.replicas[0]
            state['replicas'] = replicas
            profile.data['configuration'] = capsule['canonical']
            profile.data['controlToken'] = capsule['canonical']['PLATFORM_CONTROL_TOKEN']
            profile.data['runtimeId'] = runtime_id
            profile.save()
            receipt['state'] = 'committed'; save()
    print('Replica ' + args.replica_action + ' committed; code unchanged; receipt: ' + str(history))
    return receipt


def resume(args, topology, state, profile, *, rollback=False):
    """Explicit recovery of an existing journal; never resubmit its apply."""
    from .instance import Control
    if Path(args.rollout).name != args.rollout:
        raise ClientError('Expected a saved rollout ID')
    history = args.config_dir / 'rollouts' / topology.name / (args.rollout + '.json')
    receipt = json.loads(history.read_text())
    if receipt.get('kind') != 'replica-placement' or not receipt.get('requesting'):
        raise ClientError('No scheduled replica placement to recover')
    save = lambda: private_write(history, json.dumps(receipt, indent=2) + '\n')
    source_address, target_address = receipt['sourceAddress'], receipt['targetAddress']
    root = receipt['root']
    with profile.connect([source_address, target_address], pins=state.get('pins'), jump=topology.jump) as nodes:
        origin, destination = nodes[source_address], nodes[target_address]
        capsule_raw = destination.read(root + '/capsule.json')
        if hashlib.sha256(capsule_raw).hexdigest() != receipt['capsuleHash']:
            raise ClientError('Saved source capsule differs')
        capsule = json.loads(capsule_raw)
        environment = capsule['services']['api']['environment']
        if any(profile.configuration().get(k) != environment[k] for k in ('PLATFORM_ENCRYPTION_KEY', 'PLATFORM_CONTROL_TOKEN')):
            raise ClientError('Saved capsule belongs to another installation')
        target = state['hostsState'][target_address]
        bind = capsule['services']['ui']['ports'][0]
        ui_port = int(bind.split(':')[1]) if isinstance(bind, str) else int(bind['published'])
        with origin.forward('127.0.0.1', 8000) as forwarded, httpx.Client(base_url='http://127.0.0.1:' + str(forwarded),
                headers={'Authorization': 'Bearer ' + environment['PLATFORM_CONTROL_TOKEN']}, timeout=45, trust_env=False) as http:
            api = Control(http, topology.name)
            if rollback:
                status = json.loads(destination.read(root + '/state.json'))
                if status['state'] == 'committed':
                    raise ClientError('Committed placements require a new inverse placement')
                if receipt['action'] == 'add' and receipt.get('ingress'):
                    restore_traffic(api, receipt['ingress'])
                operation = api.request('POST', '/vps/' + target['id'] + '/commands', {
                    'argv': ['systemd-run', '--unit=platform-cli-' + receipt['id'] + '-manual-rollback',
                        '/usr/bin/python3', root + '/rollout.py', root, 'rollback'], 'timeoutSeconds': 60, 'maxOutputBytes': 4096},
                    key='replica-rollback-' + receipt['id'])
                receipt['rollbackAudit'] = operation; save()
                from .instance import poll
                poll('replica rollback', lambda: json.loads(destination.read(root + '/state.json')),
                    lambda value: value['state'] == 'rolled-back', timeout=420)
                if receipt['action'] == 'remove' and receipt.get('ingress'):
                    restore_traffic(api, receipt['ingress'])
                receipt['state'] = 'rolled-back'; save()
            else:
                wait_applied(destination, {'root': root}, topology, target_address, lambda: None)
                origin.command('python3', root + '/rollout.py', root, 'check-source')
                if topology.domain:
                    if receipt.get('ingress'):
                        # A lost local result is not permission to overwrite a
                        # later operator's traffic revision.
                        current = api.request('GET', '/traffic/pools/' + receipt['ingress']['id'])
                        if current['spec'] not in (receipt['ingress']['before'], receipt['ingress']['after']):
                            raise ClientError('Ingress changed concurrently')
                    def remember_ingress(change):
                        if receipt.get('ingress') and receipt['ingress']['after'] == change['before']:
                            change['before'] = receipt['ingress']['before']
                        receipt['ingress'] = change; save()
                        destination.put(json.dumps(change), root + '/ingress.json')
                    receipt['ingress'] = traffic(api, target['id'], ui_port, enabled=receipt['action'] == 'add', record=remember_ingress); save()
                receipt['runtime'] = json.loads(destination.command('python3', root + '/rollout.py', root, 'confirm'))
                replicas = list(topology.replicas)
                if receipt['action'] == 'add' and target_address not in replicas:
                    replicas.append(target_address)
                if receipt['action'] == 'remove' and target_address in replicas:
                    replicas.remove(target_address)
                if state.get('worker_hosts') is None:
                    state['worker_hosts'] = list(topology.worker_targets)
                if not state.get('builder_host'):
                    state['builder_host'] = topology.builder_host or topology.replicas[0]
                state['replicas'] = replicas
                profile.data.update(configuration=capsule['canonical'], controlToken=capsule['canonical']['PLATFORM_CONTROL_TOKEN'])
                profile.save()
                receipt['state'] = 'committed'; save()
    print('Replica placement ' + receipt['state'] + '; receipt: ' + str(history))
    return receipt
