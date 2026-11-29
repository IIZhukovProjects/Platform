"""Parallel control consumers retain the per-host mutation lease."""
import pytest
from sqlalchemy import insert, select
from platform_backend.api.tests.support import store
from platform_backend.modules.vps.repository import hosts
from platform_backend.settings import Settings


def test_independent_hosts_progress_while_same_host_remains_exclusive(store):
    with store.engine.begin() as connection:
        original=dict(connection.execute(select(hosts).where(hosts.c.id=='vps_one')).mappings().one())
        connection.execute(insert(hosts).values(**{**original,'id':'vps_two','name':'two','mesh_ip':'10.77.0.2'}))
    first=store.enqueue('vps_one','internet.transport.dispatch',{},'first')
    same=store.enqueue('vps_one','vps.command',{'argv':['true']},'same-host')
    other=store.enqueue('vps_two','internet.transport.dispatch',{},'other-host')
    a=store.claim('pool-0',lane='control')
    b=store.claim('pool-1',lane='control')
    assert a['id']==first['id'] and b['id']==other['id']
    assert store.claim('pool-2',lane='control') is None
    assert store.finish(a,'succeeded')
    assert store.claim('pool-2',lane='control')['id']==same['id']


@pytest.mark.parametrize('count',['0','17','-1'])
def test_control_pool_rejects_unbounded_or_empty_configuration(count):
    with pytest.raises(ValueError,match='Control worker count'):
        Settings.load({'PLATFORM_CONTROL_WORKERS':count})


def test_control_pool_can_retain_single_consumer_and_has_bounded_default():
    assert Settings.load({}).control_workers==4
    assert Settings.load({'PLATFORM_CONTROL_WORKERS':'1'}).control_workers==1



def test_two_inspect_jobs_share_host_but_mutation_waits_for_both(store):
    first=store.enqueue('vps_one','internet.transport.dispatch',{'probeId':'tprobe_'+'a'*32},'probe-a')
    second=store.enqueue('vps_one','internet.relay.dispatch',{'probeId':'rprobe_'+'b'*32},'probe-b')
    change=store.enqueue('vps_one','internet.transport.dispatch',{'probeId':None},'configure')
    a=store.claim('p0',lane='control');b=store.claim('p1',lane='control')
    assert (a['id'],b['id'])==(first['id'],second['id'])
    assert store.claim('p2',lane='control') is None
    assert store.finish(a,'succeeded')
    assert store.claim('p2',lane='control') is None
    assert store.finish(b,'succeeded')
    assert store.claim('p2',lane='control')['id']==change['id']


def test_probe_concurrency_is_bounded_and_mutation_blocks_probes(store):
    mutation=store.enqueue('vps_one','internet.relay.dispatch',{'probeId':None},'initial-config')
    for i in range(3):store.enqueue('vps_one','internet.transport.dispatch',{'probeId':'tprobe_'+str(i)*32},'inspect-'+str(i))
    change=store.claim('mutator',lane='control');assert change['id']==mutation['id']
    assert store.claim('p0',lane='control') is None
    assert store.finish(change,'succeeded')
    a=store.claim('p0',lane='control');b=store.claim('p1',lane='control');assert a and b
    assert store.claim('p2',lane='control') is None
    assert store.finish(a,'succeeded')
    assert store.claim('p2',lane='control')


@pytest.mark.parametrize('kind,body',[
    ('vps.command',{'probeId':'tprobe_'+'a'*32}),
    ('internet.transport.dispatch',{}),
    ('internet.transport.dispatch',{'probeId':None}),
    ('internet.transport.dispatch',{'probeId':False}),
    ('internet.transport.dispatch',{'probeId':'tprobe_x'}),
    ('internet.transport.dispatch',{'probeId':'rprobe_'+'a'*32}),
    ('internet.relay.dispatch',{'probeId':'tprobe_'+'a'*32}),
])
def test_unrelated_or_malformed_jobs_never_get_read_only_sharing(store,kind,body):
    first=store.enqueue('vps_one',kind,body,'first-mutator')
    store.enqueue('vps_one','internet.transport.dispatch',{'probeId':'tprobe_'+'a'*32},'valid-inspect')
    a=store.claim('m',lane='control');assert a['id']==first['id']
    assert store.claim('p',lane='control') is None



def test_new_probes_cannot_starve_an_older_configuration_change(store):
    for suffix in ['a','b']:store.enqueue('vps_one','internet.transport.dispatch',{'probeId':'tprobe_'+suffix*32},'inspect-'+suffix)
    mutation=store.enqueue('vps_one','internet.relay.dispatch',{'probeId':None},'configure-after-inspects')
    last=store.enqueue('vps_one','internet.transport.dispatch',{'probeId':'tprobe_'+'c'*32},'later-inspect')
    a=store.claim('p0',lane='control');b=store.claim('p1',lane='control');assert a and b
    assert store.finish(a,'succeeded')
    assert store.claim('p2',lane='control') is None
    assert store.finish(b,'succeeded')
    m=store.claim('m',lane='control');assert m['id']==mutation['id']
    assert store.claim('p2',lane='control') is None
    assert store.finish(m,'succeeded')
    assert store.claim('p2',lane='control')['id']==last['id']
