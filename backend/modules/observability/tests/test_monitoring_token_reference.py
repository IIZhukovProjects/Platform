"""Private Telegram references resolve only for authorized native delivery."""

import json

import pytest
from pydantic import ValidationError
from sqlalchemy import insert, select, update

from platform_backend.api.observability.requests import ConfigureMonitoring
from platform_backend.api.tests.support import api
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.secret_storage import EncryptedSecretStorage
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.observability.monitoring import MonitoringService
from platform_backend.modules.observability.monitoring_repository import MonitoringRepository, monitoring
from platform_backend.modules.observability.repository import ZoneRepository
from platform_backend.modules.projects.repository import ProjectRepository
from platform_backend.modules.projects.service import ProjectService
from platform_backend.modules.secrets.models import Availability
from platform_backend.modules.secrets.protected_credentials import internal_credentials
from platform_backend.modules.secrets.repository import SecretRepository
from platform_backend.modules.secrets.service import SecretService
from platform_backend.modules.vps.repository import jobs
from platform_backend.modules.vps.state_repository import audit_events
from platform_backend.modules.vps.tests.support import store
from platform_vps_worker import monitoring as worker
from platform_vps_worker.notifications import set_telegram_delivery

from .test_monitoring import zone


ADMIN = Principal("fixture-admin", True)
FIRST_TOKEN = "123456789:" + "a" * 36
SECOND_TOKEN = "123456789:" + "b" * 36
LEGACY_TOKEN = "123456789:" + "c" * 36
HOST = "vps_one"


@pytest.fixture
def setup(store):
    catalog = ProjectRepository(store.engine)
    projects = ProjectService(catalog, {})
    platform = projects.create_project(ADMIN, "Platform")
    another = projects.create_project(ADMIN, "Another")
    vault = SecretService(
        SecretRepository(store.engine), catalog, EncryptedSecretStorage(store.config, store.cipher),
    )
    secret = vault.create(ADMIN, "Bot fixture", "", [Availability(projectId=platform.id)], FIRST_TOKEN)
    return store, zone(store), platform.id, another.id, vault, secret


def configure(setup, *, actor=ADMIN, project=None, reference=None, revision=0):
    store, zone_id, platform, _, _, secret = setup
    return MonitoringService(ZoneRepository(store)).configure(
        actor, zone_id, HOST, project or platform, revision, None, "123",
        token_reference=reference or secret.id,
    )


def test_put_contract_accepts_one_credential_source():
    fields = {"vpsId": HOST, "revision": 0, "telegramChatId": "123"}
    assert ConfigureMonitoring(**fields, telegramToken=LEGACY_TOKEN).telegramToken.get_secret_value() == LEGACY_TOKEN
    assert ConfigureMonitoring(**fields, telegramTokenSecretRef="sec_" + "a" * 32).telegramToken is None
    for extra in ({}, {"telegramToken": "invalid"}, {"telegramTokenSecretRef": "invalid"},
                  {"telegramToken": LEGACY_TOKEN, "telegramTokenSecretRef": "sec_" + "a" * 32}):
        with pytest.raises(ValidationError):
            ConfigureMonitoring(**fields, **extra)


def test_http_reference_put_and_get_emit_only_public_metadata(setup, api):
    _, zone_id, platform, _, _, secret = setup
    path = f"/api/v1/observability/zones/{zone_id}/monitoring"
    body = {"vpsId": HOST, "revision": 0, "platformProjectId": platform,
            "telegramChatId": "123", "telegramTokenSecretRef": secret.id}
    both = api.put(path, json={**body, "telegramToken": LEGACY_TOKEN})
    assert both.status_code == 422 and LEGACY_TOKEN not in both.text
    saved = api.put(path, json=body)
    assert saved.status_code == 200 and saved.json()["telegramTokenSecretRef"] == secret.id
    assert saved.json()["telegramEnabled"] is False
    fresh = api.get(path)
    assert fresh.status_code == 200 and fresh.json() == saved.json()
    assert "telegramSecretVersion" not in fresh.json() and FIRST_TOKEN not in fresh.text


