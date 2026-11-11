import pytest
from platform_backend.modules.observability.otlp_gateway import (
    INFRASTRUCTURE_SCOPE,
    authenticate,
    authenticate_host,
    issue_host_token,
    issue_token,
    read_key,
    tenant_id,
)


def test_host_credentials_are_bound_to_zone_and_infrastructure_write_scope():
    first, second = bytes(range(32)), b"a" * 32
    credential = "Bearer " + issue_host_token(first, "vps_one")
    assert authenticate_host(first, credential) == tenant_id(INFRASTRUCTURE_SCOPE)
    assert authenticate_host(second, credential) is None
    assert authenticate(first, credential) is None
    assert authenticate(read_key(first), credential) is None
    assert issue_host_token(first, "vps_other") != credential.removeprefix("Bearer ")
    changed_host = credential.replace(tenant_id("vps_one"), tenant_id("vps_other"))
    assert authenticate_host(first, changed_host) is None


@pytest.mark.parametrize("scope", ["lectify", INFRASTRUCTURE_SCOPE])
def test_project_and_read_tokens_do_not_authenticate_as_host(scope):
    key = bytes(range(32))
    for signer in (key, read_key(key)):
        token = "Bearer " + issue_token(signer, scope, 2_000_000_000)
        assert authenticate_host(key, token) is None
