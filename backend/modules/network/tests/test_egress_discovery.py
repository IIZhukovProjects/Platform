"""Persistent scoped discovery with real Store/secret audit/workload authentication."""
import hashlib
from contextlib import contextmanager
from datetime import datetime,timedelta,timezone
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.x509.oid import NameOID
import json
from types import SimpleNamespace
import time
from uuid import uuid4

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import jwt
import pytest
from secrets import token_urlsafe
from sqlalchemy import insert, select

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.network.egress_contracts import InternetConfiguration, ResolveRoute
from platform_backend.modules.network.egress_repository import EgressRepository, sessions
from platform_backend.modules.network.egress_service import InternetEgressService, ISSUER
from platform_backend.modules.observability.repository import WorkloadRepository, zones
from platform_backend.modules.observability.workloads import WorkloadService
from platform_backend.modules.secrets.repository import SecretRepository
from platform_backend.modules.secrets.service import SecretService
from platform_backend.modules.vps.repository import Store, hosts, jobs


ADMIN = Principal("test-admin", True)


class Catalog:
    def one(self, kind, ident, *, connection=None):
        if kind == "applications" and ident == "app":
            return SimpleNamespace(id="app", projectId="project")
        if kind in ("environments", "services") and ident in ("prod", "svc-ai", "svc-vpn"):
            return SimpleNamespace(id=ident, applicationId="app", discoveryStatus="present")
        raise DomainError("not_found", "Catalog object not found")


@pytest.fixture
def system(tmp_path):
    store = Store("sqlite:///" + str(tmp_path / "platform.sqlite"), Fernet.generate_key(), tmp_path)
    labels = {
        "source": {"type": "app", "region": "RU"},
        "unassigned": {"type": "app", "region": "RU"},
        "ru1": {"type": "vpn", "region": "RU", "vpn.proxy": "true", "vpn.ingress": "true"},
        "ru2": {"type": "vpn", "region": "RU", "vpn.proxy": "true"},
        "de": {"type": "vpn", "region": "DE", "vpn.exit": "true"},
        "nl": {"type": "vpn", "region": "NL", "vpn.exit": "true"},
    }
    with store.engine.begin() as connection:
        for ident, values in labels.items():
            connection.execute(insert(hosts).values(id=ident, name=ident, status="ready",
                public=json.dumps({"labels": values}), observation="{}", credential="", updated_at=time.time()))
        connection.execute(insert(zones).values(id="zone", name="Test zone", payload="{}"))
    catalog = Catalog()
    secret_service = SecretService(SecretRepository(store.engine), catalog,
                                  EncryptedSecretStorage(store.config, store.cipher))
    key = Ed25519PrivateKey.generate().private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    secret = secret_service.create(ADMIN, "Proxy signing key", "test", [], key)
    workloads = WorkloadService.__new__(WorkloadService)
    workloads.repository = WorkloadRepository(store.engine)
    service = InternetEgressService(EgressRepository(store.engine), catalog, store, secret_service, workloads)
    # Policy/auth unit fixture: explicit substitutes for transport and HTTP
    # evidence. Dedicated readiness tests remove the appropriate substitutes.
    def policy_transport_health(records,*,pairs=None):
        return {(a['gatewayVpsId'],a['exitVpsId']):service.clock()+60 for a in records.allocations() if a['active'] and (pairs is None or (a['gatewayVpsId'],a['exitVpsId']) in pairs)}
    service.transport_health=policy_transport_health
    # A valid public CA keeps API shape tests independent from relay provisioning.
    from platform_backend.modules.network.relay_readiness import RelayPath
    private=serialization.load_pem_private_key(key.encode(),None)
    subject=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'Policy unit fixture CA')])
    now=datetime.now(timezone.utc)
    certificate=(x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(private.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1)).not_valid_after(now+timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True,path_length=0),critical=True).sign(private,None))
    trust={'caCertificate':certificate.public_bytes(serialization.Encoding.PEM).decode(),'caFingerprint':certificate.fingerprint(hashes.SHA256()).hex()}
    def policy_relay_health(records,*,pairs=None):
        return {(a['gatewayVpsId'],a['exitVpsId']):RelayPath(service.clock()+60,trust) for a in records.allocations() if a['active'] and (pairs is None or (a['gatewayVpsId'],a['exitVpsId']) in pairs)}
    service.relay_health=policy_relay_health
    scope = {"projectId": "project", "applicationId": "app", "environmentId": "prod", "serviceId": "svc-ai"}
    config = {
        "transportAddressSpace": {"ipv4Network": "10.204.0.0/16", "ipv6Network": "fd42:204::/64"},
        "topology": {
            "pools": [{"id": "main", "exits": ["de", "nl"]}, {"id": "backup", "exits": ["de"]}],
            "gateways": [{"vpsId": "ru1", "roles": ["proxy", "ingress"], "poolId": "main"},
                         {"vpsId": "ru2", "roles": ["proxy"], "poolId": "backup"}],
            "clients": [{"sourceVpsId": "source", "proxyVpsIds": ["ru1", "ru2"]}]},
        "proxies": [{"vpsId": ident, "url": f"https://{ident}.vpn.test:8443", "signingSecretRef": secret.id}
                    for ident in ("ru1", "ru2")],
        "destinations": [{"id": "ai", "domains": ["api.example.com"]}],
        "bindings": [{**scope, "id": "binding-ai", "name": "vpn-ai", "poolId": "main", "destinationProfileId": "ai"}],
        "controller": {**scope, "serviceId": "svc-vpn", "vpsId": "ru1"},
    }
    service.configure(ADMIN, config, 0, "initial")

    def identity(host="source", service_id="svc-ai", *, bound=True):
        ident, token = "ow_" + uuid4().hex, token_urlsafe(32)
        workloads.repository.create(dict(id=ident, project_id="project", application_id="app", environment_id="prod",
            service_id=service_id, zone_id="zone", secret_hash=hashlib.sha256(token.encode()).hexdigest(), revoked=0))
        if bound:
            service.bind_instance(ident, instance_id="instance-" + ident, host_id=host, release_id="release-test")
        authorization = "Bearer " + ident + "." + token
        return workloads.authenticate(authorization), authorization

    workload, authorization = identity()

    def observations(sequence=1, *, de_ready=True, ru1_ready=True, targets=True):
        deadline = time.time() + 45
        return [dict(vpsId=ident, revision=1, generation=1, sequence=sequence, validUntil=deadline,
                     ready=de_ready if ident == "de" else ru1_ready if ident == "ru1" else True,
                     readyExits=["de", "nl"] if ident == "ru1" else ["de"] if ident == "ru2" else [],
                     readyTargets=["ai"] if targets and ident in ("de", "nl") else [],
                     score=10 if ident == "nl" else 0)
                for ident in ("ru1", "ru2", "de", "nl")]
    service.report(observations(), actor=ADMIN)
    result = SimpleNamespace(store=store, service=service, workloads=workloads, config=config, key=key,
        workload=workload, authorization=authorization, identity=identity, observations=observations)
    yield result
    store.engine.dispose()


