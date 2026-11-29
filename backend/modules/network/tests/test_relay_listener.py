from types import SimpleNamespace
from copy import deepcopy
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.network.relay_policy import assigned_proxy_listener
from .test_egress_discovery import system,ADMIN


def endpoint(value):return SimpleNamespace(url=value)
def node():return SimpleNamespace(meshAddress='10.77.0.5',transportHost='198.51.100.5')


def test_private_proxy_endpoint_binds_only_the_assigned_mesh_address():
    assert assigned_proxy_listener(endpoint('https://10.77.0.5:8443'),node())=='10.77.0.5'
    assert assigned_proxy_listener(endpoint('https://proxy.internal.example:8443'),node())=='10.77.0.5'


def test_explicit_public_endpoint_uses_its_own_assigned_address():
    assert assigned_proxy_listener(endpoint('https://198.51.100.5:8443'),node())=='198.51.100.5'


@pytest.mark.parametrize('host',['10.77.0.99','127.0.0.1','169.254.169.254','203.0.113.99'])
def test_numeric_endpoint_cannot_bind_an_unassigned_interface(host):
    with pytest.raises(DomainError,match='assigned address'):assigned_proxy_listener(endpoint('https://'+host+':8443'),node())


@pytest.mark.parametrize('url',['https://proxy.test:24443','https://proxy.test','https://proxy.test:443'])
def test_unsupported_managed_port_rejected_before_configuration_is_committed(system,url):
    raw=deepcopy(system.config);raw['proxies'][0]['url']=url
    with pytest.raises(DomainError,match='port8443'):system.service.configure(ADMIN,raw,1,'unsupported-managed-port')
    assert system.service.get_configuration(ADMIN)['revision']==1



@pytest.mark.parametrize('mesh',[None,'127.0.0.1','169.254.169.254','8.8.8.8'])
def test_hostname_without_private_mesh_cannot_fall_back_to_public_listener(mesh):
    target=node();target.meshAddress=mesh
    with pytest.raises(DomainError,match='private management'):assigned_proxy_listener(endpoint('https://proxy.internal.example:8443'),target)