def test_reference_migration_keeps_native_pause_and_removes_legacy_snapshot(setup, monkeypatch):
    store, zone_id, platform, _, vault, secret = setup
    repository = MonitoringRepository(store)
    repository.save(zone_id, HOST, platform, 0, LEGACY_TOKEN, "123")
    repository.set_telegram(zone_id, False, 0, ADMIN)
    assert repository.telegram_result(zone_id, 1)
    original = repository.credentials(zone_id)
    monkeypatch.setattr(EncryptedSecretStorage, "decrypt", lambda *_: pytest.fail("A paused token must not be decrypted"))
    config = configure(setup, revision=1)
    assert config.generation == 2 and config.enabled
    assert not config.telegramEnabled
    assert config.telegramAppliedRevision == config.telegramRevision == 1
    assert config.telegramTokenSecretRef == secret.id
    credentials = repository.credentials(zone_id)
    assert "token" not in credentials
    assert credentials == {key: value for key, value in original.items() if key != "token"}
    assert [event.action for event in vault.history(ADMIN, secret.id, audit=True)] == ["create"]
    with store.engine.connect() as connection:
        row = connection.execute(select(monitoring)).mappings().one()
        entries = connection.execute(select(audit_events).where(
            audit_events.c.action == "observability.monitoring.configure",
        )).mappings().all()
    assert len(entries) == 1 and entries[0]["actor"] == ADMIN.user_id
    assert json.loads(entries[0]["details"])["credentialRef"] == secret.id
    assert all(value not in str(row) + str(entries) for value in (FIRST_TOKEN, LEGACY_TOKEN))


def test_paused_reference_can_keep_existing_chat_and_collector_generation(setup, api, monkeypatch):
    store, zone_id, platform, _, _, secret = setup
    repository = MonitoringRepository(store)
    path = f"/api/v1/observability/zones/{zone_id}/monitoring"
    adoption = {"vpsId": HOST, "revision": 0, "platformProjectId": platform,
                "telegramTokenSecretRef": secret.id}
    assert api.put(path, json={**adoption, "telegramTokenSecretRef": None,
                              "telegramToken": LEGACY_TOKEN}).status_code == 422
    assert api.put(path, json=adoption).status_code == 409
    repository.save(zone_id, HOST, platform, 0, LEGACY_TOKEN, "-321", [HOST])
    adoption.update(revision=1, platformApiVpsIds=[HOST])
    assert api.put(path, json=adoption).status_code == 409
    repository.desired_catalog(zone_id, "fixture-catalog")
    repository.set_telegram(zone_id, False, 0, ADMIN)
    assert api.put(path, json=adoption).status_code == 409
    assert repository.telegram_result(zone_id, 1)
    monkeypatch.setattr("platform_backend.modules.observability.monitoring.active_host",
                        lambda *_: pytest.fail("Credential adoption must not bootstrap a host"))
    assert api.put(path, json={**adoption, "platformApiVpsIds": []}).status_code == 409
    response = api.put(path, json=adoption)
    assert response.status_code == 200 and response.json()["telegramTokenSecretRef"] == secret.id
    assert "-321" not in response.text and not response.json()["telegramEnabled"]
    config = repository.get(zone_id)
    assert config.generation == 2 and config.hostCollectorGeneration == 1
    assert config.catalogDigest == "fixture-catalog" and config.telegramAppliedRevision == 1
    assert repository.credentials(zone_id)["chatId"] == "-321"
    assert repository.credentials(zone_id)["token"] == LEGACY_TOKEN


def test_paused_reference_requires_receipt_from_each_current_site(setup, api):
    from platform_backend.modules.observability.models import ZonePlacement
    from platform_backend.modules.observability.repository import zones

    store, zone_id, platform, _, _, secret = setup
    repository = MonitoringRepository(store)
    repository.save(zone_id, HOST, platform, 0, LEGACY_TOKEN, "-321")
    repository.set_telegram(zone_id, False, 0, ADMIN)
    assert repository.telegram_result(zone_id, 1)
    zone = ZoneRepository(store).one(zone_id).model_copy(update={
        "ingestionMode": "available-site",
        "recovery": ZonePlacement(vpsId="vps_two", failureDomain="recovery"),
    })
    with store.engine.begin() as connection:
        connection.execute(update(zones).where(zones.c.id == zone_id).values(payload=zone.model_dump_json()))
    response = api.put(f"/api/v1/observability/zones/{zone_id}/monitoring", json={
        "vpsId": HOST, "revision": 1, "platformProjectId": platform,
        "telegramTokenSecretRef": secret.id,
    })
    assert response.status_code == 409
    assert repository.get(zone_id).telegramAppliedRevision == 1
    assert repository.credentials(zone_id)["token"] == LEGACY_TOKEN