def resolve(system, **kw):
    return system.service.resolve(system.workload, ResolveRoute(bindingId="vpn-ai", **kw))


def assert_error(code, call):
    with pytest.raises(DomainError) as exc:
        call()
    assert exc.value.code == code


def test_instance_bound_scoped_token_and_secret_audit(system):
    result = resolve(system)
    claims = jwt.decode(result["credential"], system.service.verification_key(system.key), algorithms=["EdDSA"], audience="ru1", issuer=ISSUER)
    assert claims["sourceVpsId"] == "source" and claims["exitId"] == "de"
    assert claims["sub"] == system.workload["id"]
    assert result["validUntil"] <= time.time() + 900
    assert system.key not in json.dumps(result)


def test_proxy_replacement_preserves_exit_and_session_across_service_restart(system):
    first = resolve(system)
    reconstructed = InternetEgressService(EgressRepository(system.store.engine), Catalog(), system.store,
        system.service.secrets, system.workloads)
    reconstructed.transport_health=system.service.transport_health
    reconstructed.relay_health=system.service.relay_health
    second = reconstructed.resolve(system.workload, ResolveRoute(bindingId="vpn-ai",
        routeSessionId=first["routeSessionId"], excludeProxyId="ru1"))
    assert (second["routeSessionId"], second["exitId"], second["proxyId"]) == (first["routeSessionId"], "de", "ru2")


def test_affinity_returns_same_persisted_session(system):
    first, second = resolve(system, affinityKey="credential-group-1"), resolve(system, affinityKey="credential-group-1")
    third = resolve(system, affinityKey="credential-group-2")
    assert first["routeSessionId"] == second["routeSessionId"] != third["routeSessionId"]


def test_missing_host_binding_cannot_use_discovery(system):
    workload, _ = system.identity(bound=False)
    assert_error("forbidden", lambda: system.service.resolve(workload, ResolveRoute(bindingId="vpn-ai")))


def test_other_service_cannot_use_same_alias_or_foreign_session(system):
    first = resolve(system)
    other, _ = system.identity(service_id="svc-vpn")
    assert_error("forbidden", lambda: system.service.resolve(other, ResolveRoute(bindingId="vpn-ai", routeSessionId=first["routeSessionId"])))
    other, _ = system.identity()
    assert_error("forbidden", lambda: system.service.resolve(other, ResolveRoute(bindingId="vpn-ai", routeSessionId=first["routeSessionId"])))


def test_source_machine_acl_is_enforced(system):
    other, _ = system.identity(host="unassigned")
    assert_error("unavailable", lambda: system.service.resolve(other, ResolveRoute(bindingId="vpn-ai")))


def test_revoked_identity_is_rechecked_even_after_authentication(system):
    system.workloads.repository.revoke(system.workload["id"])
    assert_error("forbidden", lambda: resolve(system))


def test_location_cannot_be_rebound_to_another_host(system):
    assert_error("conflict", lambda: system.service.bind_instance(system.workload["id"],
        instance_id="different-instance", host_id="ru2", release_id="another-release"))


def test_removed_proxy_link_does_not_silently_change_a_healthy_exit(system):
    first = resolve(system)
    values = system.observations(2)
    values[0]["readyExits"] = ["nl"]
    values[1]["readyExits"] = []
    system.service.report(values, actor=ADMIN)
    assert_error("unavailable", lambda: resolve(system, routeSessionId=first["routeSessionId"]))


def test_known_exit_failure_uses_an_allowed_replacement(system):
    first = resolve(system)
    system.service.report(system.observations(2, de_ready=False), actor=ADMIN)
    result = resolve(system, routeSessionId=first["routeSessionId"])
    assert result["exitId"] == "nl" and result["routeSessionId"] == first["routeSessionId"]


