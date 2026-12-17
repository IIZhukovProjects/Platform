import json
from datetime import UTC, datetime

from platform_backend.api.tests.support import store as store
from platform_backend.infrastructure.vps.client import agent_connection_scope
from platform_backend.modules.observability.models import (
    ObservabilityZone,
    ZonePlacement,
)
from platform_backend.modules.observability.repository import ZoneRepository
from platform_vps_worker import worker
from platform_vps_worker.observability_bundle import JOURNAL_VOLUME, SERVICES, VOLUMES
from platform_vps_worker.observability_collector import VOLUME as COLLECTOR_VOLUME


def test_worker_retries_upgrade_and_applies_only_to_private_placement(store):
    repo = ZoneRepository(store)
    zone = ObservabilityZone(
        id="obs_sample",
        name="Example",
        primary=ZonePlacement(vpsId="vps_one", failureDomain="dc-a"),
        status="pending",
        createdAt=datetime.now(UTC),
    )
    repo.create(zone, {"primary": store.host("vps_one")})
    applied = []

    class Agent:
        upgraded = False

        def __init__(self, url, token):
            assert url == "http://agent"

        def close(self):
            pass

        def request(self, method, path, data=None):
            if path == "/v1/data/capabilities":
                return {
                    "version": 1,
                    "features": ["bundle-group-writable-directories"]
                    if self.upgraded
                    else [],
                }
            assert (method, path) == ("POST", "/v1/data/tasks")
            if data["action"] == "apply":
                applied.append(data)
                return {"status": "succeeded", "result": {"applied": True}}
            assert data["action"] == "inspect"
            return {
                "status": "succeeded",
                "result": {
                    "services": [
                        {"service": name, "state": "running", "health": "healthy"}
                        for name in SERVICES | {"host-collector"}
                    ]
                },
            }

    first = repo.deployment_records(zone.id)[0]
    with agent_connection_scope(Agent):
        assert worker.once(store, "test", lane="control")
        assert store.get_job(first["job_id"])["status"] == "needs_attention"
        assert not applied
        repo.retry(zone.id, "primary")
        second = repo.deployment_records(zone.id)[0]
        repo.retry(zone.id, "primary")
        assert repo.deployment_records(zone.id)[0]["job_id"] == second["job_id"]
        assert second["job_id"] != first["job_id"]
        Agent.upgraded = True
        assert worker.once(store, "test", lane="control")
    assert store.get_job(second["job_id"])["status"] == "succeeded"
    assert len(applied) == 1
    assert applied[0]["instanceId"] == "obs_sample-primary"
    assert applied[0]["fence"] == 2000001
    payload = json.loads(applied[0]["payload"])
    assert set(payload["directories"]) == set(VOLUMES) | {
        COLLECTOR_VOLUME,
        JOURNAL_VOLUME,
    }
    compose = json.loads(payload["files"]["compose.json"])
    assert [
        port["host_ip"]
        for service in compose["services"].values()
        for port in service.get("ports", ())
    ] == ["10.77.0.1", "10.77.0.1"]
    gateway = compose["services"]["otlp"]
    assert gateway["environment"]["OTLP_JOURNAL_PATH"] == "/journal/receipts.sqlite"
    assert "./volume-otlp-journal:/journal" in gateway["volumes"]
    collector = compose["services"]["host-collector"]
    assert collector["user"] == "0:999"
    assert collector["cap_drop"] == ["ALL"]
    assert set(collector["cap_add"]) == {"SYS_CHROOT", "DAC_READ_SEARCH"}
    assert payload["groupWritableDirectories"] == [COLLECTOR_VOLUME]
    assert "/:/hostfs:ro,rslave" in collector["volumes"]
    password = store.decrypt(second["credential"])["password"]
    assert password not in str(store.get_job(second["job_id"]))
    assert payload["files"]["signing-key"] == repo.signing_key(zone.id)
    assert payload["files"]["signing-key"] not in str(store.get_job(second["job_id"]))


def test_grafana_reads_the_same_infrastructure_tenant_as_host_ingestion():
    from platform_backend.modules.observability.otlp_gateway import (
        INFRASTRUCTURE_SCOPE,
        tenant_id,
    )
    from platform_vps_worker.observability_bundle import render_bundle

    bundle = render_bundle("10.77.0.2", 19001, "fixture", 30001, "00" * 32)
    sources = {
        item["uid"]: item for item in json.loads(bundle["grafana.json"])["datasources"]
    }
    assert sources["prometheus"]["url"] == "http://prometheus:9090"
    assert sources["infrastructure-mimir"]["url"] == "http://mimir:9009/prometheus"
    for uid in ("infrastructure-mimir", "loki", "tempo"):
        assert sources[uid]["jsonData"]["httpHeaderName1"] == "X-Scope-OrgID"
        assert sources[uid]["secureJsonData"]["httpHeaderValue1"] == tenant_id(
            INFRASTRUCTURE_SCOPE
        )


def test_partitioned_journal_requires_exact_private_placement_policy(tmp_path):
    import pytest

    from platform_vps_worker.observability_bundle import journal_policy, render_bundle

    zone, host = "obs_" + "1" * 32, "vps_" + "2" * 32
    path = tmp_path / f"observability-journal-{zone}-primary-{host}.json"
    limits = {"metrics": 512, "logs": 384, "traces": 128}
    policy = {"zoneId": zone, "site": "primary", "vpsId": host, "limitsMiB": limits}

    def read():
        return journal_policy(tmp_path, zone, "primary", host)

    assert read() is None
    path.write_text(json.dumps(policy))
    path.chmod(0o644)
    with pytest.raises(ValueError):
        read()
    path.chmod(0o600)
    assert read() == limits
    assert journal_policy(tmp_path, zone, "recovery", host) is None
    for bad in (
        {"site": "recovery"},
        {"limitsMiB": {**limits, "metrics": True}},
        {"limitsMiB": {**limits, "logs": 2048}},
        {"unknown": True},
    ):
        path.write_text(json.dumps({**policy, **bad}))
        with pytest.raises(ValueError):
            read()
    path.write_text('{"site":"primary",' + json.dumps(policy)[1:])
    with pytest.raises(ValueError):
        read()
    args = ("10.77.0.2", 19001, "fixture", 30001, "00" * 32)
    assert "OTLP_JOURNAL_SIGNAL_LIMITS" not in render_bundle(*args)["compose.json"]
    with pytest.raises(ValueError):
        render_bundle(*args, signal_limits=limits)
    for site, memory in (("primary", 3072), ("recovery", 2304)):
        output = render_bundle(
            *args,
            signal_limits=limits,
            ingestion_mode="available-site",
            peer=("10.77.0.3", 30002),
            resource_profile=site,
            endpoints=["http://10.77.0.2:30001", "http://10.77.0.3:30002"],
        )
        service = json.loads(output["compose.json"])["services"]["otlp"]
        assert (
            json.loads(service["environment"]["OTLP_JOURNAL_SIGNAL_LIMITS"]) == limits
        )
        assert service["mem_limit"] == f"{memory}m"
        assert service["memswap_limit"] == f"{memory + 384}m"
        assert "./volume-otlp-journal:/journal" in service["volumes"]
