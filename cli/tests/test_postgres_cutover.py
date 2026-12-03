import json
import pytest
from platform_cli.postgres_cutover import CutoverError, CutoverJournal, STEPS
from platform_cli.postgres_promotion import PromotionError


def journal(tmp_path, **overrides):
    tmp_path.chmod(0o700)
    return CutoverJournal(tmp_path / 'cutover.json', **{**dict(plan_hash='a' * 64,
        system_identifier='7708026981054193700', source_timeline=1), **overrides})


def verified():
    return {'verified': True}


def before_promotion(j):
    for step in STEPS[:4]:
        j.advance(step, lambda key: None, verified)


def test_steps_cannot_be_skipped_and_action_ack_does_not_replace_observation(tmp_path):
    j = journal(tmp_path)
    calls = []
    with pytest.raises(CutoverError):
        j.advance('source-stopped', lambda key: calls.append(key), verified)
    assert not calls
    with pytest.raises(CutoverError):
        j.advance('writers-quiesced', lambda key: calls.append(key), lambda: {'verified': False})
    assert len(calls) == 1 and j.state()['pending'] == 'writers-quiesced'
    with pytest.raises(CutoverError):
        j.advance('writers-quiesced', lambda key: calls.append(key), verified)
    assert len(calls) == 1
    j.reconcile(verified)
    assert j.state()['completed'][0]['step'] == 'writers-quiesced'


def test_lost_reply_is_observed_without_resending_and_explicit_recovery_keeps_key(tmp_path):
    j = journal(tmp_path)
    calls = []

    def lost(key):
        calls.append(key)
        raise TimeoutError()

    with pytest.raises(TimeoutError):
        j.advance('writers-quiesced', lost, verified)
    j = journal(tmp_path)
    j.recover(lambda key: calls.append(key), verified)
    assert len(calls) == 2 and calls[0] == calls[1]
    assert j.state()['attempts'] == {'writers-quiesced': 2}


def test_promotion_request_cannot_be_replayed_or_fall_back_after_lost_reply(tmp_path):
    j = journal(tmp_path)
    before_promotion(j)
    calls = []

    def lost(key):
        calls.append('promote')
        raise TimeoutError()

    with pytest.raises(TimeoutError):
        j.advance('target-promoted', lost, verified)
    reopened = journal(tmp_path)
    with pytest.raises(CutoverError):
        reopened.recover(lambda key: calls.append('replay'), verified)
    with pytest.raises(CutoverError):
        reopened.abort(lambda key: calls.append('restore'), verified)
    with pytest.raises(PromotionError):
        reopened.reconcile(lambda: dict(verified=True, systemIdentifier='7708026981054193700', inRecovery=True, timeline=1))
    reopened.reconcile(lambda: dict(verified=True, systemIdentifier='7708026981054193700', inRecovery=False, timeline=2))
    assert calls == ['promote'] and reopened.state()['completed'][-1]['step'] == 'target-promoted'


def test_abort_is_allowed_after_wal_replay_but_before_promotion_intent(tmp_path):
    j = journal(tmp_path)
    before_promotion(j)
    calls = []
    j.abort(lambda key: calls.append(key), verified)
    assert j.state()['aborted'] and j.state()['abortProofHash']
    with pytest.raises(CutoverError):
        j.advance('target-promoted', lambda key: calls.append('promote'), verified)
    assert len(calls) == 1


def test_lost_abort_reply_is_not_replayed_or_replaced_with_promotion(tmp_path):
    j = journal(tmp_path)
    calls = []

    def lost(key):
        calls.append('restore')
        raise TimeoutError()

    with pytest.raises(TimeoutError):
        j.abort(lost, verified)
    reopened = journal(tmp_path)
    with pytest.raises(CutoverError):
        reopened.abort(lambda key: calls.append('again'), verified)
    with pytest.raises(CutoverError):
        reopened.advance('writers-quiesced', lambda key: calls.append('forward'), verified)
    reopened.reconcile_abort(verified)
    assert calls == ['restore'] and reopened.state()['aborted']


def test_all_steps_and_proofs_are_recorded_without_secret_observation_contents(tmp_path):
    j = journal(tmp_path)
    for step in STEPS:
        proof = (dict(verified=True, systemIdentifier='7708026981054193700', inRecovery=False, timeline=2)
                 if step == 'target-promoted' else {'verified': True, 'privateValue': 'not-for-journal'})
        j.advance(step, lambda key: None, lambda: proof)
    state = j.state()
    assert [item['step'] for item in state['completed']] == list(STEPS)
    assert 'not-for-journal' not in (tmp_path / 'cutover.json').read_text()
    with pytest.raises(CutoverError):
        j.abort(lambda key: pytest.fail('Old source restart'), verified)


def test_scope_drift_and_corrupt_pending_state_fail_closed(tmp_path):
    j = journal(tmp_path)
    j.advance('writers-quiesced', lambda key: None, verified)
    with pytest.raises(CutoverError):
        journal(tmp_path, plan_hash='b' * 64).state()
    path = tmp_path / 'cutover.json'
    state = json.loads(path.read_text())
    state['pending'] = 'volume-adopted'
    path.write_text(json.dumps(state))
    with pytest.raises(CutoverError):
        j.state()


def test_corrupt_abort_flag_cannot_claim_restoration_after_promotion(tmp_path):
    j = journal(tmp_path)
    before_promotion(j)
    j.advance('target-promoted', lambda key: None, lambda: dict(
        verified=True, systemIdentifier='7708026981054193700', inRecovery=False, timeline=2))
    path = tmp_path / 'cutover.json'
    value = json.loads(path.read_text())
    value['aborting'] = True
    path.write_text(json.dumps(value))
    with pytest.raises(CutoverError):
        j.reconcile_abort(verified)
