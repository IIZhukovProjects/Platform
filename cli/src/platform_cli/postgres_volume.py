"""Transfer an offline promoted PG17 directory into its managed runtime root.

Called on the target host after both old-primary fencing and target promotion.
The caller owns installation maintenance, has stopped/restart-fenced the old
standby container and fenced its native instance. This function takes both
native instance locks. It never starts PostgreSQL, initializes data or rolls a
directory back. A lost reply is reconciled from owned receipts and inode proof.
"""

from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import time

from .postgres_runtime import _read, _write


class VolumeAdoptionError(RuntimeError):
    pass


def _private_directory(path):
    if not path.is_absolute() or path.resolve() != path or not path.is_dir():
        raise VolumeAdoptionError('Expected a real existing runtime directory')
    info = path.stat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise VolumeAdoptionError('Runtime directory must be owned and private')


def _sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _lock(root):
    fd = os.open(root / 'lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o022):
            raise VolumeAdoptionError('Unsafe native instance lock')
        end = time.monotonic() + 15
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise VolumeAdoptionError('Native instance action must finish before adoption') from None
                time.sleep(.05)
        yield
    finally:
        os.close(fd)


def adopt_retained_volume(former_root, managed_root, *, plan_hash, system_identifier,
                          promoted_timeline, control_hash, device, inode, data_uid,
                          verify_control):
    """Rename retained data once, preserving inode, owner and control-file hash.

    verify_control(path) must freshly inspect that stopped directory with the
    pinned PG17 binary and return systemIdentifier/timeline/state. Complete
    receipts are evidence only; reopening after PostgreSQL starts intentionally
    fails the offline proof. The coordinator must observe that live instance
    instead of repeating adoption or restoring the old writer.
    """
    former, managed = Path(former_root), Path(managed_root)
    if (not isinstance(plan_hash, str) or not re.fullmatch(r'[a-f0-9]{64}', plan_hash)
            or not isinstance(system_identifier, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', system_identifier)
            or int(system_identifier) >= 2**64 or type(promoted_timeline) is not int
            or not 1 < promoted_timeline < 2**32
            or not isinstance(control_hash, str) or not re.fullmatch(r'[a-f0-9]{64}', control_hash)
            or type(device) is not int or device < 0 or type(inode) is not int or inode <= 0
            or type(data_uid) is not int or data_uid < 0 or not callable(verify_control)
            or former == managed or former.parent != managed.parent
            or not all(re.fullmatch(r'[a-zA-Z0-9_-]{1,90}', p.name) for p in (former, managed))):
        raise VolumeAdoptionError('Invalid retained-volume adoption scope')
    _private_directory(former)
    parent = managed.parent.stat()
    if parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) & 0o022:
        raise VolumeAdoptionError('Runtime parent must be owned and not writable by others')
    if parent.st_dev != device:
        raise VolumeAdoptionError('Retained data must share the managed-root filesystem')
    scope = json.dumps(dict(version=1, planHash=plan_hash, formerRoot=str(former), managedRoot=str(managed),
                            systemIdentifier=system_identifier, promotedTimeline=promoted_timeline,
                            controlHash=control_hash, device=device, inode=inode, dataUid=data_uid),
                       sort_keys=True, separators=(',', ':')).encode()

    def verify(data):
        if data.resolve() != data or not data.is_dir():
            raise VolumeAdoptionError('Retained data must be an existing real directory')
        info = data.stat()
        if ((info.st_dev, info.st_ino, info.st_uid) != (device, inode, data_uid)
                or stat.S_IMODE(info.st_mode) not in (0o700, 0o750)):
            raise VolumeAdoptionError('Retained data identity or ownership changed')
        for name in ('PG_VERSION', 'global/pg_control', 'pg_tblspc', 'pg_wal'):
            path = data / name
            if path.resolve() != path or not path.exists():
                raise VolumeAdoptionError('Unexpected retained-data path')
        if ((data / 'PG_VERSION').read_bytes() != b'17\n'
                or any((data / n).exists() or (data / n).is_symlink()
                       for n in ('postmaster.pid', 'standby.signal', 'recovery.signal'))
                or any((data / 'pg_tblspc').iterdir())):
            raise VolumeAdoptionError('Expected stopped promoted PG17 without external tablespaces')
        control = data / 'global/pg_control'
        if control.stat().st_size != 8192 or sha256(control.read_bytes()).hexdigest() != control_hash:
            raise VolumeAdoptionError('Retained PostgreSQL control file changed')
        if verify_control(data) != dict(systemIdentifier=system_identifier, timeline=promoted_timeline, state='shut down'):
            raise VolumeAdoptionError('Stopped directory has not proved the planned promotion')

    with _lock(former):
        intent = former / 'retained-adoption.json'
        try:
            recorded = _read(intent, limit=8192)
        except FileNotFoundError:
            recorded = None
        if recorded is not None and recorded != scope:
            raise VolumeAdoptionError('Retained adoption belongs to another plan')
        resumed = recorded is not None
        if recorded is None:
            verify(former / 'data')
            if managed.exists() or managed.is_symlink():
                raise VolumeAdoptionError('Managed instance already exists; reconciliation is required')
        _write(intent, scope)
        if not managed.exists() and not managed.is_symlink():
            managed.mkdir(mode=0o700)
            _sync(managed.parent)
            _write(managed / 'retained-adoption-owner.json', scope)
        else:
            _private_directory(managed)
            try:
                owner = _read(managed / 'retained-adoption-owner.json', limit=8192)
            except FileNotFoundError:
                raise VolumeAdoptionError('Existing managed root has no adoption ownership receipt') from None
            if owner != scope:
                raise VolumeAdoptionError('Existing managed root belongs to another plan')
        with _lock(managed):
            old_data, new_data = former / 'data', managed / 'data'
            if not new_data.exists() and not new_data.is_symlink():
                verify(old_data)
                # Both roots are private and both native locks are held. No
                # legitimate writer can create/replace the destination here.
                os.rename(old_data, new_data)
            verify(new_data)
            _sync(former)
            _sync(managed)
            if not old_data.exists() and not old_data.is_symlink():
                old_data.mkdir(mode=0o700)
                _sync(former)
            _private_directory(old_data)
            tombstone = old_data / '.retired-primary-move'
            entries = list(old_data.iterdir())
            if entries and entries != [tombstone]:
                raise VolumeAdoptionError('Former data path is not an owned empty tombstone')
            if entries and _read(tombstone, limit=8192) != scope:
                raise VolumeAdoptionError('Former data tombstone belongs to another plan')
            _write(tombstone, scope)
            complete = former / 'retained-adoption-complete.json'
            try:
                previous = _read(complete, limit=8192)
            except FileNotFoundError:
                previous = None
            if previous is not None and previous != scope:
                raise VolumeAdoptionError('Completion receipt differs from the adoption plan')
            _write(complete, scope)
            return dict(adopted=True, resumed=resumed, device=device, inode=inode,
                        systemIdentifier=system_identifier, promotedTimeline=promoted_timeline)
