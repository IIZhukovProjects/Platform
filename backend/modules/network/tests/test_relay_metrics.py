import json
import pytest
from platform_backend.modules.network.relay_metrics import relay_metric_sample,rates,host_usage


def frame():return dict(protocol='relay-metrics-v1',runId='a'*32,startedAt=990,observedAt=1000,
    uploadBytes=100,downloadBytes=200,connections=2,denied=0,transportErrors=0,activeConnections=1)


def test_rates_need_two_monotonic_samples_from_one_process():
    old=frame();new={**old,'observedAt':1010,'uploadBytes':200,'downloadBytes':500}
    assert rates(new,old)==({'uploadBytes':10,'downloadBytes':30,'connections':0,'denied':0,'transportErrors':0},10)
    for previous in (None,{**old,'runId':'b'*32},{**old,'startedAt':980},{**old,'observedAt':1010},{**old,'uploadBytes':300}):
        assert rates(new,previous)==(None,None)


@pytest.mark.parametrize('change',[{'privateKey':'secret'},{'activeConnections':-1},{'uploadBytes':True},
    {'uploadBytes':2**63},{'observedAt':float('nan')},{'observedAt':980},{'runId':'client-id'}])
def test_public_frames_are_bounded_and_exact(change):
    with pytest.raises(ValueError):relay_metric_sample({**frame(),**change},1001)


def test_host_resources_use_actual_timestamp_and_preserve_known_zero():
    payload=dict(observedAt=1000,cpu={'usageRatio':0},memory={'usedBytes':0,'totalBytes':100},privateKey='never-export')
    result=host_usage(json.dumps(payload),1001)
    assert result==dict(observedAt=1000,validUntil=1061,cpuRatio=0,memoryUsedBytes=0,memoryTotalBytes=100)
    assert host_usage(json.dumps(payload),1120) is None
    assert host_usage('{}',1001) is None
    payload['cpu']=None;payload['memory']=[]
    assert host_usage(json.dumps(payload),1001) is None
