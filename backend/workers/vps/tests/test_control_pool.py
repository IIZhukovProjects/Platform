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
