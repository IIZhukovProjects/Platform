import json
from hashlib import sha256

import pytest

from platform_cli.postgres_endpoints import (
    EndpointError, canonical_config, compatibility_config, compatibility_listener, fleet_state,
)


SOURCE = {'source_address': '10.77.0.5', 'source_port': 28600,
          'target_address': '10.77.0.4', 'target_port': 28000}
URL = ('postgresql+psycopg://platform:p%40ss%26w%2Ford%25@/platform?'
       'connect_timeout=8&host=10.77.0.5&port=28600&target_session_attrs=read-write&'
       'application_name=control%20plane')


@pytest.mark.parametrize('ending', ['\n', '\r\n', ''])
def test_config_keeps_secrets_and_unrelated_options_byte_identical(ending):
    before = ('# private\r\nOTHER=keep=this\r\nDATABASE_URL=' + URL + ending).encode()
    result = canonical_config(before, **SOURCE)
    assert result.content == before.replace(b'host=10.77.0.5&port=28600', b'host=10.77.0.4&port=28000')
    assert result.before_hash == sha256(before).hexdigest()
    assert result.after_hash == sha256(result.content).hexdigest()
    assert 'p%40ss' not in repr(result)


@pytest.mark.parametrize('url', [
    URL.replace('host=10.77.0.5', 'host=10.77.0.8'),
    URL + '&host=10.77.0.5', URL + '&%68ost=10.77.0.5',
    URL + '&hostaddr=10.77.0.5', URL + '&service=control', URL + '&servicefile=/tmp/foo',
    URL.replace('@/platform', '@10.77.0.5/platform'),
    URL.replace('host=10.77.0.5', 'host=10.77.0.5,10.77.0.4'),
    URL.replace('/platform?', '/other?'), URL + '#fragment',
    URL.replace('platform:p', 'platform:\tp'), URL + '&bad',
])
def test_ambiguous_or_drifted_url_aborts_without_leaking_it(url):
    with pytest.raises(EndpointError) as error:
        canonical_config(('DATABASE_URL=' + url).encode(), **SOURCE)
    assert 'p%40ss' not in str(error.value)


@pytest.mark.parametrize('raw', [b'X=only', ('DATABASE_URL=' + URL + '\nDATABASE_URL=' + URL).encode()])
def test_exactly_one_database_setting(raw):
    with pytest.raises(EndpointError):
        canonical_config(raw, **SOURCE)


def test_hub_proxy_preserves_vpn_database_and_listener():
    before = (b'stream {\n'
              b' server { listen 10.77.0.1:28000; proxy_pass 10.77.0.5:28600; }\n'
              b' server { listen 10.77.0.1:28288; proxy_pass 10.77.0.5:28632; }\n}\n')
    result = compatibility_config(before, **SOURCE)
    assert result.content == before.replace(b'proxy_pass 10.77.0.5:28600;', b'proxy_pass 10.77.0.4:28000;')


def test_core_listener_preserves_the_endpoint_used_by_existing_containers():
    config = compatibility_listener(address='10.77.0.5', port=28600,
                                    target_address='10.77.0.4', target_port=28000)
    assert b'listen 10.77.0.5:28600;' in config
    assert b'proxy_pass 10.77.0.4:28000;' in config
    assert b'28632' not in config
    with pytest.raises(EndpointError):
        compatibility_listener(address='10.77.0.5', port=28600,
                               target_address='10.77.0.5', target_port=28600)


@pytest.mark.parametrize('raw', [
    b'stream { proxy_pass 10.77.0.5:28632; }',
    b'proxy_pass 10.77.0.5:28600; proxy_pass 10.77.0.5:28600;',
    b'# proxy_pass 10.77.0.5:28600;',
    b'include elsewhere; proxy_pass 10.77.0.5:28600;',
])
def test_proxy_requires_unique_reviewed_upstream(raw):
    with pytest.raises(EndpointError):
        compatibility_config(raw, **SOURCE)


@pytest.mark.parametrize('target_address,target_port', [('8.8.8.8', 28000), ('::1', 28000), ('10.77.0.4', True)])
def test_destination_must_be_explicit_private_endpoint(target_address, target_port):
    with pytest.raises(EndpointError):
        canonical_config(('DATABASE_URL=' + URL).encode(), **{**SOURCE, 'target_address': target_address, 'target_port': target_port})


def state():
    return {'database': ['185.244.43.130'], 'pins': {'a': 'keep'},
            'databaseStorage': {
                'control': {'host': '188.130.139.188', 'mesh': '10.77.0.5', 'port': 28600, 'clusterId': 'dc_control'},
                'vpn': {'host': '188.130.139.188', 'mesh': '10.77.0.5', 'port': 28632, 'clusterId': 'dc_vpn'},
                'compatibilityHost': '185.244.43.130', 'moveId': 'old-move'},
            'databaseStandby': {'primary': '185.244.43.130', 'standby': '95.81.115.55', 'port': 28000,
                                'mode': 'async', 'slot': 'standby_slot'}}


def move(s, **overrides):
    args = dict(cluster_id='dc_control', source_vps_address='188.130.139.188',
                source_mesh_address='10.77.0.5', source_port=28600,
                target_vps_address='95.81.115.55', target_mesh_address='10.77.0.4', target_port=28000,
                move_id='control-primary-move',
                standby_hash=sha256(json.dumps(s['databaseStandby'], sort_keys=True, separators=(',', ':')).encode()).hexdigest())
    return fleet_state(json.dumps(s).encode(), **{**args, **overrides})


def test_promoted_standby_is_archived_without_changing_bootstrap_or_vpn_storage():
    before = state()
    after = json.loads(move(before).content)
    assert after['database'] == before['database']
    assert after['pins'] == before['pins']
    assert after['databaseStorage']['vpn'] == before['databaseStorage']['vpn']
    assert after['databaseStorage']['compatibilityHost'] == '185.244.43.130'
    assert after['databaseStorage']['control'] == {
        'host': '95.81.115.55', 'mesh': '10.77.0.4', 'port': 28000, 'clusterId': 'dc_control'}
    assert 'databaseStandby' not in after
    assert after['databaseStandbyHistory'][0]['descriptor'] == before['databaseStandby']
    assert before['databaseStandby']['standby'] == '95.81.115.55'


@pytest.mark.parametrize('override', [{'standby_hash': None}, {'standby_hash': '0' * 64},
                                      {'target_vps_address': '95.81.115.56'},
                                      {'cluster_id': 'dc_wrong'}, {'source_port': 28000}])
def test_storage_or_standby_drift_prevents_plan(override):
    with pytest.raises(EndpointError):
        move(state(), **override)


def test_managed_port_can_differ_from_the_explicitly_archived_standby_port():
    after = json.loads(move(state(), target_port=28032).content)
    assert after['databaseStorage']['control']['port'] == 28032
    assert after['databaseStandbyHistory'][0]['descriptor']['port'] == 28000


def test_untyped_standby_port_is_not_archived_even_with_matching_hash():
    original = state()
    original['databaseStandby']['port'] = '28000'
    with pytest.raises(EndpointError):
        move(original)