def test_paused_reference_accepts_exact_legacy_single_site_command_receipt(setup, api):
    store, zone_id, platform, _, _, secret = setup
    repository = MonitoringRepository(store)
    repository.save(zone_id, HOST, platform, 0, LEGACY_TOKEN, "-321")
    repository.set_telegram(zone_id, False, 0, ADMIN)
    assert repository.telegram_result(zone_id, 1)
    old = repository.get(zone_id).model_copy(update={"telegramSiteRevisions": {}})
    with store.engine.begin() as connection:
        connection.execute(update(monitoring).where(monitoring.c.zone_id == zone_id)
                           .values(payload=old.model_dump_json()))
        job_id = connection.scalar(select(jobs.c.id).where(jobs.c.kind == "observability.telegram-delivery"))
        result = {"telegramEnabled": False, "revision": 1, "commandId": "foreign"}
        connection.execute(update(jobs).where(jobs.c.id == job_id)
                           .values(status="succeeded", result=json.dumps(result)))
    body = {"vpsId": HOST, "revision": 1, "platformProjectId": platform, "telegramTokenSecretRef": secret.id}
    path = f"/api/v1/observability/zones/{zone_id}/monitoring"
    assert api.put(path, json=body).status_code == 409
    with store.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.id == job_id).values(result="null"))
    assert api.put(path, json=body).status_code == 409
    with store.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.id == job_id)
                           .values(result=json.dumps({**result, "commandId": job_id})))
    assert api.put(path, json=body).status_code == 200
    assert repository.credentials(zone_id)["chatId"] == "-321"
    assert repository.credentials(zone_id)["token"] == LEGACY_TOKEN


def test_reference_requires_active_platform_project_scope_and_reveal_grant(setup):
    store, zone_id, platform, another, vault, secret = setup
    base_grants = ("platform", None, ("observability.zone.manage", "observability.alerts.channels.manage"))
    wrong_grant = Principal("operator", False, (base_grants, ("project", another, ("secret.reveal",))))
    with pytest.raises(DomainError, match="secret.reveal"):
        configure(setup, actor=wrong_grant)
    with pytest.raises(DomainError, match="Platform project"):
        configure(setup, project=another)
    wrong_secret = vault.create(ADMIN, "Other", "", [Availability(projectId=another)], FIRST_TOKEN)
    with pytest.raises(DomainError, match="project scope"):
        configure(setup, reference=wrong_secret.id)
    scoped = Principal("operator", False, (base_grants, ("project", platform, ("secret.reveal",))))
    with store.engine.begin() as connection:
        connection.execute(insert(internal_credentials).values(secret_id=wrong_secret.id, purpose="fixture"))
    with pytest.raises(DomainError, match="control credentials"):
        configure(setup, actor=scoped, reference=wrong_secret.id)
    vault.archive(ADMIN, secret.id, secret.revision)
    with pytest.raises(DomainError, match="archived"):
        configure(setup, actor=scoped)
    assert MonitoringRepository(store).get(zone_id) is None


def test_audit_failure_rolls_back_binding_and_keeps_encrypted_legacy_record(setup, monkeypatch):
    store, zone_id, platform, _, _, _ = setup
    repository = MonitoringRepository(store)
    repository.save(zone_id, HOST, platform, 0, LEGACY_TOKEN, "123")

    def fail_audit(*args, **kwargs):
        raise RuntimeError("fixture refused audit write")

    monkeypatch.setattr("platform_backend.modules.observability.monitoring_repository.audit", fail_audit)
    with pytest.raises(RuntimeError, match="refused audit"):
        configure(setup, revision=1)
    assert repository.get(zone_id).generation == 1
    assert repository.get(zone_id).telegramTokenSecretRef is None
    assert repository.credentials(zone_id)["token"] == LEGACY_TOKEN
    with store.engine.connect() as connection:
        raw = connection.scalar(select(monitoring.c.payload))
    assert "telegramTokenSecretRef" not in raw


def central_job(store):
    worker.schedule_monitoring(store)
    return next(
        job for job in store.list_jobs()
        if job["kind"] == worker.KIND and job["status"] == "queued"
    )


def finish(store, job, status="succeeded"):
    with store.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.id == job["id"]).values(status=status))


def capture_agent(monkeypatch, results):
    class Native:
        def __init__(self, _store):
            pass

        def call(self, node, action, payload, context, step, *, feature):
            context.check()
            results.append((node, action, payload["files"], context.job["generation"]))
            return {"applied": True}

    monkeypatch.setattr(worker, "AgentTasks", Native)


def authorize_enable(store, zone_id, repo):
    config = repo.set_telegram(zone_id, True, 0, ADMIN)
    job = next(job for job in store.list_jobs() if job["kind"] == "observability.telegram-delivery")
    assert config.telegramEnablePendingRevision == 1
    assert all(token not in job["input"] for token in (FIRST_TOKEN, SECOND_TOKEN, LEGACY_TOKEN))
    assert set_telegram_delivery(
        store, job, client_factory=lambda *_: pytest.fail("Referenced token must not use command arguments"),
    ) == {"authorized": True, "revision": 1}
    finish(store, job)


