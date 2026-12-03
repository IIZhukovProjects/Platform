"""Privileged host actions for an explicitly authorized offline PG17 move.

No authorization or whole-cutover command. Callers hold maintenance ownership,
drain/fence SQL writers first, and journal intent before invoking these actions.
Container identity checks do not depend on a Compose project-name convention.
"""

from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

from .postgres_runtime import source_runtime_fence, retired_standby_fence
from .postgres_services import mounts_digest


class HostActionError(RuntimeError):
    pass


def command(*args):
    try:
        value = subprocess.check_output(args, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                        timeout=125)
    except (OSError, subprocess.SubprocessError):
        raise HostActionError('Host action outcome must be inspected before retry') from None
    if len(value) > 2 * 1024**2:
        raise HostActionError('Host response exceeds expected size')
    return value.decode().strip()


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def inspect_container(ident, runner=command):
    if not isinstance(ident, str) or not re.fullmatch(r'[a-f0-9]{64}', ident):
        raise HostActionError('An exact captured container ID is required')
    rows = json.loads(runner('docker', 'inspect', '--type', 'container', ident))
    if len(rows) != 1 or rows[0]['Id'] != ident:
        raise HostActionError('Container identity differs')
    return rows[0]


def capture_container(ident, runner=command):
    row = inspect_container(ident, runner)
    return dict(id=row['Id'], imageId=row['Image'], createdAt=row['Created'], startedAt=row['State']['StartedAt'],
                configHash=digest(row['Config']), hostConfigHash=digest(row['HostConfig']),
                mountsHash=mounts_digest(row['Mounts']), restartPolicy=row['HostConfig']['RestartPolicy'],
                hostFieldHashes={k: digest(v) for k, v in row['HostConfig'].items()})


def _root(root):
    root = Path(root)
    if not root.is_absolute() or root.resolve() != root or not root.is_dir():
        raise HostActionError('Expected an existing canonical runtime root')
    info = root.stat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise HostActionError('Runtime root must be owned and private')
    return root


