"""Fresh installations give only intended workers access to pull material."""

from copy import deepcopy

from platform_cli.installation import Installation


def test_vps_worker_has_readonly_registry_client_and_existing_env_alias():
    installation = Installation.__new__(Installation)
    installation.root = '/opt/platform-installation/test'
    installation.build_worker = 'builder'
    values = {'PLATFORM_DELIVERY_REGISTRY': '10.77.0.5:5443', 'UNRELATED': 'preserve'}
    common = {'image': 'platform-backend', 'volumes': ['/data:/state'], 'environment': values}
    before = deepcopy(common)
    services = installation.worker_services('worker', values, common)
    assert services['vps']['volumes'] == ['/data:/state', installation.root + '/registry-client:/registry-client:ro']
    assert services['vps']['environment']['PLATFORM_DELIVERY_PULL_CREDENTIAL_FILE'] == '/registry-client/pull.json'
    assert services['vps']['environment']['PLATFORM_IMAGE_REGISTRY_CA_FILE'] == '/registry-client/ca.crt'
    assert services['delivery']['environment']['PLATFORM_DELIVERY_PULL_CREDENTIAL_FILE'] == '/registry-client/pull.json'
    assert services['projects']['volumes'] == ['/data:/state'] and common == before
