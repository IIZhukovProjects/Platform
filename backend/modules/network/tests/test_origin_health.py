from copy import deepcopy
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.origin_health import origin_evidence
from platform_backend.modules.network.egress_contracts import DestinationProfile


def inputs():
    config={'spec':{'role':'exit','snapshot':{'nodeId':'de','issuedAt':1000,'validUntil':1300,
        'bindings':{'b':{'enabled':True,'allowedExits':['de'],'destinationProfileId':'ai'}},
        'destinations':{'ai':{'healthChecks':[{'host':'api.example.com','port':443}]}}}}}
    proof={'protocol':'tls-origin-v1','issuedAt':1001,'validUntil':1021,'families':['ipv4','ipv6'],'targets':{'ai':['ipv4']}}
    return config,proof


def test_receipt_is_bounded_to_current_policy_and_separates_target_families():
    config,proof=inputs();assert origin_evidence(proof,config,1002)==proof


@pytest.mark.parametrize('fault',['expired','future','ttl','nan','proxy','target','family','duplicate','disabled','no-checks','policy-time','extra'])
def test_unproved_or_malformed_origin_receipts_are_refused(fault):
    config,proof=inputs()
    if fault=='expired':proof['validUntil']=1002
    elif fault=='future':proof.update(issuedAt=1005,validUntil=1025)
    elif fault=='ttl':proof['validUntil']=1032
    elif fault=='nan':proof['issuedAt']=float('nan')
    elif fault=='proxy':config['spec']['role']='proxy'
    elif fault=='target':proof['targets']={'unassigned':['ipv4']}
    elif fault=='family':proof['targets']={'ai':['ipv5']}
    elif fault=='duplicate':proof['families']=['ipv4','ipv4']
    elif fault=='disabled':config['spec']['snapshot']['bindings']['b']['enabled']=False
    elif fault=='no-checks':config['spec']['snapshot']['destinations']['ai']['healthChecks']=[]
    elif fault=='policy-time':config['spec']['snapshot']['issuedAt']=1005
    else:proof['prompt']='must-not-pass'
    with pytest.raises(DomainError):origin_evidence(proof,config,1002)


def test_configured_tls_checks_are_canonical_and_authorized():
    value=DestinationProfile(id='api',domains=['example.com'],healthChecks=[{'host':'API.Example.COM.'}])
    assert value.healthChecks[0].host=='api.example.com'
    for check in ({'host':'foreign.test'},{'host':'127.0.0.1'},{'host':'api.example.com','port':8443}):
        with pytest.raises(ValueError):DestinationProfile(id='api',domains=['example.com'],healthChecks=[check])
