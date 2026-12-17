from sqlalchemy import update
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps.tests.support import store as store
from platform_backend.modules.observability.site_migration_ownership import SiteOwnership, held
from platform_backend.modules.observability.repository import deployments
from .test_storage_recovery import setup_zone
from .test_migration_job_authority import grant as grant


def test_site_cas_preserves_credentials_and_signing_identity(store):
    repo, zone, _, _ = setup_zone(store)
    calls = []
    ownership = SiteOwnership(store, lambda *args: calls.append(args[1:]))
    parent = {'id': 'parent', 'sourceVpsId': 'vps_one', 'targetVpsId': 'vps_legacy'}
    expected = zone.model_dump(mode='json')
    before = repo.deployment_records(zone.id)
    key = repo.signing_key(zone.id)
    ownership.acquire(parent, expected)
    with store.engine.connect() as c:
        assert held(c, zone.id)
    ownership.adopt_site(parent, expected, 'primary', '10.77.0.9', 'dc-c', {'ready': True, 'ingestionStarted': False})
    # Resume after a crash between database commit and parent checkpoint.
    ownership.adopt_site(parent, expected, 'primary', '10.77.0.9', 'dc-c', {'ready': True, 'ingestionStarted': False})
    after = repo.deployment_records(zone.id)
    assert [(r['id'], r['credential']) for r in after] == [(r['id'], r['credential']) for r in before]
    assert repo.signing_key(zone.id) == key
    assert repo.one(zone.id).primary.vpsId == 'vps_legacy'
    ownership.release(parent, zone.id)
    with store.engine.connect() as c:
        assert not held(c, zone.id)
    assert len(calls) == 4


def test_stale_deployment_rejects_adoption_and_retains_hold(store):
    repo, zone, _, _ = setup_zone(store)
    ownership = SiteOwnership(store, lambda *args: None)
    parent = {'id': 'parent', 'sourceVpsId': 'vps_one', 'targetVpsId': 'vps_legacy'}
    expected = zone.model_dump(mode='json')
    ownership.acquire(parent, expected)
    with store.engine.begin() as c:
        c.execute(update(deployments).where(deployments.c.zone_id == zone.id).values(generation=99))
    with pytest.raises(DomainError):
        ownership.adopt_site(parent, expected, 'primary', '10.77.0.9', 'dc-c', {'ready': True, 'ingestionStarted': False})
    with store.engine.connect() as c:
        assert held(c, zone.id)
    assert repo.one(zone.id).primary.vpsId == 'vps_one'


def test_non_owner_and_early_release_fail_closed(store):
    repo, zone, _, _ = setup_zone(store)
    ownership = SiteOwnership(store, lambda *args: None)
    parent = {'id': 'parent', 'sourceVpsId': 'vps_one', 'targetVpsId': 'vps_legacy'}
    ownership.acquire(parent, zone.model_dump(mode='json'))
    with pytest.raises(DomainError):
        ownership.release(parent, zone.id)
    with pytest.raises(DomainError):
        ownership.acquire({**parent, 'id': 'other'}, zone.model_dump(mode='json'))


def test_held_owner_scope_can_reconcile_without_releasing_parent_hold(store, grant):
    _, authority, _ = grant
    _, zone, _, _ = setup_zone(store)
    owner = SiteOwnership(store, lambda *args: None)
    parent = {'id': 'parent', 'sourceVpsId': 'vps_one', 'targetVpsId': 'vps_legacy'}
    owner.acquire(parent, zone.model_dump(mode='json'))
    with store.engine.connect() as c:
        assert held(c, zone.id)
        authority.current_migration = lambda: 'parent'
        assert not held(c, zone.id)
        authority.current_migration = lambda: 'foreign'
        assert held(c, zone.id)


def test_migration_missing_identity_does_not_generate_replacement(store):
    from sqlalchemy import select
    from platform_backend.modules.observability.repository import signing_keys
    from platform_backend.modules.observability.site_migration_ownership import existing_signing_key
    repo, zone, _, _ = setup_zone(store)
    with pytest.raises(DomainError, match='required'):
        existing_signing_key(store, zone.id)
    with store.engine.connect() as c:
        assert c.scalar(select(signing_keys.c.zone_id).where(signing_keys.c.zone_id == zone.id)) is None
    original = repo.signing_key(zone.id)
    assert existing_signing_key(store, zone.id) == original