def test_stale_or_unknown_target_health_blocks_discovery(system):
    system.service.report(system.observations(2, targets=False), actor=ADMIN)
    assert_error("unavailable", lambda: resolve(system))


def test_stale_revision_and_replayed_observation_are_rejected(system):
    assert_error("conflict", lambda: system.service.report(system.observations(), actor=ADMIN))
    values = system.observations(2)
    values[0]["revision"] = 999
    assert_error("conflict", lambda: system.service.report(values, actor=ADMIN))


def test_config_idempotency_and_concurrency_share_existing_operation_queue(system):
    response = system.service.configure(ADMIN, system.config, 0, "initial")
    assert response["desiredRevision"] == 1
    with system.store.engine.connect() as connection:
        assert len(connection.execute(select(jobs)).all()) == 1
    assert_error("revision_mismatch", lambda: system.service.configure(ADMIN, system.config, 0, "different-key"))
    with system.store.engine.connect() as connection:
        assert len(connection.execute(select(jobs)).all()) == 1


@pytest.mark.parametrize("scope_field", ["binding", "controller"])
def test_configure_rechecks_catalog_after_concurrent_removal(system, monkeypatch, scope_field):
    raw = InternetConfiguration.model_validate(system.config).model_dump(mode="json")
    scope = raw["bindings"][0] if scope_field == "binding" else raw["controller"]
    scope["environmentId"] = "new-env"
    catalog = system.service.catalog
    original_one = catalog.one
    transaction = system.service.repository.transaction
    removed = False
    checks = []

    def one(kind, ident, *, connection=None):
        if kind == "environments" and ident == "new-env":
            checks.append(connection is not None)
            if removed:
                assert connection is not None and connection.in_transaction()
                raise DomainError("not_found", "Catalog object not found")
            return SimpleNamespace(id=ident, applicationId="app")
        return original_one(kind, ident, connection=connection)

    @contextmanager
    def after_removal(**kwargs):
        nonlocal removed
        removed = True  # Simulate the concurrent delete committing after optimistic validation.
        with transaction(**kwargs) as records:
            yield records

    monkeypatch.setattr(catalog, "one", one)
    monkeypatch.setattr(system.service.repository, "transaction", after_removal)
    assert_error("not_found", lambda: system.service.configure(ADMIN, raw, 1, "removed-scope"))
    assert checks == [False, True]
    with transaction() as records:
        assert records.config()[0] == 1
        assert len(records.connection.execute(select(jobs)).all()) == 1


def test_binding_disabled_and_empty_pool_do_not_fall_back(system):
    raw = InternetConfiguration.model_validate(system.config).model_dump(mode="json")
    raw["bindings"][0]["enabled"] = False
    system.service.configure(ADMIN, raw, 1, "disable")
    assert_error("forbidden", lambda: resolve(system))


def test_controller_config_and_reports_require_assigned_identity_and_host(system):
    assert_error("forbidden", lambda: system.service.controller_configuration(system.workload))
    wrong_host, _ = system.identity(service_id="svc-vpn")
    assert_error("forbidden", lambda: system.service.controller_configuration(wrong_host))
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    assert system.service.controller_configuration(controller)["revision"] == 1
    assert system.service.report(system.observations(2), workload=controller)["accepted"] == 4


def test_expired_observation_closes_route_without_direct_fallback(system):
    system.service.clock = lambda: time.time() + 61
    assert_error("unavailable", lambda: resolve(system))


def test_http_api_uses_existing_workload_auth_and_rejects_forged_source(system):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from platform_backend.api.network.egress import create_router
    from platform_backend.api.common.security import install_security
    from platform_backend.api.common.errors import install_domain_errors
    from platform_backend.modules.network.repository import NetworkRepository
    from platform_backend.modules.identity.repository import IdentityRepository
    from platform_backend.modules.identity.service import IdentityService

    app = FastAPI()
    from fastapi import HTTPException
    from fastapi.exception_handlers import http_exception_handler
    app.add_exception_handler(HTTPException, http_exception_handler)
    identity = IdentityService(IdentityRepository(system.store.engine), system.store.config)
    app.state.observability_workloads = system.workloads
    app.state.network_access = SimpleNamespace(repository=NetworkRepository(system.store.engine))
    app.router.routes.extend(create_router(system.service).routes)
    install_domain_errors(app)
    install_security(app, identity, system.store, system.store.config, 'test-control-token-not-a-secret')
    with TestClient(app) as client:
        path = '/api/v1/network/internet/routes/resolve'
        assert client.post(path, json={'bindingId': 'vpn-ai'}).status_code == 401
        client.headers['Authorization'] = system.authorization
        result = client.post(path, json={'bindingId': 'vpn-ai'})
        assert result.status_code == 200, result.text
        assert result.headers['Cache-Control'] == 'no-store'
        assert result.json()['exitId'] == 'de'
        assert set(result.json()['proxyTrust'])=={'caCertificate','caFingerprint'}
        assert 'BEGIN CERTIFICATE' in result.json()['proxyTrust']['caCertificate']
        forged = client.post(path, json={'bindingId': 'vpn-ai', 'sourceVpsId': 'ru1'})
        assert forged.status_code == 422
        # A workload token is not an administrator token or a node reporter.
        assert client.get('/api/v1/network/internet/configuration').status_code == 401
        assert client.post('/api/v1/network/internet/observations', json=[]).status_code == 403
        app_path = '/api/v1/network/internet/application/configuration'
        assert client.get(app_path).status_code == 403
        replica, replica_token = system.identity(service_id='svc-vpn')
        app_view = client.get(app_path, headers={'Authorization': replica_token})
        assert app_view.status_code == 200, app_view.text
        assert app_view.headers['Cache-Control'] == 'no-store'
        assert 'verificationKeys' not in app_view.json()
        system.workloads.repository.revoke(system.workload['id'])
        assert client.post(path, json={'bindingId': 'vpn-ai'}).status_code == 401


