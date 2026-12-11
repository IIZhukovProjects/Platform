"""Measured free disk must not subtract already-running reservations twice."""
from types import SimpleNamespace
import pytest
from platform_backend.modules.delivery.management import Delivery
from platform_backend.modules.delivery.planning import Capacity, fits
from .test_delivery import manifest

GIB = 2**30

@pytest.mark.parametrize('free,total,pending,expected', [
    (5,20,0,5), (5,20,2,3), (5,7,0,.5), (.5,20,0,.5), (5,20,8,-3),
])
def test_active_disk_uses_total_ceiling_and_preserves_pending_reservations(free,total,pending,expected):
    spec=manifest();image=spec.components['frontend'].image.model_dump()
    endpoint={'id':'old','component':'frontend','serviceId':'service','vpsId':'host',
        'ip':'10.0.0.2','port':30001,'releaseId':'release','image':image,
        'resources':{'cpuCores':.4,'memoryMiB':512,'diskMiB':6656}}
    state={'id':'existing','active':{'releaseId':'release','deploymentId':'deployment',
        'gateway':{'vpsId':'host','ip':'10.0.0.2','port':30000},'instances':[endpoint]},
        'pendingReservations':{'host':{'cpu':0,'memory':0,'disk':int(pending*GIB)}}}
    records=SimpleNamespace(connection=None,all_environments=lambda:[state],one=lambda *_:{'manifest':spec.model_dump(by_alias=True)})
    catalog=SimpleNamespace(one=lambda *_,**kwargs:SimpleNamespace(kind='test'))
    service=Delivery(None,catalog,None,None)
    host=Capacity('host','dc','amd64',1,6*GIB,int(free*GIB),4,8*GIB,int(total*GIB))
    hosts,_=service.reserved_capacity(records,[host],'new',None)
    assert hosts[0].disk==int(expected*GIB)
    assert fits((.4,512*2**20,GIB),(hosts[0].cpu,hosts[0].memory,hosts[0].disk)) == (expected>=1)


def test_live_inventory_supplies_total_disk_for_reservation_ceiling():
    import json,time
    from platform_backend.modules.delivery.planning import available
    observed={'runtime':{'dockerVersion':'test'},'observedAt':time.time(),
        'architecture':'x86_64','cpu':{'cores':4,'usageRatio':.1},
        'memory':{'totalBytes':8*GIB,'availableBytes':6*GIB},
        'disk':{'totalBytes':20*GIB,'freeBytes':5*GIB}}
    host={'id':'host','status':'ready','mesh_ip':'10.0.0.2',
        'public':json.dumps({'labels':{'datacenter':'dc'}}),'observation':json.dumps(observed)}
    capacity=available(host,{'host'})
    assert capacity.disk==5*GIB and capacity.total_disk==20*GIB
