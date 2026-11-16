import json
from datetime import UTC, datetime

import pytest
from platform_backend.api.tests.support import store as store  # noqa: PLC0414 - pytest fixture
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.vps.client import agent_connection_scope
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.observability.collectors import ensure_default_collector
from platform_backend.modules.observability.models import (
    ObservabilityZone,
    ZonePlacement,
)
from platform_backend.modules.observability.otlp_gateway import (
    INFRASTRUCTURE_SCOPE,
    authenticate_host,
    tenant_id,
)
from platform_backend.modules.observability.repository import (
    BUNDLE_VERSION,
    CollectorRepository,
    ZoneRepository,
)
from platform_backend.modules.observability.service import CollectorService
from platform_backend.modules.vps.repository import hosts
from platform_vps_worker.worker import once
from sqlalchemy import insert


def test_standalone_collector_uses_target_host_and_skips_superseded_install(store):
    source = store.host("vps_one")
    with store.engine.begin() as connection:
        connection.execute(
            insert(hosts).values(
                {
                    **source,
                    "id": "vps_two",
                    "name": "two",
                    "mesh_ip": "10.77.0.2",
                }
            )
        )
    zones = ZoneRepository(store)
    zone = ObservabilityZone(
        id="obs_host_test",
        name=store.config.grafana_zone_name,
        primary=ZonePlacement(vpsId="vps_one", failureDomain="dc-a"),
        status="pending",
        createdAt=datetime.now(UTC),
    )
    zones.create(zone, {"primary": source})
    repository = CollectorRepository(store)
    ensure_default_collector(store, "vps_two")
    assert repository.get("vps_two") is None
    assert store.finish(
        store.claim("setup"), "succeeded", {"bundleVersion": BUNDLE_VERSION}
    )
    service = CollectorService(CollectorRepository(store), zones)
    actor = Principal("service:control", True)
    with pytest.raises(DomainError, match="Permission denied"):
        service.configure(Principal("viewer", False), zone.id, "vps_two", True, 0)
    with pytest.raises(DomainError, match="zone site"):
        service.configure(actor, zone.id, "vps_one", True, 0)
    ensure_default_collector(store, "vps_one")
    assert repository.get("vps_one") is None
    ensure_default_collector(store, "vps_two")
    automatic = repository.get("vps_two")
    assert automatic["enabled"]
    assert automatic["zone_id"] == zone.id
    ensure_default_collector(store, "vps_two")
    assert repository.get("vps_two") == automatic
    with pytest.raises(DomainError, match="configuration changed"):
        service.configure(actor, zone.id, "vps_two", True, 0)
    service.configure(actor, zone.id, "vps_two", False, 1)
    ensure_default_collector(store, "vps_two")
    assert not repository.get("vps_two")["enabled"]
    calls = []

    class Client:
        def __init__(self, *_):
            pass

        def close(self):
            pass

        def request(self, method, path, data=None):
            if path == "/v1/data/capabilities":
                return {"version": 1, "features": ["bundle-group-writable-directories"]}
            assert method == "POST" and path == "/v1/data/tasks"
            calls.append(data)
            if data["action"] == "inspect":
                result = {
                    "services": [
                        {"service": "host-collector", "state": "running"},
                        {
                            "service": "readiness",
                            "state": "running",
                            "health": "healthy",
                        },
                    ]
                }
            else:
                result = {"changed": True}
            return {"status": "succeeded", "result": result}

    with agent_connection_scope(Client):
        assert once(store, "test", lane="control")
        assert not calls
        assert once(store, "test", lane="control")
        assert [item["action"] for item in calls] == ["stop"]
        service.configure(actor, zone.id, "vps_two", True, 2)
        assert once(store, "test", lane="control")
    applied = next(item for item in calls if item["action"] == "apply")
    assert applied["fence"] == 3_000_001
    payload = json.loads(applied["payload"])
    compose = json.loads(payload["files"]["compose.json"])
    config = json.loads(payload["files"]["collector.json"])
    assert config["extensions"]["health_check"]["endpoint"] == "10.77.0.2:43190"
    assert config["exporters"]["otlphttp"]["endpoint"] == "http://10.77.0.1:30001"
    credential = config["exporters"]["otlphttp"]["headers"]["Authorization"]
    assert authenticate_host(
        bytes.fromhex(zones.signing_key(zone.id)), credential
    ) == tenant_id(INFRASTRUCTURE_SCOPE)
    assert compose["services"]["host-collector"]["network_mode"] == "host"
    assert payload["directories"] == ["volume-host-collector"]
    status = service.list(actor, zone.id)[0]
    assert status.enabled and status.status == "succeeded" and status.generation == 3
    assert credential not in str(store.get_job(status.operationId))