def test_delivery_injects_idempotent_instance_credentials_and_encrypts_cache(system):
    from dataclasses import replace
    from platform_backend.infrastructure.delivery.egress import instance_environment
    from platform_backend.modules.delivery.repository import credentials
    from platform_backend.modules.network.egress_service import RUNTIME_ROUTE

    system.store.config = replace(system.store.config, public_url='https://platform.example.test')
    prepared = []
    def prepare(actor, application, environment, service):
        ident, token = 'ow_' + uuid4().hex, token_urlsafe(32)
        record = dict(id=ident, project_id='project', application_id=application, environment_id=environment,
                      service_id=service, zone_id='zone', secret_hash=hashlib.sha256(token.encode()).hexdigest(), revoked=0)
        prepared.append(ident)
        return record, SimpleNamespace(environment={
            'PLATFORM_OBSERVABILITY_CREDENTIAL': ident + '.' + token,
            'PLATFORM_OBSERVABILITY_REFRESH_URL': 'http://10.77.0.1:8000/api/v1/observability/workload-token'})
    system.workloads.prepare = prepare
    system.workloads.prepare_identity = prepare
    dependencies = SimpleNamespace(store=system.store, observability=system.workloads)
    app, env = SimpleNamespace(id='app', projectId='project'), SimpleNamespace(id='prod')
    component = SimpleNamespace(egress={'openai': 'vpn-ai'})
    options = dict(instance_id='deployed-instance', host_id='source', release_id='release-1',
                   environment={'DATABASE_INTERNAL': 'unchanged'}, check=lambda *args: None)
    first, ident = instance_environment(dependencies, app, env, component, 'svc-ai', **options)
    second, same_ident = instance_environment(dependencies, app, env, component, 'svc-ai', **options)
    assert ident == same_ident and first == second and len(prepared) == 1
    assert first['DATABASE_INTERNAL'] == 'unchanged'
    assert first['OPENAI_EGRESS_URL'] == 'https://platform.example.test' + RUNTIME_ROUTE
    assert first['OPENAI_EGRESS_TOKEN'] == first['PLATFORM_OBSERVABILITY_CREDENTIAL']
    authenticated = system.workloads.authenticate('Bearer ' + first['OPENAI_EGRESS_TOKEN'])
    result = system.service.resolve(authenticated, ResolveRoute(bindingId='vpn-ai'))
    assert result['exitId'] == 'de'
    with system.store.engine.connect() as connection:
        cache = connection.scalar(select(credentials.c.payload))
    assert first['OPENAI_EGRESS_TOKEN'] not in cache
    assert system.key not in cache
    system.workloads.repository.revoke(ident)
    assert_error('conflict', lambda: instance_environment(dependencies, app, env, component, 'svc-ai', **options))


def test_manifest_requirements_preserve_egress_separately_from_internal_clients(system):
    from pathlib import Path
    from platform_backend.modules.delivery.contracts import Component
    value = Component.model_validate({
        'key': 'backend', 'kind': 'service', 'manifestPath': 'services/backend/service.yaml',
        'image': {'reference': 'example/backend@sha256:' + 'a' * 64, 'architecture': 'amd64'},
        'httpPort': 8000, 'readiness': '/readyz', 'egress': {'openai': 'vpn-ai'}})
    assert value.egress == {'openai': 'vpn-ai'} and value.clients == {}



def test_explicit_affinity_is_shared_across_service_replicas_without_sharing_credentials(system):
    first = resolve(system, affinityKey="provider-credential-id")
    sibling, _ = system.identity()
    second = system.service.resolve(sibling, ResolveRoute(bindingId="vpn-ai", affinityKey="provider-credential-id"))
    assert first["routeSessionId"] == second["routeSessionId"]
    claims = jwt.decode(second["credential"], system.service.verification_key(system.key),
                        algorithms=["EdDSA"], audience="ru1", issuer=ISSUER)
    assert claims["sub"] == sibling["id"] != system.workload["id"]
    system.workloads.repository.revoke(system.workload["id"])
    assert system.service.resolve(sibling, ResolveRoute(bindingId="vpn-ai", affinityKey="provider-credential-id",
        routeSessionId=second["routeSessionId"]))["exitId"] == "de"


def test_private_signing_material_never_leaves_platform_key_creation_or_controller_discovery(system):
    key = system.service.create_proxy_key(ADMIN, "ru1")
    assert "BEGIN PUBLIC KEY" in key["verificationKey"]
    assert "PRIVATE KEY" not in json.dumps(key)
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    view = system.service.controller_configuration(controller)
    assert "BEGIN PUBLIC KEY" in view["verificationKeys"]["ru1"]
    assert system.key not in json.dumps(view)
    assert "BEGIN PRIVATE KEY" not in json.dumps(view)


