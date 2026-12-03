from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import pytest
from platform_cli.postgres_promotion import PromotionBarrier,PromotionError


def barrier(tmp_path,**changes):
    tmp_path.chmod(0o700)
    args=dict(plan_hash='a'*64,system_identifier='7708026981054193700',source_timeline=1);args.update(changes)
    return PromotionBarrier(tmp_path/'promotion.json',**args)


def test_lost_reply_is_not_replayed_and_never_allows_the_old_writer(tmp_path):
    b=barrier(tmp_path);calls=[]
    def lost():calls.append(1);raise TimeoutError()
    assert b.state() is None
    with pytest.raises(TimeoutError):b.request(lost)
    reopened=barrier(tmp_path)
    assert reopened.state()['phase'] in ('requested','promoted')
    with pytest.raises(PromotionError):reopened.request(lambda:calls.append(2))
    reopened.confirm(system_identifier='7708026981054193700',in_recovery=False,timeline=2)
    assert reopened.state()['phase'] in ('requested','promoted') and calls==[1]
    reopened.confirm(system_identifier='7708026981054193700',in_recovery=False,timeline=2)


def test_directory_sync_failure_prevents_promotion_and_keeps_fail_closed_intent(tmp_path,monkeypatch):
    b=barrier(tmp_path);calls=[];real=os.fsync;count=0
    def sync(fd):
        nonlocal count
        count+=1
        if count==2:raise OSError('simulated directory fsync failure')
        return real(fd)
    monkeypatch.setattr(os,'fsync',sync)
    with pytest.raises(OSError):b.request(lambda:calls.append(1))
    assert not calls and barrier(tmp_path).state()['phase']=='requested'


def test_two_operators_cannot_send_two_promotion_requests(tmp_path):
    calls=[]
    def run(_):
        try:barrier(tmp_path).request(lambda:calls.append(1));return True
        except PromotionError:return False
    with ThreadPoolExecutor(max_workers=2) as pool:out=list(pool.map(run,range(2)))
    assert sorted(out)==[False,True] and calls==[1]


@pytest.mark.parametrize('observation',[
    dict(system_identifier='2',in_recovery=False,timeline=2),
    dict(system_identifier='7708026981054193700',in_recovery=True,timeline=2),
    dict(system_identifier='7708026981054193700',in_recovery=False,timeline=1),
    dict(system_identifier='7708026981054193700',in_recovery=False,timeline=True),
])
def test_wrong_or_unpromoted_target_cannot_commit(tmp_path,observation):
    b=barrier(tmp_path);b.request(lambda:None)
    with pytest.raises(PromotionError):b.confirm(**observation)
    assert json.loads((tmp_path/'promotion.json').read_text())['phase']=='requested'


def test_scope_change_after_restart_is_rejected(tmp_path):
    barrier(tmp_path).request(lambda:None)
    with pytest.raises(PromotionError):barrier(tmp_path,plan_hash='b'*64).state()


@pytest.mark.parametrize('content',['','not json','{}','[]'])
def test_corrupt_journal_never_allows_source_restart(tmp_path,content):
    b=barrier(tmp_path);p=tmp_path/'promotion.json';p.write_text(content);p.chmod(0o600)
    with pytest.raises(PromotionError):b.state()


def test_symlink_and_world_readable_journals_are_not_accepted(tmp_path):
    b=barrier(tmp_path);other=tmp_path/'other';other.write_text('{}');other.chmod(0o600)
    (tmp_path/'promotion.json').symlink_to(other)
    with pytest.raises(OSError):b.state()
    (tmp_path/'promotion.json').unlink();b.request(lambda:None)
    (tmp_path/'promotion.json').chmod(0o644)
    with pytest.raises(PromotionError):b.state()


def test_source_restore_reservation_blocks_all_later_promotion_even_after_lost_reply(tmp_path):
    b=barrier(tmp_path);calls=[]
    def lost():calls.append('restore');raise TimeoutError()
    with pytest.raises(TimeoutError):b.restore_source(lost)
    reopened=barrier(tmp_path)
    assert reopened.state()['phase']=='source-restore-requested'
    with pytest.raises(PromotionError):reopened.request(lambda:calls.append('promote'))
    with pytest.raises(PromotionError):reopened.restore_source(lambda:calls.append('restore-again'))
    with pytest.raises(PromotionError):reopened.confirm(system_identifier='7708026981054193700',in_recovery=False,timeline=2)
    assert calls==['restore']


def test_source_restore_racing_promotion_can_only_choose_one_side(tmp_path):
    calls=[]
    def run(operation):
        b=barrier(tmp_path)
        try:
            (b.request if operation=='promote' else b.restore_source)(lambda:calls.append(operation))
            return True
        except PromotionError:return False
    with ThreadPoolExecutor(max_workers=2) as pool:out=list(pool.map(run,['promote','restore']))
    assert sorted(out)==[False,True] and len(calls)==1


def test_promotion_request_blocks_source_restore(tmp_path):
    b=barrier(tmp_path);b.request(lambda:None);calls=[]
    with pytest.raises(PromotionError):b.restore_source(lambda:calls.append(1))
    assert not calls


@pytest.mark.parametrize('scope',[dict(plan_hash=None),dict(system_identifier=None),dict(source_timeline=True)])
def test_invalid_scope_types_are_rejected(tmp_path,scope):
    with pytest.raises(PromotionError):barrier(tmp_path,**scope)


def test_unprivate_parent_or_lock_cannot_protect_a_promotion(tmp_path):
    b=barrier(tmp_path);tmp_path.chmod(0o755)
    with pytest.raises(PromotionError):b.request(lambda:None)
    tmp_path.chmod(0o700);lock=tmp_path/'promotion.json.lock';lock.write_text('');lock.chmod(0o644)
    with pytest.raises(PromotionError):b.request(lambda:None)


def test_json_boolean_is_not_accepted_as_numeric_scope(tmp_path):
    b=barrier(tmp_path);b.request(lambda:None)
    p=tmp_path/'promotion.json';v=json.loads(p.read_text());v['version']=True;p.write_text(json.dumps(v));p.chmod(0o600)
    with pytest.raises(PromotionError):b.state()