def checked_hba_replace(root, *, expected_hash, desired, data_uid=999):
    """Byte-preserving compare-and-swap; SQL reload/probe is a separate step."""
    root = _root(root)
    if (not isinstance(expected_hash, str) or not re.fullmatch(r'[a-f0-9]{64}', expected_hash)
            or not isinstance(desired, bytes) or not desired or len(desired) > 131072 or b'\x00' in desired
            or type(data_uid) is not int or data_uid < 0):
        raise HostActionError('Invalid HBA replacement scope')
    path = root / 'data/pg_hba.conf'
    if path.resolve() != path:
        raise HostActionError('HBA must not traverse symlinks')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != data_uid
                or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > 131072):
            raise HostActionError('Unexpected HBA ownership, permissions or size')
        old_hash = sha256(stream.read()).hexdigest()
    after_hash = sha256(desired).hexdigest()
    if old_hash == after_hash:
        return dict(hash=after_hash, alreadyMatched=True)
    if old_hash != expected_hash:
        raise HostActionError('HBA changed outside the captured plan')
    fd, temporary = tempfile.mkstemp(prefix='.hba-move-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
            os.fchown(stream.fileno(), info.st_uid, info.st_gid)
            stream.write(desired)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return dict(hash=after_hash, alreadyMatched=False)


def _same_container(root, expected, row):
    config = deepcopy(row['HostConfig'])
    policy = config['RestartPolicy']
    if (expected['restartPolicy']['Name'] not in ('no', 'unless-stopped')
            or policy not in (expected['restartPolicy'], {'Name': 'no', 'MaximumRetryCount': 0})):
        raise HostActionError('Restart policy is outside the captured/disabled states')
    config['RestartPolicy'] = expected['restartPolicy']
    checks = dict(image=row['Image'] == expected['imageId'], created=row['Created'] == expected['createdAt'],
        process=row['State']['StartedAt'] == expected['startedAt'], config=digest(row['Config']) == expected['configHash'],
        hostConfig=digest(config) == expected['hostConfigHash'], mounts=mounts_digest(row['Mounts']) == expected['mountsHash'],
        activeState=not row['State']['Paused'] and not row['State']['Restarting'])
    failed = [k for k, value in checks.items() if not value]
    if failed:
        fields = expected.get('hostFieldHashes', {})
        changed = sorted(k for k in set(fields) | set(config)
                         if k not in fields or k not in config or fields[k] != digest(config[k])) if fields else []
        raise HostActionError('Captured PostgreSQL container changed: ' + ','.join(failed) +
                              ('; host fields=' + ','.join(changed) if changed else ''))
    mounts = [v for v in row['Mounts'] if v.get('Destination') == '/var/lib/postgresql/data']
    if len(mounts) != 1 or mounts[0].get('Type') != 'bind' or mounts[0].get('Source') != str(root / 'data'):
        raise HostActionError('PostgreSQL data bind differs from its captured runtime')


def read_stopped_control(root, *, image, plan_hash, operation_key, runner=command, qa_owner=None):
    """Read PG17 control using a pinned, networkless, read-only helper container.

    A deterministic helper is observed after an unknown response, never blindly
    replaced. Its name includes the data path and current control-file hash.
    No credentials, original container environment or user table data are read.
    """
    root = _root(root)
    if (not isinstance(image, str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', image)
            or not all(isinstance(v, str) and re.fullmatch(r'[a-f0-9]{64}', v) for v in (plan_hash, operation_key))
            or qa_owner is not None and not re.fullmatch(r'[a-zA-Z0-9_-]{1,90}', qa_owner)):
        raise HostActionError('Invalid control-inspection scope')
    data = root / 'data'
    version = data / 'PG_VERSION'
    if (data.resolve() != data or not data.is_dir() or (data / 'postmaster.pid').exists()
            or (data / 'postmaster.pid').is_symlink() or version.resolve() != version
            or version.stat().st_size != 3 or version.read_bytes() != b'17\n'):
        raise HostActionError('The assigned data directory must be stopped')
    control = data / 'global/pg_control'
    if control.resolve() != control or control.stat().st_size != 8192:
        raise HostActionError('Unexpected PostgreSQL control path')
    before = sha256(control.read_bytes()).hexdigest()
    identity = sha256((plan_hash + operation_key + str(data) + before).encode()).hexdigest()[:32]
    name = 'pg-control-move-' + identity
    ids = runner('docker', 'ps', '-aq', '--no-trunc', '--filter', 'name=^/' + name + '$').splitlines()
    if len(ids) > 1:
        raise HostActionError('Ambiguous inspection helper')
    if not ids:
        labels = ['--label', 'platform.postgres.move=' + plan_hash]
        if qa_owner is not None:
            labels += ['--label', 'platform.postgres.qa=' + qa_owner]
        ident = runner('docker', 'create', '--pull=never', '--name', name, *labels,
            '--network=none', '--read-only', '--memory=64m', '--cpus=.1', '--pids-limit=32',
            '--cap-drop=ALL', '--security-opt=no-new-privileges', '--user=999:999',
            '--env', 'LC_ALL=C',
            '--mount', 'type=bind,src=' + str(data) + ',dst=/var/lib/postgresql/data,readonly',
            '--entrypoint', 'pg_controldata', image, '/var/lib/postgresql/data').strip()
    else:
        ident = ids[0]
    helper = inspect_container(ident, runner)
    if (helper['Image'] != image or helper['Config']['Labels'].get('platform.postgres.move') != plan_hash
            or helper['Config'].get('Entrypoint') != ['pg_controldata']
            or helper['HostConfig'].get('NetworkMode') != 'none' or not helper['HostConfig'].get('ReadonlyRootfs')
            or not any(v.get('Source') == str(data) and v.get('Destination') == '/var/lib/postgresql/data'
                       and v.get('RW') is False for v in helper['Mounts'])):
        raise HostActionError('Inspection helper ownership or isolation differs')
    if helper['State']['Status'] == 'created':
        runner('docker', 'start', ident)
    row = inspect_container(ident, runner)
    if row['State']['Running']:
        runner('docker', 'wait', ident)
        row = inspect_container(ident, runner)
    if row['State']['Status'] != 'exited' or row['State']['ExitCode'] != 0:
        raise HostActionError('Inspection helper has not completed successfully')
    output = runner('docker', 'logs', ident)
    if sha256(control.read_bytes()).hexdigest() != before:
        raise HostActionError('PostgreSQL control changed during offline inspection')
    try:
        value = dict(systemIdentifier=re.search(r'^Database system identifier:\s+(\d+)$', output, re.M)[1],
            timeline=int(re.search(r"^Latest checkpoint's TimeLineID:\s+(\d+)$", output, re.M)[1]),
            state=re.search(r'^Database cluster state:\s+(.+)$', output, re.M)[1],
            checkpointLsn=re.search(r'^Latest checkpoint location:\s+([0-9A-F]+/[0-9A-F]+)$', output, re.M)[1],
            controlHash=before)
    except (TypeError, ValueError):
        raise HostActionError('PG control output did not match the pinned format') from None
    runner('docker', 'rm', '-v', ident)  # Only this validated read-only helper.
    return value


def fence_stop_postgres(root, expected, *, plan_hash, operation_key, cluster_generation=None,
                        expected_fence, system_identifier, expected_timeline, retired_standby=False,
                        runner=command, qa_owner=None):
    """Disable restart and wait for a clean stop under the native instance fence.

    SQL writer fencing/drain must already be verified. An observation timeout
    leaves a pending operation and never permits promotion or old-writer restore.
    """
    root = _root(root)
    if (type(expected_timeline) is not int or not 0 < expected_timeline < 2**32
            or not isinstance(system_identifier, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', system_identifier)
            or int(system_identifier) >= 2**64 or type(retired_standby) is not bool):
        raise HostActionError('Invalid PostgreSQL identity scope')
    if retired_standby:
        if cluster_generation is not None:
            raise HostActionError('A retired CLI standby must not use a managed cluster generation')
        fence = retired_standby_fence(root, plan_hash=plan_hash, expected_fence=expected_fence)
        floor = (expected_fence // 1_000_000 + 1) * 1_000_000
    else:
        fence = source_runtime_fence(root, plan_hash=plan_hash, cluster_generation=cluster_generation,
                                     expected_fence=expected_fence)
        floor = (cluster_generation + 1) * 1_000_000 if type(cluster_generation) is int else None
    _same_container(root, expected, inspect_container(expected['id'], runner))
    with fence:
        row = inspect_container(expected['id'], runner)
        _same_container(root, expected, row)
        if row['HostConfig']['RestartPolicy']['Name'] != 'no':
            try:
                runner('docker', 'update', '--restart=no', expected['id'])
            except HostActionError:
                if inspect_container(expected['id'], runner)['HostConfig']['RestartPolicy']['Name'] != 'no':
                    raise
        row = inspect_container(expected['id'], runner)
        _same_container(root, expected, row)
        if row['HostConfig']['RestartPolicy']['Name'] != 'no':
            raise HostActionError('PostgreSQL restart was not disabled')
        if row['State']['Running']:
            try:
                runner('docker', 'stop', '--time', '-1', expected['id'])
            except HostActionError:
                if inspect_container(expected['id'], runner)['State']['Running']:
                    raise
        row = inspect_container(expected['id'], runner)
        _same_container(root, expected, row)
        if row['State']['Running'] or row['State']['Status'] != 'exited' or row['State']['ExitCode'] != 0:
            raise HostActionError('Assigned PostgreSQL has not shut down cleanly')
        proof = read_stopped_control(root, image=expected['imageId'], plan_hash=plan_hash,
                                    operation_key=operation_key, runner=runner, qa_owner=qa_owner)
        if proof['state'] != 'shut down' or proof['systemIdentifier'] != system_identifier or proof['timeline'] != expected_timeline:
            raise HostActionError('Stopped PostgreSQL identity/state differs from the plan')
        return {**proof, 'containerId': expected['id'], 'restartDisabled': True,
                'nativeFence': floor}