def test_internet_receipt_lane_does_not_block_host_setup_and_dns(system):
    internet = system.store.claim("internet-observer", lane="internet")
    assert internet["kind"] == "internet.reconcile"
    configured = system.store.enqueue("ru1", "vps.configure", {}, "host-setup")
    control = system.store.claim("control", lane="control")
    assert control["id"] == configured["id"]


def test_retirement_waits_for_ack_and_survives_operation_retention(system):
    from sqlalchemy import delete
    from platform_backend.modules.network.egress_repository import retirements
    raw = InternetConfiguration.model_validate(system.config).model_dump(mode="json")
    raw["topology"]["pools"][0]["exits"] = ["de"]
    changed = system.service.configure(ADMIN, raw, 1, "remove-nl")
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    assert system.service.controller_configuration(controller)["retiringNodes"] == ["nl"]
    with system.store.engine.begin() as connection:
        connection.execute(delete(jobs).where(jobs.c.kind == "internet.reconcile"))
    assert system.service.controller_configuration(controller)["retiringNodes"] == ["nl"]
    reports = system.observations(2)
    for report in reports:
        report["revision"] = 2
        if report["vpsId"] == "ru1":
            report["readyExits"] = ["de"]
        if report["vpsId"] == "nl":
            report.update(state="retired", ready=False)
    system.service.report(reports, workload=controller)
    assert system.service.controller_configuration(controller)["retiringNodes"] == []
    with system.store.engine.connect() as connection:
        assert connection.scalar(select(retirements.c.status).where(retirements.c.id == "nl")) == "acknowledged"


def test_receipt_worker_confirms_only_applied_nodes_and_reports_superseded_versions(system):
    from platform_vps_worker.internet import reconcile
    from platform_backend.infrastructure.execution import ReceiptWaitExpired
    with system.store.engine.connect() as connection:
        operation = dict(connection.execute(select(jobs)).mappings().one())
    assert reconcile(system.store, operation, timeout=0)["applied"] is True
    system.service.configure(ADMIN, system.config, 1, "new-revision")
    assert reconcile(system.store, operation, timeout=0)["supersededBy"] == 2
    with system.store.engine.connect() as connection:
        newest = dict(connection.execute(select(jobs).order_by(jobs.c.created_at.desc())).mappings().first())
    with pytest.raises(ReceiptWaitExpired):
        reconcile(system.store, newest, timeout=0)



def test_single_healthy_proxy_can_recover_after_a_client_failure_hint(system):
    raw = InternetConfiguration.model_validate(system.config).model_dump(mode="json")
    raw["topology"]["clients"][0]["proxyVpsIds"] = ["ru1"]
    system.service.configure(ADMIN, raw, 1, "single-proxy")
    reports = system.observations(2)
    for report in reports:
        report["revision"] = 2
    system.service.report(reports, actor=ADMIN)
    first = resolve(system)
    second = resolve(system, routeSessionId=first["routeSessionId"], excludeProxyId="ru1")
    assert second["proxyId"] == "ru1" and second["exitId"] == first["exitId"]
    reports = system.observations(3, ru1_ready=False)
    for report in reports:
        report["revision"] = 2
    system.service.report(reports, actor=ADMIN)
    assert_error("unavailable", lambda: resolve(system, routeSessionId=second["routeSessionId"], excludeProxyId="ru1"))


def test_generic_runtime_identity_needs_no_observability_zone_or_metrics_grant(system):
    system.workloads.zones = SimpleNamespace(projects=Catalog(), repository=SimpleNamespace(store=system.store))
    record, runtime = system.workloads.prepare_identity(ADMIN, 'app', 'prod', 'svc-ai')
    assert record['zone_id'] is None
    assert 'PLATFORM_OBSERVABILITY_CREDENTIAL' not in runtime.environment
    assert 'PLATFORM_RUNTIME_CREDENTIAL' in runtime.environment
    system.workloads.repository.create(record)
    system.service.bind_instance(record['id'], instance_id='no-metrics-instance', host_id='source', release_id='r')
    current = system.workloads.authenticate('Bearer ' + runtime.environment['PLATFORM_RUNTIME_CREDENTIAL'])
    assert system.service.resolve(current, ResolveRoute(bindingId='vpn-ai'))['exitId'] == 'de'
    assert system.workloads.present(current).zoneId is None
    assert_error('forbidden', lambda: system.workloads.refresh(current))


def test_runtime_identity_migration_preserves_existing_credentials(system):
    from sqlalchemy import delete, inspect
    from platform_backend.modules.observability.repository import workload_identities
    from platform_backend.modules.vps.schema import initialize, versions
    with system.store.engine.begin() as connection:
        rows = [dict(row) for row in connection.execute(select(workload_identities)).mappings()]
        workload_identities.drop(connection)
        workload_identities.c.zone_id.nullable = False
        try:
            workload_identities.create(connection)
        finally:
            workload_identities.c.zone_id.nullable = True
        connection.execute(insert(workload_identities), rows)
        connection.execute(delete(versions).where(versions.c.version == 29))
    initialize(system.store.engine)
    assert system.workloads.authenticate(system.authorization)['id'] == system.workload['id']
    with system.store.engine.connect() as connection:
        column = next(item for item in inspect(connection).get_columns('observability_workload_identities') if item['name'] == 'zone_id')
        assert column['nullable'] is True
        assert connection.exec_driver_sql('PRAGMA foreign_key_check').all() == []


