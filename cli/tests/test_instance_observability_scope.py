"""A telemetry-only rollout must never reconcile unrelated VPN hosts."""
import copy
import json
from types import SimpleNamespace

import pytest
from platform_cli import instance_remote as remote, instance_update as update
from platform_cli.client import ClientError
from platform_cli.main import parser


def test_scope_changes_only_the_selected_worker_and_persists_explicit_empty_scope():
    previous = {'services': {
        'vps': {'image': 'old', 'environment': {'KEEP': 'same'}},
        'api': {'image': 'api', 'environment': {'KEEP': 'api'}},
        'vpn': {'image': 'vpn', 'environment': {'VPN': 'untouched'}},
    }}
    original = copy.deepcopy(previous)
    scoped = remote.candidate(previous, {'vps': 'new'}, 'a' * 40,
        observability_reconcile_vps_ids=['vps_11111111111111111111111111111111', 'vps_22222222222222222222222222222222'])
    assert scoped['services']['vps']['environment'] == {
        'KEEP': 'same', 'PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS': 'vps_11111111111111111111111111111111,vps_22222222222222222222222222222222'}
    assert scoped['services']['api'] == original['services']['api']
    assert scoped['services']['vpn'] == original['services']['vpn']
    assert previous == original
    stopped = remote.candidate(scoped, {'vps': 'next'}, 'b' * 40,
        observability_reconcile_vps_ids=[])
    assert stopped['services']['vps']['environment']['PLATFORM_OBSERVABILITY_RECONCILE_VPS_IDS'] == ''
    preserved = remote.candidate(scoped, {'vps': 'next'}, 'b' * 40)
    assert preserved['services']['vps']['environment'] == scoped['services']['vps']['environment']


@pytest.mark.parametrize('bad', [['vps_one', 'vps_one'], ['vps_core'], ['vps_'+'A'*32], [''], ['vps_ok;rm'], [True], [[]], ['vps_'+'a'*101], ['vps_'+str(i) for i in range(257)]])
def test_invalid_scope_is_refused_before_using_a_worker_or_connection(bad):
    with pytest.raises(ValueError, match='distinct explicit'):
        remote.candidate({'services': {}}, {'vps': 'image'}, 'a' * 40,
            observability_reconcile_vps_ids=bad)


@pytest.mark.parametrize('role', ['api', 'workers', 'all', 'vpn', 'delivery'])
def test_scope_is_never_an_implicit_cross_component_configuration_change(role):
    with pytest.raises(ClientError, match='VPS-worker'):
        update.redeploy(SimpleNamespace(component=role, observability_reconcile_vps_ids='vps_11111111111111111111111111111111'),
            None, {}, None, 'a' * 40, None)
    with pytest.raises(ValueError, match='VPS-worker'):
        remote.candidate({'services': {}}, {role: 'image'}, 'a' * 40,
            observability_reconcile_vps_ids=['vps_11111111111111111111111111111111'])


def test_cli_accepts_an_explicit_empty_scope_and_does_not_invent_a_default():
    base = ['instance', 'redeploy', 'fleet', '--component', 'vps']
    assert parser().parse_args(base).observability_reconcile_vps_ids is None
    assert parser().parse_args(base + ['--observability-reconcile-vps-ids', '']).observability_reconcile_vps_ids == ''


def test_remote_request_rejects_null_or_non_vps_scope_before_any_host_action(tmp_path, monkeypatch):
    import sys
    root = tmp_path / 'rollout'; root.mkdir()
    request = {'live': '/must-not-be-accessed', 'project': 'pd-test',
        'images': {'api': 'image'}, 'removeOverrides': False, 'observabilityReconcileVpsIds': ['vps_11111111111111111111111111111111']}
    for scope in (None, ['vps_11111111111111111111111111111111']):
        request['observabilityReconcileVpsIds'] = scope
        (root / 'request.json').write_text(json.dumps(request))
        monkeypatch.setattr(sys, 'argv', ['rollout', str(root), 'prepare'])
        monkeypatch.setattr(remote, 'command', lambda *args, **kwargs: pytest.fail('Unexpected host operation'))
        with pytest.raises(ValueError, match='VPS-worker'):
            remote.main()


def test_image_scope_support_is_probed_without_database_network_or_host_mounts(monkeypatch):
    calls=[]
    def command(argv, **kwargs):
        calls.append((argv, kwargs))
        return b'observability-reconcile-scope-v1\n'
    monkeypatch.setattr(remote, 'command', command)
    remote.verify_observability_scope_image('sha256:'+'1'*64, ['vps_'+'2'*32])
    argv, options = calls[0]
    assert argv[:3] == ['docker','run','--rm']
    assert argv[argv.index('--network')+1] == 'none'
    assert '--read-only' in argv and '--cap-drop' in argv
    assert not any(v in argv for v in ('--volume', '-v', '--mount', '--privileged'))
    assert options['timeout'] == 30


def test_old_or_non_enforcing_worker_image_cannot_claim_scoped_rollout(monkeypatch):
    monkeypatch.setattr(remote, 'command', lambda *args, **kwargs: b'old worker ignores that setting\n')
    with pytest.raises(AssertionError, match='does not enforce'):
        remote.verify_observability_scope_image('sha256:'+'1'*64, [])
