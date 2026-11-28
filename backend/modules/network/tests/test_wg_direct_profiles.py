from copy import deepcopy
import pytest
from pydantic import ValidationError
from platform_backend.modules.network.egress_contracts import InternetConfiguration,ApplicationConfiguration
from platform_backend.modules.network.tests.test_egress_discovery import system,ADMIN,wg_ingress


def test_profile_is_persisted_only_for_user_wg_and_public_ingress_reference(system):
    raw=deepcopy(system.config);ingress,_=wg_ingress()
    raw['wireguardDirectProfiles']=[dict(id='russian',domains=['TBANK.RU.','yandex'],networks=['77.88.0.0/18'])]
    raw['ingresses']=[{**ingress,'directProfileId':'russian'}]
    old_bindings=InternetConfiguration.model_validate(system.config).model_dump(mode='json')['bindings']
    system.service.configure(ADMIN,raw,1,'wg-direct')
    controller,_=system.identity(host='ru1',service_id='svc-vpn')
    full=system.service.controller_configuration(controller)['configuration']
    assert full['wireguardDirectProfiles'][0]['domains']==['tbank.ru','yandex']
    assert full['ingresses'][0]['directProfileId']=='russian'
    assert full['bindings']==old_bindings
    replica,_=system.identity(host='source',service_id='svc-vpn')
    public=ApplicationConfiguration.model_validate(system.service.application_configuration(replica))
    assert public.ingresses[0].directProfileId=='russian'


def test_unknown_duplicate_or_unsafe_direct_profile_is_rejected(system):
    ingress,_=wg_ingress()
    profile=dict(id='russian',domains=['tbank.ru'],networks=['77.88.0.0/18'])
    raw={**deepcopy(system.config),'ingresses':[{**ingress,'directProfileId':'russian'}]}
    for profiles in ([],[profile,profile],[{**profile,'networks':['8.0.0.0/6']}],[{**profile,'domains':['ru']}]):
        with pytest.raises(ValidationError):InternetConfiguration.model_validate({**raw,'wireguardDirectProfiles':profiles})


def test_direct_profile_requires_ru_inventory_at_commit_and_controller_read(system):
    from platform_backend.common.errors import DomainError
    from platform_backend.modules.vps.repository import hosts
    from sqlalchemy import update
    import json
    raw=deepcopy(system.config);ingress,_=wg_ingress()
    raw['wireguardDirectProfiles']=[dict(id='ru',domains=['tbank.ru'])]
    raw['ingresses']=[{**ingress,'directProfileId':'ru'}]
    host=system.store.host('ru1');public=json.loads(host['public']);public['labels']['region']='DE'
    with system.store.engine.begin() as connection:connection.execute(update(hosts).where(hosts.c.id=='ru1').values(public=json.dumps(public)))
    with pytest.raises(DomainError,match='Russian ingress'):system.service.configure(ADMIN,raw,1,'de-direct')
    public['labels']['region']='RU'
    with system.store.engine.begin() as connection:connection.execute(update(hosts).where(hosts.c.id=='ru1').values(public=json.dumps(public)))
    system.service.configure(ADMIN,raw,1,'ru-direct')
    controller,_=system.identity(host='ru1',service_id='svc-vpn')
    public['labels']['region']='DE'
    with system.store.engine.begin() as connection:connection.execute(update(hosts).where(hosts.c.id=='ru1').values(public=json.dumps(public)))
    with pytest.raises(DomainError,match='region requires reconciliation'):system.service.controller_configuration(controller)