def test_controller_inventory_is_scoped_and_does_not_expose_node_credentials(system):
    from platform_backend.modules.network.egress_contracts import ControllerConfiguration
    from sqlalchemy import update
    row = system.store.host("de")
    public = json.loads(row["public"])
    public.update(sshHost="192.0.2.50", sshPassword="never-export", agentToken="never-export")
    public["labels"]["private.custom"] = "never-export"
    with system.store.engine.begin() as connection:
        connection.execute(update(hosts).where(hosts.c.id == "de").values(
            public=json.dumps(public), mesh_ip="10.99.0.5", credential="never-export"))
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    view = ControllerConfiguration.model_validate(system.service.controller_configuration(controller))
    assert {node.vpsId for node in view.nodes} == {"source", "ru1", "ru2", "de", "nl"}
    assert 0 < view.validUntil - view.issuedAt <= 60
    de = next(node for node in view.nodes if node.vpsId == "de")
    assert de.transportHost == "192.0.2.50" and de.meshAddress == "10.99.0.5"
    assert "never-export" not in view.model_dump_json()


def test_controller_receives_revocations_for_revoked_deleted_and_detached_sources(system):
    from sqlalchemy import delete, update
    from platform_backend.modules.observability.repository import workload_identities
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    revoked, _ = system.identity()
    removed, _ = system.identity()
    detached, _ = system.identity(host="unassigned")
    system.workloads.repository.revoke(revoked["id"])
    with system.store.engine.begin() as connection:
        connection.execute(delete(workload_identities).where(workload_identities.c.id == removed["id"]))
        connection.execute(update(hosts).where(hosts.c.id == "unassigned").values(status="detached"))
    view = system.service.controller_configuration(controller)
    assert set(view["revokedSubjects"]) == {item["id"] for item in (revoked, removed, detached)}


def test_controller_rechecks_identity_after_signing_key_read(system, monkeypatch):
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    reveal = system.service.proxy_signing_key
    def revoke_during_reveal(*args, **kwargs):
        result = reveal(*args, **kwargs)
        system.workloads.repository.revoke(controller["id"])
        return result
    monkeypatch.setattr(system.service, "proxy_signing_key", revoke_during_reveal)
    assert_error("forbidden", lambda: system.service.controller_configuration(controller))


def test_controller_rejects_mixed_revision_during_signing_key_read(system, monkeypatch):
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    reveal = system.service.proxy_signing_key
    def change_during_reveal(*args, **kwargs):
        result = reveal(*args, **kwargs)
        with system.service.repository.transaction() as records:
            revision, raw = records.config()
            records.save_config(revision + 1, raw)
        return result
    monkeypatch.setattr(system.service, "proxy_signing_key", change_during_reveal)
    assert_error("revision_mismatch", lambda: system.service.controller_configuration(controller))


def test_controller_fails_closed_on_out_of_band_exit_role_removal(system):
    row = system.store.host("de")
    public = json.loads(row["public"])
    del public["labels"]["vpn.exit"]
    system.store.save_host("de", public=json.dumps(public))
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    assert_error("unavailable", lambda: system.service.controller_configuration(controller))


def test_controller_disables_deleted_catalog_binding_without_rewriting_desired_config(system, monkeypatch):
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    one = system.service.catalog.one
    def catalog_one(kind, ident, *, connection=None):
        if kind == "services" and ident == "svc-ai":
            raise DomainError("not_found", "Service was removed")
        return one(kind, ident, connection=connection)
    monkeypatch.setattr(system.service.catalog, "one", catalog_one)
    result = system.service.controller_configuration(controller)
    assert result["disabledBindingIds"] == ["binding-ai"]
    assert result["configuration"]["bindings"][0]["enabled"] is True


def wg_ingress():
    import base64
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    key = X25519PrivateKey.generate()
    private = base64.b64encode(key.private_bytes(serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw, serialization.NoEncryption())).decode()
    public = base64.b64encode(key.public_key().public_bytes(serialization.Encoding.Raw,
        serialization.PublicFormat.Raw)).decode()
    return dict(vpsId="ru1", endpoint="vpn.example.test:51874", publicKey=public,
        serverAddresses=["10.203.0.1/16", "fd42:203::1/64"], dns=["1.1.1.1", "1.0.0.1"]), private


def test_ingress_descriptor_requires_role_and_isolates_management_interfaces(system):
    from pydantic import ValidationError
    from platform_backend.modules.network.egress_contracts import WireGuardIngress
    ingress, private = wg_ingress()
    for changed in (dict(endpoint="0.0.0.0:51874"), dict(endpoint="https://example.test:51874"),
                    dict(endpoint="127.0.0.1:51874"), dict(interface="wg-access"), dict(interface="wg-platform"),
                    dict(serverAddresses=["8.8.8.8/24", "fd42:77::1/64"]),
                    dict(publicKey="invalid")):
        with pytest.raises(ValidationError):
            WireGuardIngress.model_validate({**ingress, **changed})
    raw = InternetConfiguration.model_validate(system.config).model_dump(mode="json")
    raw["ingresses"] = [{**ingress, "vpsId": "ru2"}]
    with pytest.raises(ValidationError):
        InternetConfiguration.model_validate(raw)


