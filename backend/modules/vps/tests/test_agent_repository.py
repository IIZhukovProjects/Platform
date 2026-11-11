from platform_backend.modules.vps import state_repository as state_tables
from .agent_support import store, TOKEN
import time
from concurrent.futures import ThreadPoolExecutor
import pytest
from sqlalchemy import select
from platform_backend.modules.vps import service as state

def test_agent_identity_is_stable_under_concurrent_registration(store):
    with ThreadPoolExecutor(max_workers=6) as pool:
        records = list(pool.map(lambda _: state.ensure_agent(store, 'vps_one'), range(6)))
    assert len({r['id'] for r in records}) == 1

def test_observation_retention_and_identity_change_detection(store):
    for i in range(6):
        state.observe_agent(store, 'vps_one', {'identity': 'remote-one', 'version': '0.2.0', 'credentialGeneration': 1, 'seq': i}, limit=3)
    with store.engine.connect() as c:
        assert len(c.execute(select(state_tables.observations)).all()) == 3
    assert state.get_agent(store, 'vps_one')['observed_version'] == '0.2.0'
    with pytest.raises(ValueError):
        state.observe_agent(store, 'vps_one', {'identity': 'unexpected-new-identity', 'version': '0.2.0'})

def test_persist_spec_reuses_semantic_generation_and_keeps_private_snapshot(store):
    spec = {'hostId': 'vps_one', 'generation': 999, 'profile': 'base', 'agent': {'token': TOKEN}}
    first = state.persist_spec(store, 'vps_one', spec)
    assert first['generation'] == 1 and first['agent']['token'] == TOKEN
    assert state.persist_spec(store, 'vps_one', {**spec, 'generation': 42}) == first
    changed = state.persist_spec(store, 'vps_one', {**spec, 'profile': 'changed'})
    assert changed['generation'] == 2
    with store.engine.connect() as c:
        assert len(c.execute(select(state_tables.configs)).all()) == 2

def test_unknown_observed_generation_reports_drift_not_applied(store):
    state.persist_spec(store, 'vps_one', {'hostId': 'vps_one', 'profile': 'base'})
    state.observe_agent(store, 'vps_one', {'identity': 'remote', 'version': '0.2.0', 'configGeneration': 10})
    record = state.get_agent(store, 'vps_one')
    assert record['applied_generation'] == 0 and record['status'] == 'needs_attention'
    state.observe_agent(store, 'vps_one', {'identity': 'remote', 'version': '0.2.0', 'configGeneration': 1})
    record = state.get_agent(store, 'vps_one')
    assert record['applied_generation'] == 1 and state.public_agent(record)['configurationDrift'] == 'unknown'
    state.observe_agent(store, 'vps_one', {'agent': {'identity': 'remote', 'version': '0.2.0', 'configGeneration': 1}, 'configuration': {'phase': 'applied', 'drift': 'in_sync'}})
    record = state.get_agent(store, 'vps_one')
    assert state.public_agent(record)['configurationDrift'] == 'in-sync'
    record['last_seen'] = time.time() - 120
    assert state.public_agent(record)['status'] == 'offline'
    assert state.public_agent(record)['freshness'] == 'stale'
