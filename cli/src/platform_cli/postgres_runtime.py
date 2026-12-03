"""Reserve the source's native data-runtime fence under its existing lock.

Run on the source host only, under exclusive installation maintenance ownership
after mutation jobs are drained. Hold the returned context through verified
container restart-disable and clean source shutdown. It does not stop a database
or prevent a privileged operator from running Docker directly. Never lower a
native fence during abort/recovery.
"""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time


class RuntimeFenceError(RuntimeError):
    pass


def _read(path, *, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise RuntimeFenceError('Native fence files must be owned and private')
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise RuntimeFenceError('Native fence file exceeds expected size')
    return value


def _write(path, content):
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


@contextmanager
def source_runtime_fence(root, *, plan_hash, cluster_generation, expected_fence, timeout=15):
    """Reject every old-generation task while allowing later managed generations.

    Fence format matches AgentTasks: generation * 1_000_000 + lease fence. The
    caller must independently verify no old-generation lease reaches 1_000_000
    and no future-generation action is pending. A private intent receipt makes
    setting this same barrier recoverable after a lost response. A different
    plan or an unrelated fence advance requires reconciliation, never overwrite.
    """
    if (not isinstance(plan_hash, str) or not re.fullmatch(r'[a-f0-9]{64}', plan_hash)
            or type(cluster_generation) is not int or not 0 <= cluster_generation < (2**63 - 1) // 1_000_000 - 1
            or type(expected_fence) is not int or not 0 < expected_fence < (cluster_generation + 1) * 1_000_000
            or type(timeout) not in (int, float) or not 0 < timeout <= 60):
        raise RuntimeFenceError('Invalid native source-fence scope')
    root = Path(root)
    if not root.is_absolute() or root.resolve() != root or not root.is_dir():
        raise RuntimeFenceError('An existing canonical managed instance directory is required')
    info = root.stat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise RuntimeFenceError('Managed instance directory must be owned and private')
    fd = os.open(root / 'lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        # Native locks may have been created with mode 0644 inside a 0700 root.
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o022):
            raise RuntimeFenceError('Unsafe native instance lock')
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeFenceError('Native instance action must finish before fencing') from None
                time.sleep(.05)
        barrier = (cluster_generation + 1) * 1_000_000
        scope = json.dumps({'version': 1, 'planHash': plan_hash, 'generation': cluster_generation,
                            'before': expected_fence, 'barrier': barrier},
                           sort_keys=True, separators=(',', ':')).encode()
        receipt = root / 'primary-move-fence.json'
        try:
            recorded = _read(receipt, limit=4096)
        except FileNotFoundError:
            recorded = None
        if recorded is not None and recorded != scope:
            raise RuntimeFenceError('Native source fence belongs to another plan')
        raw = _read(root / 'fence', limit=32)
        if not re.fullmatch(rb'[1-9][0-9]{0,18}', raw):
            raise RuntimeFenceError('Invalid current native fence')
        current = int(raw)
        if current != expected_fence and not (recorded is not None and current == barrier):
            raise RuntimeFenceError('Native fence changed since source capture')
        # Re-persist even an existing identical receipt before advancing the
        # fence, including recovery from a previous directory-fsync failure.
        _write(receipt, scope)
        _write(root / 'fence', str(barrier).encode())
        yield barrier
    finally:
        os.close(fd)


@contextmanager
def retired_standby_fence(root, *, plan_hash, expected_fence, timeout=15):
    """Fence only a legacy CLI standby's separate instance/epoch namespace.

    CLI standby generations can be Unix-second installation epochs, much larger
    than managed cluster generations. Advance its own family, never transplant
    that barrier onto the active managed instance. The caller must retire this
    standby, disable its container restart and install the nonempty data-path
    tombstone; higher future CLI generations are not blocked by this alone.
    """
    root = Path(root)
    if not root.name.endswith('-postgres-standby') or type(expected_fence) is not int or expected_fence <= 0:
        raise RuntimeFenceError('Only a captured legacy standby instance may use its own epoch fence')
    with source_runtime_fence(root, plan_hash=plan_hash, cluster_generation=expected_fence // 1_000_000,
                              expected_fence=expected_fence, timeout=timeout) as barrier:
        yield barrier
