from types import SimpleNamespace
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.observability.site_migration import ObservabilityMigrationProvider


class Runtime:
    def __init__(self):
        self.calls = []
        self.stale = False
        self.corrupt = False
        self.pending = False
    def authority(self, *args):
        if self.stale:
            raise DomainError('conflict', 'stale')
    def __getattr__(self, name):
        def call(*args):
            self.calls.append(name)
            if self.pending:
                return None
            if name == 'snapshot':
                return {'snapshotId': args[-1], 'size': 7, 'sha256': 'a' * 64, 'sourceInstanceId': 'zone-primary', 'sourceContainers': [{'id': 'c' * 64, 'image': 'sha256:' + 'd' * 64}]}
            if name == 'relay':
                return {'size': 7, 'sha256': ('b' if self.corrupt else 'a') * 64}
            if name == 'restore':
                return {'restored': True, 'sha256': 'a' * 64}
            return {'staged': True, 'quiesced': True, 'stopped': True,
                    'ready': True, 'ingestionStarted': False, 'published': True, 'retired': True, 'id': 'proof'}
        return call


def fixture():
    runtime = Runtime()
    return runtime, ObservabilityMigrationProvider(runtime), SimpleNamespace(require=lambda *args: None), {'id': 'site', 'payload': {'zone': {'id': 'zone'}}}, {'id': 'parent', 'sourceVpsId': 'source', 'targetVpsId': 'target'}, {}


def test_offline_order_and_source_retention():
    runtime, provider, actor, item, parent, step = fixture()
    for _ in range(10):
        done = provider.advance(actor, item, parent, step)
        if done:
            break
    assert done and step['sourceArchiveRetained']
    assert runtime.calls == ['stage', 'quiesce', 'stop', 'snapshot', 'relay', 'restore', 'probe', 'adopt', 'publish', 'retire_source']
    assert provider.advance(actor, item, parent, step)
    assert len(runtime.calls) == 10


def test_stale_authority_prevents_effects():
    runtime, provider, actor, item, parent, step = fixture()
    runtime.stale = True
    with pytest.raises(DomainError):
        provider.advance(actor, item, parent, step)
    assert not runtime.calls


def test_corruption_stops_before_restore_and_retry_preserves_phase():
    runtime, provider, actor, item, parent, step = fixture()
    for _ in range(4):
        provider.advance(actor, item, parent, step)
    runtime.corrupt = True
    with pytest.raises(DomainError):
        provider.advance(actor, item, parent, step)
    assert step['transferPhase'] == 'relay' and 'restore' not in runtime.calls
    runtime.corrupt = False
    provider.advance(actor, item, parent, step)
    assert step['transferPhase'] == 'restore'


def test_pending_retains_stable_phase_and_no_cutover():
    runtime, provider, actor, item, parent, step = fixture()
    runtime.pending = True
    assert provider.advance(actor, item, parent, step) is False
    assert not step
    runtime.pending = False
    provider.advance(actor, item, parent, step)
    assert step['transferPhase'] == 'quiesce'


def test_source_retirement_must_finish_after_publish_before_completion():
    runtime, provider, actor, item, parent, step = fixture()
    while step.get('transferPhase') != 'retire-source':
        assert not provider.advance(actor, item, parent, step)
    runtime.pending = True
    assert not provider.advance(actor, item, parent, step)
    assert step['transferPhase'] == 'retire-source' and not step.get('sourceContainersRetired')
    runtime.pending = False
    assert provider.advance(actor, item, parent, step)
    assert step['sourceContainersRetired']