def test_application_replicas_can_read_public_ingress_but_not_control(system):
    from platform_backend.modules.network.egress_contracts import ApplicationConfiguration
    ingress, private = wg_ingress()
    secret = system.service.secrets.create(ADMIN, "Ingress private", "test", [], private)
    raw = InternetConfiguration.model_validate(system.config).model_dump(mode="json")
    raw["ingresses"] = [{**ingress, "privateKeySecretRef": secret.id}]
    system.service.configure(ADMIN, raw, 1, "add-ingress")
    replica, _ = system.identity(service_id="svc-vpn", host="source")
    view = ApplicationConfiguration.model_validate(system.service.application_configuration(replica))
    assert view.ingresses[0].endpoint == "vpn.example.test:51874"
    assert secret.id not in view.model_dump_json() and private not in view.model_dump_json()
    assert "verificationKeys" not in view.model_dump_json()
    assert_error("forbidden", lambda: system.service.controller_configuration(replica))
    assert_error("forbidden", lambda: system.service.report(system.observations(2), workload=replica))
    assert_error("forbidden", lambda: system.service.application_configuration(system.workload))
    system.workloads.repository.revoke(replica["id"])
    assert_error("forbidden", lambda: system.service.application_configuration(replica))


def test_ingress_private_secret_must_match_public_key(system):
    ingress, private = wg_ingress()
    secret = system.service.secrets.create(ADMIN, "Wrong ingress private", "test", [], wg_ingress()[1])
    raw = InternetConfiguration.model_validate(system.config).model_dump(mode="json")
    raw["ingresses"] = [{**ingress, "privateKeySecretRef": secret.id}]
    assert_error("invalid_input", lambda: system.service.configure(ADMIN, raw, 1, "wrong-ingress-key"))
    assert system.service.get_configuration(ADMIN)["revision"] == 1


def test_device_apply_revision_is_preserved_in_typed_observation(system):
    values = system.observations(2)
    values[0]["deviceRevision"] = 1234
    values[0]["devicePolicyHash"] = "sha256:" + "a" * 64
    system.service.report(values, actor=ADMIN)
    replica, _ = system.identity(service_id="svc-vpn")
    view = system.service.application_configuration(replica)
    assert next(o for o in view["observations"] if o["vpsId"] == "ru1")["deviceRevision"] == 1234
    assert next(o for o in view["observations"] if o["vpsId"] == "ru1")["devicePolicyHash"] == "sha256:" + "a" * 64


def test_transport_allocations_are_explicit_stable_and_not_full_mesh(system):
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    initial = system.service.controller_configuration(controller)["allocations"]
    assert {(a["gatewayVpsId"], a["exitVpsId"]) for a in initial} == {("ru1", "de"), ("ru1", "nl"), ("ru2", "de")}
    assert all(a["active"] and a["incarnation"] == 1 for a in initial)
    assert len({ip for a in initial for ip in (a["entryAddress4"], a["exitAddress4"])}) == 6
    assert len({a["localSshPort"] for a in initial}) == 3
    # Retry and service restart retain actual port/IP/TUN allocations.
    system.service.configure(ADMIN, system.config, 0, "initial")
    reconstructed = InternetEgressService(EgressRepository(system.store.engine), Catalog(), system.store,
        system.service.secrets, system.workloads)
    assert reconstructed.controller_configuration(controller)["allocations"] == initial


def test_transport_retirement_does_not_reassign_slots_and_reactivation_changes_incarnation(system):
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    initial = system.service.controller_configuration(controller)["allocations"]
    raw = InternetConfiguration.model_validate(system.config).model_dump(mode="json")
    raw["topology"]["pools"][0]["exits"] = ["de"]
    system.service.configure(ADMIN, raw, 1, "remove-nl")
    retired = system.service.controller_configuration(controller)["allocations"]
    old_nl = next(a for a in retired if a["exitVpsId"] == "nl")
    assert not old_nl["active"]
    system.service.configure(ADMIN, system.config, 2, "restore-nl")
    after = system.service.controller_configuration(controller)["allocations"]
    new_nl = next(a for a in after if a["exitVpsId"] == "nl")
    assert new_nl["incarnation"] == 2 and new_nl["active"]
    assert new_nl["id"] == old_nl["id"] and new_nl["entryAddress4"] == old_nl["entryAddress4"]
    assert {(a["id"], a["routeTable"], a["localSshPort"]) for a in initial} == {(a["id"], a["routeTable"], a["localSshPort"]) for a in after}


def test_transport_realm_changes_and_management_overlap_are_rejected_atomically(system):
    for network in ("10.205.0.0/16", "10.77.0.0/16"):
        raw = InternetConfiguration.model_validate(system.config).model_dump(mode="json")
        raw["transportAddressSpace"]["ipv4Network"] = network
        assert_error("invalid_input", lambda: system.service.configure(ADMIN, raw, 1, "bad-realm-"+network))
    assert system.service.get_configuration(ADMIN)["revision"] == 1
    with system.store.engine.connect() as connection:
        assert len(connection.execute(select(jobs)).all()) == 1