def test_paused_reference_renderer_has_no_token_or_secret_value_lookup(setup, monkeypatch):
    store, zone_id, _, _, vault, secret = setup
    assert not configure(setup).telegramEnabled
    monkeypatch.setattr(worker, "current_version", lambda *_: pytest.fail("Paused delivery must not check versions"))
    monkeypatch.setattr(worker, "reveal_token", lambda *_: pytest.fail("Paused delivery must not reveal"))
    received = []
    capture_agent(monkeypatch, received)
    worker.apply_monitoring(store, central_job(store))
    files = received[0][2]
    assert files["telegram-token"] == ""
    assert json.loads(files["alertmanager.json"])["receivers"] == [{"name": "telegram"}]
    assert [event.action for event in vault.history(ADMIN, secret.id, audit=True)] == ["create"]
    assert MonitoringRepository(store).get(zone_id).telegramAppliedRevision == 0


def test_enable_rotation_and_archive_update_only_central_bundle_and_fail_closed(setup, monkeypatch):
    store, zone_id, _, _, vault, secret = setup
    repository = MonitoringRepository(store)
    configure(setup)
    received = []
    capture_agent(monkeypatch, received)
    pending = repository.set_telegram(zone_id, True, 0, ADMIN)
    assert pending.telegramEnablePendingRevision == 1
    blocked = central_job(store)
    worker.apply_monitoring(store, blocked)
    finish(store, blocked)
    assert received[-1][2]["telegram-token"] == ""
    # The existing queued permission and operation must authorize before any
    # native call can consume the secret. No outbound command is sent here.
    job = next(job for job in store.list_jobs() if job["kind"] == "observability.telegram-delivery")
    result = set_telegram_delivery(store, job, client_factory=lambda *_: pytest.fail("No generic command"))
    assert result == {"authorized": True, "revision": 1}
    finish(store, job)
    for job in store.list_jobs():
        if job["kind"] == worker.HOST_KIND:
            finish(store, job)
    first = central_job(store)
    worker.apply_monitoring(store, first)
    finish(store, first)
    assert received[-1][2]["telegram-token"] == FIRST_TOKEN
    assert repository.get(zone_id).telegramAppliedRevision == 1

    rotated = vault.update(ADMIN, secret.id, secret.revision, {}, SECOND_TOKEN)
    second = central_job(store)
    assert worker.apply_monitoring(store, first) == {"superseded": True}
    worker.apply_monitoring(store, second)
    finish(store, second)
    assert received[-1][2]["telegram-token"] == SECOND_TOKEN
    assert received[-1][3] > received[-2][3]
    assert repository.get(zone_id).telegramAppliedRevision == 2
    assert len([job for job in store.list_jobs() if job["kind"] == worker.HOST_KIND]) == 1

    vault.archive(ADMIN, secret.id, rotated.revision)
    revoked = central_job(store)
    worker.apply_monitoring(store, revoked)
    assert received[-1][2]["telegram-token"] == ""
    assert json.loads(received[-1][2]["alertmanager.json"])["receivers"] == [{"name": "telegram"}]
    final = repository.get(zone_id)
    assert final.telegramAppliedRevision == 2 and final.telegramRevision == 3
    assert final.telegramError == "TELEGRAM_CREDENTIAL_UNAVAILABLE"
    events = [event for event in vault.history(ADMIN, secret.id, audit=True) if event.action == "reveal"]
    assert [(event.actorId, event.version) for event in events] == [
        ("service:observability-telegram", 1), ("service:observability-telegram", 2),
    ]
    assert all(token not in json.dumps(store.list_jobs()) for token in (FIRST_TOKEN, SECOND_TOKEN))


def test_secret_rotated_between_audited_read_and_dispatch_fences_stale_token(setup, monkeypatch):
    store, zone_id, _, _, vault, secret = setup
    repository = MonitoringRepository(store)
    configure(setup)
    authorize_enable(store, zone_id, repository)
    job = central_job(store)

    class Native:
        def __init__(self, _store):
            pass

        def call(self, node, action, payload, context, step, *, feature):
            vault.update(ADMIN, secret.id, secret.revision, {}, SECOND_TOKEN)
            context.check()
            pytest.fail("A superseded token must never pass the dispatch checkpoint")

    monkeypatch.setattr(worker, "AgentTasks", Native)
    with pytest.raises(DomainError, match="changed before dispatch"):
        worker.apply_monitoring(store, job)
    assert repository.get(zone_id).telegramAppliedRevision == 0
