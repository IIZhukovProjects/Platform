"""Managed DNS URLs follow gateway ports without rewriting arbitrary configuration."""
from types import SimpleNamespace

import pytest
from platform_backend.modules.delivery.client_urls import resolve_gateway_url, bindings_changed, declared_gateway_bindings
from platform_backend.infrastructure.delivery.dependencies import Dependencies
from .test_delivery import manifest

HOST = 'env-' + 'a' * 32 + '.apps.platform.internal'
GATEWAYS = {HOST: {'port': 34000, 'components': ['backend', 'frontend']}}


def test_owned_gateway_port_is_updated_and_path_preserved():
    value = f'http://{HOST}:32769/backend/v1/jobs'
    resolved, binding = resolve_gateway_url(value, GATEWAYS)
    assert resolved == f'http://{HOST}:34000/backend/v1/jobs'
    assert binding == HOST + ':34000'


@pytest.mark.parametrize('value', [
    'https://example.com:1234/backend',
    f'http://{HOST}.example.com:32769/backend',
    f'https://{HOST}:32769/backend',
    f'http://user:password@{HOST}:32769/backend',
    f'http://{HOST}:32769/backend?signature=opaque',
    f'http://{HOST}:32769/backend#fragment',
    f'http://{HOST}/backend',
    f'http://{HOST}:32769/unknown-service',
    'not a URL', 'http://[invalid',
])
def test_arbitrary_authenticated_signed_or_unknown_urls_stay_opaque(value):
    assert resolve_gateway_url(value, GATEWAYS) == (value, None)


def test_recorded_bindings_prevent_repeat_rollouts_and_detect_future_port_changes():
    variables = {'worker': {'BACKEND': f'http://{HOST}:32769/backend'}}
    bindings, changed = declared_gateway_bindings(variables, GATEWAYS)
    assert changed and bindings == [HOST + ':34000']
    assert not bindings_changed(bindings, GATEWAYS)
    assert bindings_changed(bindings, {HOST: {'port': 35000}})
    assert bindings_changed(bindings, {})


def test_runtime_environment_records_actual_bindings_without_changing_manifest():
    deps = Dependencies.__new__(Dependencies)
    deps.delivery = SimpleNamespace(gateway_endpoints=lambda: GATEWAYS)
    spec = manifest();declared = spec.environments['test'];component = spec.components['frontend']
    old = f'http://{HOST}:32769/backend'
    declared.variables['frontend']['BACKEND_URL'] = old
    used = []
    values, selected = deps.environment(None, None, SimpleNamespace(kind='test'), spec, declared,
            SimpleNamespace(secrets={}), component, 'service', {}, None, lambda: None,
            lambda kind, identity: used.append((kind, identity)))
    assert values['BACKEND_URL'] == f'http://{HOST}:34000/backend'
    assert declared.variables['frontend']['BACKEND_URL'] == old
    assert used == [('internalGateways', HOST + ':34000')]
    assert selected == {}


def test_reference_observation_uses_deployment_receipt_after_first_refresh():
    deps = Dependencies.__new__(Dependencies)
    spec = manifest();spec.environments['test'].variables['frontend']['URL'] = f'http://{HOST}:32769/backend'
    saved = [None]
    deps.delivery = SimpleNamespace(gateway_endpoints=lambda: GATEWAYS, gateway_bindings=lambda _, kind='internalGateways': saved[0] if kind=='internalGateways' else None)
    env = SimpleNamespace(kind='test');active = SimpleNamespace(deploymentId='deployment')
    assert deps.references_changed(env, spec, active)
    saved[0] = [HOST + ':34000']
    assert not deps.references_changed(env, spec, active)
    saved[0] = [HOST + ':33000']
    assert deps.references_changed(env, spec, active)


def test_scoped_secret_endpoint_is_derived_without_modifying_stored_secret():
    from platform_backend.modules.delivery.contracts import SecretReference
    deps = Dependencies.__new__(Dependencies)
    deps.delivery = SimpleNamespace(gateway_endpoints=lambda: GATEWAYS)
    spec = manifest();declared = spec.environments['test'];component = spec.components['frontend']
    old = f'http://{HOST}:32769/backend'
    secret_value = {'value': old}
    deps.store = SimpleNamespace(encrypt=lambda value: 'encrypted-private-reference')
    deps.secret = lambda *a: SimpleNamespace(id='secret', currentVersion=1)
    deps.secrets = SimpleNamespace(reveal=lambda *a: secret_value)
    declared.variables['frontend']['BACKEND_URL'] = SecretReference(secretRef={'id': 'secret'})
    used = []
    values, _ = deps.environment(None, None, SimpleNamespace(kind='test'), spec, declared,
            SimpleNamespace(secrets={}), component, 'service', {}, None, lambda: None,
            lambda kind, identity: used.append((kind, identity)))
    assert values['BACKEND_URL'] == f'http://{HOST}:34000/backend'
    assert secret_value == {'value': old}
    assert used == [('internalGatewaySecrets', 'encrypted-private-reference')]
    assert HOST not in str(used)


def test_secret_reference_receipts_are_decrypted_only_inside_the_worker():
    deps = Dependencies.__new__(Dependencies)
    spec = manifest();env = SimpleNamespace(kind='test');active = SimpleNamespace(deploymentId='deployment')
    saved = [HOST + ':33000']
    deps.delivery = SimpleNamespace(gateway_endpoints=lambda: GATEWAYS,
            gateway_bindings=lambda _, kind='internalGateways': ['opaque-reference'] if kind=='internalGatewaySecrets' else None)
    deps.store = SimpleNamespace(decrypt=lambda _: {'endpoint': saved[0]})
    assert deps.references_changed(env, spec, active)
    saved[0] = HOST + ':34000'
    assert not deps.references_changed(env, spec, active)
