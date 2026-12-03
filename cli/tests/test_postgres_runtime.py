from concurrent.futures import ThreadPoolExecutor
import json
import os
import pytest

from platform_cli.postgres_runtime import RuntimeFenceError, source_runtime_fence, retired_standby_fence


def source(tmp_path):
    root = tmp_path / 'instance'
    root.mkdir(mode=0o700)
    (root / 'fence').write_text('41000003')
    (root / 'fence').chmod(0o600)
    return root


def reserve(root, **overrides):
    return source_runtime_fence(root, **{**dict(plan_hash='a' * 64, cluster_generation=41,
                                               expected_fence=41000003), **overrides})


def test_native_agent_rejects_old_tasks_but_next_generation_remains_usable(tmp_path):
    from agent.src.tasks.data_runtime import DataRuntime

    runtime = object.__new__(DataRuntime)
    runtime.root = tmp_path
    (tmp_path / 'instances').mkdir()
    root = source(tmp_path / 'instances')
    with reserve(root) as barrier:
        assert barrier == 42000000
    with pytest.raises(ValueError, match='Stale operation fence'):
        with runtime.instance('instance', 41999999):
            pytest.fail('A stale native action entered the instance')
    with runtime.instance('instance', 42000001):
        pass
    with pytest.raises(RuntimeFenceError, match='changed'):
        with reserve(root):
            pass


def test_lost_stop_reply_keeps_fence_and_same_plan_can_reconcile(tmp_path):
    root = source(tmp_path)
    with pytest.raises(TimeoutError):
        with reserve(root):
            raise TimeoutError('Lost source-stop reply')
    assert (root / 'fence').read_text() == '42000000'
    with reserve(root) as fence:
        assert fence == 42000000
    receipt = json.loads((root / 'primary-move-fence.json').read_text())
    assert receipt['before'] == 41000003
    with pytest.raises(RuntimeFenceError, match='another plan'):
        with reserve(root, plan_hash='b' * 64):
            pass


def test_second_operator_waits_for_instance_lock_before_reading_fence(tmp_path):
    root = source(tmp_path)
    with reserve(root):
        with ThreadPoolExecutor(max_workers=1) as pool:
            def competing():
                with reserve(root, timeout=.1):
                    pytest.fail('Competing operator entered a held source lock')
            with pytest.raises(RuntimeFenceError, match='must finish'):
                pool.submit(competing).result(timeout=2)


def test_receipt_sync_failure_prevents_source_fence_advance(tmp_path, monkeypatch):
    root = source(tmp_path)
    real = os.fsync
    calls = []

    def sync(fd):
        calls.append(fd)
        if len(calls) == 2:
            raise OSError('Receipt directory sync failed')
        real(fd)

    monkeypatch.setattr(os, 'fsync', sync)
    with pytest.raises(OSError):
        with reserve(root):
            pass
    assert (root / 'fence').read_text() == '41000003'
    monkeypatch.setattr(os, 'fsync', real)
    with reserve(root):
        pass


def test_fence_directory_sync_failure_does_not_enter_stop_callback(tmp_path, monkeypatch):
    root = source(tmp_path)
    real = os.fsync
    count = 0
    entered = []

    def sync(fd):
        nonlocal count
        count += 1
        if count == 4:
            raise OSError('Fence directory sync failed after replace')
        real(fd)

    monkeypatch.setattr(os, 'fsync', sync)
    with pytest.raises(OSError):
        with reserve(root):
            entered.append('stop')
    assert not entered
    assert (root / 'fence').read_text() == '42000000'
    monkeypatch.setattr(os, 'fsync', real)
    with reserve(root):
        entered.append('verified-reconciliation')
    assert entered == ['verified-reconciliation']


@pytest.mark.parametrize('which', ['fence', 'lock', 'primary-move-fence.json'])
def test_native_paths_cannot_be_symlinks(tmp_path, which):
    root = source(tmp_path)
    outside = tmp_path / 'outside'
    outside.write_text('41000003')
    outside.chmod(0o600)
    path = root / which
    path.unlink(missing_ok=True)
    path.symlink_to(outside)
    with pytest.raises(OSError):
        with reserve(root):
            pass
    assert outside.read_text() == '41000003'


@pytest.mark.parametrize('overrides', [{'expected_fence': True}, {'expected_fence': 42000001},
    {'cluster_generation': True}, {'cluster_generation': 2**63}, {'plan_hash': None}])
def test_invalid_or_future_generation_scope_cannot_fence(tmp_path, overrides):
    root = source(tmp_path)
    with pytest.raises(RuntimeFenceError):
        with reserve(root, **overrides):
            pass
    assert (root / 'fence').read_text() == '41000003'


def test_legacy_standby_epoch_is_not_transplanted_to_new_managed_instance(tmp_path):
    from agent.src.tasks.data_runtime import DataRuntime

    runtime = object.__new__(DataRuntime)
    runtime.root = tmp_path
    (tmp_path / 'instances').mkdir()
    root = tmp_path / 'instances/install-postgres-standby'
    root.mkdir(mode=0o700)
    (root / 'fence').write_text('1794765527000001')
    (root / 'fence').chmod(0o600)
    with retired_standby_fence(root, plan_hash='a' * 64, expected_fence=1794765527000001) as barrier:
        assert barrier == 1794765528000000
    with pytest.raises(ValueError, match='Stale operation fence'):
        with runtime.instance(root.name, 1794765527000002):
            pytest.fail('Old CLI epoch entered the retired standby')
    with runtime.instance('managed', 42000001):
        pass
    assert (runtime.root / 'instances/managed/fence').read_text() == '42000001'
    with pytest.raises(RuntimeFenceError, match='legacy standby'):
        with retired_standby_fence(runtime.root / 'instances/managed', plan_hash='a' * 64, expected_fence=42000001):
            pass
