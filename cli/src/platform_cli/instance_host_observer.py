"""Prove the two supported host collectors cannot read retired install files."""

from copy import deepcopy
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat


IMAGE = 'sha256:38c349c3b7a2fd7ea46700cde8fa13d35b699ef2ce245bdf34dae2a413512f76'
AGENT_ROOT = Path('/var/lib/platform-agent')
RUNTIME_ROOT = Path('/var/lib/platform-agent/data-runtime/instances')
ROOT_VIEW = {'Type': 'bind', 'Source': '/', 'Destination': '/hostfs', 'RW': False, 'Propagation': 'rslave'}


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _unique(pairs):
    value = {}
    for key, item in pairs:
        assert key not in value, 'Ambiguous observer configuration'
        value[key] = item
    return value


def _private_chain(root, owner):
    assert AGENT_ROOT in root.parents, 'Observer is outside the owned agent root'
    for path in (root, *root.parents):
        info = path.stat()
        assert path.resolve() == path and path.is_dir() and info.st_uid == owner and stat.S_IMODE(info.st_mode) == 0o700, 'Observer parent chain is not root-private'
        if path == AGENT_ROOT:
            return


def _started_ns(value):
    match = re.fullmatch(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\.(\d{1,9})Z', value)
    assert match, 'Unknown observer process start'
    stamp = datetime.fromisoformat(match[1] + '+00:00')
    return int(stamp.timestamp()) * 10**9 + int(match[2].ljust(9, '0'))


def _mounted_configuration(row, info, raw):
    state = row['State']
    assert state['Running'] is True and type(state['Pid']) is int and state['Pid'] > 0, 'Observer is not running'
    assert max(info.st_mtime_ns, info.st_ctime_ns) <= _started_ns(state['StartedAt']), 'Observer config changed after process start'
    # This follows only the exact container's Linux process root magic link;
    # the final config must still be a regular, non-symlinked bound inode.
    fd = os.open(f"/proc/{state['Pid']}/root/etc/otelcol/platform.yaml", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        mounted = os.fstat(stream.fileno())
        assert stat.S_ISREG(mounted.st_mode) and mounted.st_size <= 1024**2, 'Invalid mounted observer config'
        assert (mounted.st_dev, mounted.st_ino) == (info.st_dev, info.st_ino), 'Observer config bind retains another inode'
        assert (mounted.st_size, mounted.st_mtime_ns, mounted.st_ctime_ns) == (info.st_size, info.st_mtime_ns, info.st_ctime_ns), 'Mounted observer config changed during proof'
        assert stream.read(1024**2 + 1) == raw, 'Mounted observer config differs'


def proof(row, protected, command, *, owner=0):
    """Return a hash-only CAS proof, never configuration or telemetry tokens."""
    assert row['Image'] == IMAGE and re.fullmatch('[a-f0-9]{64}', row['Id']), 'Unknown host observer image'
    image, = json.loads(command(['docker', 'image', 'inspect', IMAGE]))
    config = row['Config']
    assert image['Id'] == IMAGE and config['Entrypoint'] == image['Config']['Entrypoint'], 'Observer executable differs'
    assert config['Cmd'] == ['--config=/etc/otelcol/platform.yaml'], 'Observer command differs'
    assert sorted(config.get('Env') or []) == sorted(image['Config'].get('Env') or []), 'Observer execution environment differs'
    assert row['HostConfig'].get('ReadonlyRootfs') is True, 'Observer root filesystem is writable'
    labels = config.get('Labels') or {}
    project, role = labels.get('com.docker.compose.project', ''), labels.get('com.docker.compose.service')
    if role == 'metrics':
        assert re.fullmatch('pd-obs-mon-host-[a-f0-9]{24}', project), 'Unknown host observer project'
    else:
        assert role == 'host-collector' and re.fullmatch('pd-obs_[a-f0-9]{32}-primary', project), 'Unknown host observer role'
    root = RUNTIME_ROOT / project[3:]
    assert root.resolve() == root and root.is_dir(), 'Observer runtime is not canonical'
    info = root.stat()
    assert info.st_uid == owner and not stat.S_IMODE(info.st_mode) & 0o077, 'Observer runtime is not owned/private'
    assert labels.get('com.docker.compose.project.working_dir') == str(root), 'Observer root differs'
    assert labels.get('com.docker.compose.project.config_files') == str(root / 'compose.json'), 'Observer compose differs'
    mounts = row['Mounts']
    assert len({m.get('Destination') for m in mounts}) == len(mounts), 'Ambiguous observer mounts'
    for mount in mounts:
        target = mount.get('Destination')
        assert target in ('/hostfs', '/etc/otelcol/platform.yaml', '/queue', '/var/run/docker.sock'), 'Unknown observer code/file overlay'
        if target == '/queue':
            queue = 'volume-metrics' if role == 'metrics' else 'volume-host-collector'
            assert mount.get('Type') == 'bind' and mount.get('Source') == str(root / queue) and mount.get('RW') is True, 'Observer queue root differs'
        if target == '/var/run/docker.sock':
            assert mount.get('Type') == 'bind' and mount.get('Source') == '/var/run/docker.sock' and mount.get('RW') is False, 'Observer Docker socket differs'
    assert sum(m.get('Destination') == '/hostfs' for m in mounts) == 1, 'Ambiguous observer root view'
    view = next(m for m in mounts if m.get('Destination') == '/hostfs')
    assert all(view.get(k) == v for k, v in ROOT_VIEW.items()), 'Observer root view differs'
    selected = [m for m in mounts if m.get('Destination') == '/etc/otelcol/platform.yaml']
    path = root / 'collector.json'
    assert len(selected) == 1 and selected[0].get('Type') == 'bind' and selected[0].get('RW') is False and selected[0].get('Source') == str(path), 'Observer config mount differs'
    assert path.resolve() == path, 'Observer config traverses a symlink'
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not stat.S_IMODE(info.st_mode) & 0o077, 'Observer config is not owned/private'
        if info.st_uid != owner:
            assert (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (999, 999, 0o600), 'Unknown observer config owner'
            # Native agent bundles chown data files to999. That UID cannot
            # traverse this root-owned0700 chain to edit the RO-bound file.
            _private_chain(root, owner)
        raw = stream.read(1024 * 1024 + 1)
        assert len(raw) <= 1024 * 1024, 'Observer config exceeds the bounded size'
        after = os.fstat(stream.fileno())
        assert (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) == (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns), 'Observer config changed during proof'
    _mounted_configuration(row, info, raw)
    value = json.loads(raw, object_pairs_hook=_unique)
    scanned = deepcopy(value)
    extensions = scanned.get('extensions', {})
    assert set(extensions) <= {'health_check', 'file_storage', 'basicauth/metrics'}, 'Unknown observer config/credential extension'
    if 'file_storage' in extensions:
        assert extensions['file_storage'].get('directory') == '/queue', 'Observer storage scope differs'
    receivers = scanned['receivers']
    assert set(receivers) <= {'hostmetrics', 'journald', 'filelog/docker', 'docker_stats', 'prometheus/log-forwarder', 'nop/drain'}, 'Unknown observer receiver'
    for name in ('hostmetrics', 'journald'):
        if name in receivers:
            assert receivers[name].pop('root_path') == '/hostfs', 'Observer receiver root differs'
    if 'journald' in receivers:
        assert set(receivers['journald']) <= {'journalctl_path', 'storage', 'start_at'}, 'Unknown journald file/command option'
        assert receivers['journald'].get('journalctl_path') == '/usr/bin/journalctl', 'Observer journal binary differs'
    if 'filelog/docker' in receivers:
        assert receivers['filelog/docker'].pop('include') == ['/hostfs/var/lib/docker/containers/*/*-json.log'], 'Observer filelog scope differs'
    if 'prometheus/log-forwarder' in receivers:
        prometheus = receivers['prometheus/log-forwarder']
        assert set(prometheus) == {'config'} and set(prometheus['config']) == {'scrape_configs'}, 'Unknown Prometheus config source'
        for job in prometheus['config']['scrape_configs']:
            assert set(job) <= {'job_name', 'scrape_interval', 'static_configs', 'metric_relabel_configs'} and job.get('static_configs'), 'Prometheus observer must use static discovery only'
            assert all(set(group) <= {'targets', 'labels'} and group.get('targets') for group in job['static_configs']), 'Unknown Prometheus discovery or auth file'
    text = json.dumps(scanned, sort_keys=True)
    assert not any(token in text for token in ('/hostfs', '${', '/opt/platform-installation', *(str(p) for p in protected))), 'Observer config references protected files/providers'
    current, = json.loads(command(['docker', 'inspect', row['Id']]))
    def identity(value):
        mounts = value['Mounts']
        assert all(isinstance(m.get('Destination'), str) for m in mounts) and len({m['Destination'] for m in mounts}) == len(mounts), 'Ambiguous observer mounts'
        return {**{k: value[k] for k in ('Id', 'Image', 'Config', 'HostConfig')},
                'Mounts': sorted(mounts, key=lambda mount: mount['Destination']),
                'process': {k: value['State'][k] for k in ('Pid', 'Running', 'StartedAt')}}
    assert identity(current) == identity(row), 'Host observer process/config changed during proof'
    return {'container': _digest(identity(row)),
            'image': _digest(image['Config']), 'configuration': sha256(raw).hexdigest(),
            'file': [info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_mtime_ns, info.st_ctime_ns]}
