import json
from types import SimpleNamespace
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.observability.site_migration_policies import MigrationPolicies

ZONE, SOURCE, TARGET = 'obs_' + '1' * 32, 'vps_' + '2' * 32, 'vps_' + '3' * 32


def write(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)


def test_scoped_policies_rebind_only_target_and_leave_source_unchanged(tmp_path):
    source_file = tmp_path / f'observability-collector-{ZONE}-{SOURCE}.json'
    original = dict(zoneId=ZONE, vpsId=SOURCE, profile='bounded-60s-v1', projectIds=[])
    write(source_file, original)
    metric_file = tmp_path / f'observability-host-metrics-{ZONE}-{SOURCE}.json'
    write(metric_file, dict(zoneId=ZONE, vpsId=SOURCE, collectionIntervalSeconds=60, direct=True))
    store = SimpleNamespace(state_dir=tmp_path)
    policies = MigrationPolicies(store, ZONE, 'primary', SOURCE, TARGET)
    assert policies.collector.host_id == TARGET and policies.metrics['vpsId'] == TARGET
    proof = policies.proof
    policies.persist()
    assert json.loads(source_file.read_text()) == original
    assert json.loads((tmp_path / f'observability-collector-{ZONE}-{TARGET}.json').read_text())['vpsId'] == TARGET
    assert MigrationPolicies(store, ZONE, 'primary', SOURCE, TARGET).proof == proof


def test_conflicting_target_policy_is_not_overwritten(tmp_path):
    source_file = tmp_path / f'observability-collector-{ZONE}-{SOURCE}.json'
    write(source_file, dict(zoneId=ZONE, vpsId=SOURCE, profile='bounded-60s-v1', projectIds=[]))
    target_file = tmp_path / f'observability-collector-{ZONE}-{TARGET}.json'
    existing = dict(zoneId=ZONE, vpsId=TARGET, profile='bounded-60s-v1', projectIds=['prj_' + '4' * 32])
    write(target_file, existing)
    with pytest.raises(DomainError):
        MigrationPolicies(SimpleNamespace(state_dir=tmp_path), ZONE, 'primary', SOURCE, TARGET)
    assert json.loads(target_file.read_text()) == existing