def test_transport_capacity_failure_does_not_publish_config_or_job(system):
    from platform_backend.modules.network.egress_repository import transport_links, transport_space
    from sqlalchemy import delete
    # Isolated empty allocator simulates a newly configured small realm.
    with system.store.engine.begin() as connection:
        connection.execute(delete(transport_links)); connection.execute(delete(transport_space))
    raw = InternetConfiguration.model_validate(system.config).model_dump(mode="json")
    raw["transportAddressSpace"]["ipv4Network"] = "10.204.0.0/30"
    assert_error("invalid_input", lambda: system.service.configure(ADMIN, raw, 1, "capacity"))
    assert system.service.get_configuration(ADMIN)["revision"] == 1
    with system.store.engine.connect() as connection:
        assert connection.execute(select(transport_links)).all() == []
        assert len(connection.execute(select(jobs)).all()) == 1


def test_retiring_all_links_does_not_require_clearing_reserved_transport_realm(system):
    raw = InternetConfiguration.model_validate(system.config).model_dump(mode="json")
    for pool in raw["topology"]["pools"]: pool["exits"] = []
    raw["transportAddressSpace"] = None
    system.service.configure(ADMIN, raw, 1, "all-off")
    controller, _ = system.identity(host="ru1", service_id="svc-vpn")
    assert all(not a["active"] for a in system.service.controller_configuration(controller)["allocations"])


def test_migration_30_adds_transport_tables_without_replacing_existing_identity(system):
    from sqlalchemy import delete, inspect
    from platform_backend.modules.vps.schema import initialize, versions
    from platform_backend.modules.network.egress_repository import transport_links, transport_space
    with system.store.engine.begin() as connection:
        transport_links.drop(connection)
        transport_space.drop(connection)
        connection.execute(delete(versions).where(versions.c.version == 30))
    initialize(system.store.engine)
    with system.store.engine.connect() as connection:
        assert {"internet_transport_links", "internet_transport_space"} <= set(inspect(connection).get_table_names())
    assert system.workloads.authenticate(system.authorization)["id"] == system.workload["id"]
    assert system.service.get_configuration(ADMIN)["revision"] == 1


def test_new_transport_allocations_skip_fixed_endpoints_without_moving_existing_slots(system):
    from platform_backend.modules.network.egress_repository import transport_links,transport_space
    from sqlalchemy import delete
    with system.store.engine.begin() as connection:
        connection.execute(delete(transport_links));connection.execute(delete(transport_space))
    raw=InternetConfiguration.model_validate(system.config).model_dump(mode="json")
    raw['transportAddressSpace'].update(ipv4Network='10.204.0.0/28',firstLocalPort=22472)
    system.service.configure(ADMIN,raw,1,'fixed-service-ports')
    controller,_=system.identity(host='ru1',service_id='svc-vpn')
    initial=system.service.controller_configuration(controller)['allocations']
    assert [item['localSshPort'] for item in initial]==[22472,22474,22475]
    assert [item['entryAddress4'] for item in initial]==['10.204.0.1','10.204.0.9','10.204.0.13']
    system.service.configure(ADMIN,raw,2,'fixed-service-ports-repeat')
    assert system.service.controller_configuration(controller)['allocations']==initial
    # A pre-existing invalid allocation must be explicitly migrated, never silently moved.
    from platform_backend.modules.vps.control_routes import check_data_ports
    with system.store.engine.connect() as connection:
        with pytest.raises(ValueError,match='reserved fixed'):
            check_data_ports(connection,[{**initial[0],'localSshPort':22473}])


def test_runtime_configuration_works_with_one_database_connection(system):
    """A lock holder must not need a second checkout to finish its request."""
    from sqlalchemy import create_engine

    controller, _ = system.identity("ru1", "svc-vpn")
    engine = system.store.engine
    limited = create_engine(engine.url, pool_size=1, max_overflow=0, pool_timeout=0.1)
    engine.dispose()
    engine.pool = limited.pool
    try:
        result = system.service.controller_configuration(controller)
        assert result["revision"] == 1
        result = system.service.application_configuration(controller)
        assert result["revision"] == 1
        assert engine.pool.checkedout() == 0
    finally:
        limited.dispose()


@pytest.mark.parametrize('missing', ['exit', 'family', 'target', 'proxy', 'link'])
def test_negative_discovery_does_not_read_native_proofs_without_observed_path(system, missing):
    values = system.observations(2)
    for value in values:
        if value['vpsId'] in ('de', 'nl'):
            if missing == 'exit': value['ready'] = False
            if missing == 'family': value['ipFamilies'] = []
            if missing == 'target': value['readyTargets'] = []
        else:
            if missing == 'proxy': value['ready'] = False
            if missing == 'link': value['readyExits'] = []
    system.service.report(values, actor=ADMIN)
    def forbidden_read(records):
        pytest.fail('A route with no observed candidate must not read native credentials/proofs')
    system.service.transport_health = forbidden_read
    system.service.relay_health = forbidden_read
    assert_error('unavailable', lambda: resolve(system))
    assert_error('not_found', lambda: resolve(system, routeSessionId='route_missing'))
    with system.store.engine.connect() as connection:
        assert connection.execute(select(sessions)).first() is None


def test_observed_route_still_requires_native_transport_proof(system):
    system.service.transport_health = lambda records,**kw: {}
    assert_error('unavailable', lambda: resolve(system))


def test_observed_route_still_requires_native_relay_proof(system):
    system.service.relay_health = lambda records,**kw: {}
    assert_error('unavailable', lambda: resolve(system))
