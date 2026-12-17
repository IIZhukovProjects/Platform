import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import insert

from platform_backend.api.tests.support import store as store
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.vps.client import agent_connection_scope
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.observability.collectors import ensure_default_collector
from platform_backend.modules.observability.metrics_gateway import (
    DIRECT_HEADER,
    producer_proof,
)
from platform_backend.modules.observability.models import (
    ObservabilityZone,
    ZonePlacement,
)
from platform_backend.modules.observability.otlp_gateway import (
    COLLECTION_FANOUT_HEADER,
    COLLECTION_FANOUT_VALUE,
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
from platform_vps_worker import observability_host
from platform_vps_worker.observability_collector import (
    HA_EXPORTERS,
    fanout,
    metrics_pilot,
    render_collector,
)
from platform_vps_worker.worker import once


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


PILOT_ZONE = "obs_" + "f" * 32
PRIMARY = "vps_" + "a" * 32
RECOVERY = "vps_" + "b" * 32
KEY = "00" * 32
JOURNAL = ["http://10.77.0.4:30001", "http://10.77.0.5:30002"]
SIDECARS = ("http://10.77.0.4:45001", "http://10.77.0.5:45002")


def pilot_policy(*, interval=60, direct=True):
    return json.dumps(
        {
            "zoneId": PILOT_ZONE,
            "vpsId": RECOVERY,
            "collectionIntervalSeconds": interval,
            "direct": direct,
        }
    )


@pytest.mark.parametrize("relayed", [False, True])
def test_scoped_recovery_pilot_keeps_old_queues_and_does_not_add_a_scrape(
    store, tmp_path, monkeypatch, relayed
):
    from platform_backend.modules.observability.host_relay_repository import (
        HostRelayRepository,
    )

    source = store.host("vps_one")
    pair = [
        {
            "id": 1,
            "zone_id": PILOT_ZONE,
            "host_id": PRIMARY,
            "mesh_ip": "10.77.0.4",
            "site": "primary",
            "job_id": "p",
        },
        {
            "id": 2,
            "zone_id": PILOT_ZONE,
            "host_id": RECOVERY,
            "mesh_ip": "10.77.0.5",
            "site": "recovery",
            "job_id": "r",
        },
    ]
    with store.engine.begin() as connection:
        for row in pair:
            connection.execute(
                insert(hosts).values(
                    **{
                        **source,
                        "id": row["host_id"],
                        "name": row["site"],
                        "mesh_ip": row["mesh_ip"],
                    }
                )
            )
    record = {
        "job_id": "fixture",
        "zone_id": PILOT_ZONE,
        "host_id": RECOVERY,
        "generation": 1,
    }
    monkeypatch.setattr(
        CollectorRepository,
        "get",
        lambda _, ident: record if ident == RECOVERY else None,
    )
    monkeypatch.setattr(
        HostRelayRepository, "active_hosts", lambda _: {RECOVERY} if relayed else set()
    )
    monkeypatch.setattr(store, "get_job", lambda _: {})
    monkeypatch.setattr(ZoneRepository, "applied_version", lambda *args: BUNDLE_VERSION)
    monkeypatch.setattr(ZoneRepository, "deployment_records", lambda *args: pair)
    monkeypatch.setattr(ZoneRepository, "fanout_endpoints", lambda *args: JOURNAL)
    monkeypatch.setattr(ZoneRepository, "signing_key", lambda *args: KEY)
    monkeypatch.setattr(store, "state_dir", tmp_path)
    policy_path = store.state_dir / observability_host.metrics_policy_name(record)
    policy_path.write_text(pilot_policy())
    policy_path.chmod(0o600)
    calls = []

    def writer_check(request):
        assert request.method == "POST" and request.url.path == "/v1/metrics"
        assert (
            request.headers["Content-Type"] == "text/plain" and request.content == b""
        )
        assert request.headers[COLLECTION_FANOUT_HEADER] == COLLECTION_FANOUT_VALUE
        assert authenticate_host(
            bytes.fromhex(KEY), request.headers["Authorization"]
        ) == tenant_id(INFRASTRUCTURE_SCOPE)
        expected = producer_proof(bytes.fromhex(KEY), RECOVERY)
        code = 415 if request.headers[DIRECT_HEADER] == expected else 401
        calls.append((str(request.url), code))
        return httpx.Response(code)

    def native(agent, node, action, payload, context, step, **kwargs):
        context.check()
        assert node.vpsId == RECOVERY
        if action == "apply":
            assert calls == [
                (url + "/v1/metrics", code) for url in SIDECARS for code in (415, 401)
            ]
            calls.append(payload)
        return {
            "services": [
                {"service": "host-collector", "state": "running"},
                {"service": "readiness", "health": "healthy"},
            ]
        }

    monkeypatch.setattr(
        observability_host,
        "create_http_client",
        lambda **_: httpx.Client(transport=httpx.MockTransport(writer_check)),
    )
    monkeypatch.setattr(observability_host.AgentTasks, "call", native)
    job = {
        "id": "fixture",
        "host_id": RECOVERY,
        "fence": 1,
        "input": json.dumps(
            {
                "zoneId": PILOT_ZONE,
                "generation": 1,
                "enabled": True,
                "requestedBy": "service:control",
            }
        ),
    }
    other_zone = "obs_" + "e" * 32
    wrong_zone = {**json.loads(job["input"]), "zoneId": other_zone}
    assert observability_host.configure_host_collector(
        store, {**job, "input": json.dumps(wrong_zone)}
    ) == {"superseded": True}
    assert not calls
    result = observability_host.configure_host_collector(store, job)
    payload = calls[-1]
    assert payload["directories"] == ["volume-host-collector"]
    config = json.loads(payload["files"]["collector.json"])
    assert config["extensions"]["file_storage"]["directory"] == "/queue"
    assert config["extensions"]["file_storage"]["fsync"]
    assert "metrics_endpoint" not in config["exporters"]["otlphttp"]
    assert DIRECT_HEADER not in config["exporters"]["otlphttp"]["headers"]
    assert config["service"]["pipelines"]["metrics/legacy_drain"]["exporters"] == [
        "otlphttp"
    ]
    for exporter, journal, direct in zip(HA_EXPORTERS, JOURNAL, SIDECARS, strict=True):
        branch = config["exporters"][exporter]
        assert branch["metrics_endpoint"] == direct + "/v1/metrics"
        assert branch["endpoint"] == journal  # Existing log writer destination.
        assert branch["sending_queue"]["storage"] == "file_storage"
        assert exporter in config["service"]["pipelines"]["logs"]["exporters"]
    if relayed:
        assert (
            "hostmetrics" not in config["receivers"]
            and "metrics" not in config["service"]["pipelines"]
        )
        assert (
            tuple(
                config["service"]["pipelines"]["metrics/independent_drain"]["exporters"]
            )
            == HA_EXPORTERS
        )
    else:
        assert config["receivers"]["hostmetrics"]["collection_interval"] == "60s"
    assert result["directMetricsPilot"]
    assert result["hostMetricsIntervalSeconds"] == (None if relayed else 60)
    store.enqueue(
        RECOVERY, "observability.collector", {"zoneId": PILOT_ZONE}, "previous-pilot"
    )
    assert store.finish(store.claim("pilot"), "succeeded", result)
    store.enqueue(
        RECOVERY, "observability.collector", {"zoneId": other_zone}, "other-zone-pilot"
    )
    assert store.finish(
        store.claim("pilot"), "succeeded", {**result, "directMetricsPilot": False}
    )
    policy_path.unlink()
    with pytest.raises(DomainError, match="previously adopted"):
        observability_host.configure_host_collector(store, job)
    assert len(calls) == 5


def test_pilot_return_to_journal_uses_the_same_branches_and_interval():
    _, text = render_collector(KEY, RECOVERY, "10.77.0.5", 30001, 43190)
    config = json.loads(text)
    fanout(config, JOURNAL)
    metrics_pilot(config, KEY, RECOVERY, 60)
    assert config["receivers"]["hostmetrics"]["collection_interval"] == "60s"
    assert tuple(config["service"]["pipelines"]["metrics"]["exporters"]) == HA_EXPORTERS
    for exporter, endpoint in zip(HA_EXPORTERS, JOURNAL, strict=True):
        assert config["exporters"][exporter]["endpoint"] == endpoint
        assert "metrics_endpoint" not in config["exporters"][exporter]
        assert (
            config["exporters"][exporter]["sending_queue"]["storage"] == "file_storage"
        )


def test_pilot_rejects_other_producers_or_non_durable_or_workload_pipelines():
    record = {"zone_id": PILOT_ZONE, "host_id": RECOVERY}
    with pytest.raises(DomainError, match="does not match"):
        observability_host.scoped_metrics_policy(
            {**record, "host_id": PRIMARY}, pilot_policy()
        )
    assert observability_host.scoped_metrics_policy(record, None) is None
    with pytest.raises(DomainError, match="Invalid scoped"):
        observability_host.scoped_metrics_policy(record, pilot_policy(interval=15))
    with pytest.raises(DomainError, match="Invalid scoped"):
        observability_host.scoped_metrics_policy(
            record, pilot_policy()[:-1] + ', "direct": false}'
        )
    _, text = render_collector(KEY, RECOVERY, "10.77.0.5", 30001, 43190)
    assert json.loads(text)["receivers"]["hostmetrics"]["collection_interval"] == "30s"
    config = json.loads(text)
    fanout(config, JOURNAL)
    config["service"]["pipelines"]["metrics/workloads"] = {
        "exporters": [HA_EXPORTERS[0]]
    }
    with pytest.raises(ValueError, match="infrastructure metrics pipeline"):
        metrics_pilot(config, KEY, RECOVERY, 60, SIDECARS)
    del config["service"]["pipelines"]["metrics/workloads"]
    config["exporters"][HA_EXPORTERS[0]]["sending_queue"].pop("storage")
    with pytest.raises(ValueError, match="persistent queues"):
        metrics_pilot(config, KEY, RECOVERY, 60, SIDECARS)


def test_pilot_fails_before_credential_send_if_peer_is_not_applied_or_off_scope():
    pair = [
        {
            "id": 1,
            "zone_id": PILOT_ZONE,
            "host_id": PRIMARY,
            "mesh_ip": "10.77.0.4",
            "site": "primary",
        },
        {
            "id": 2,
            "zone_id": PILOT_ZONE,
            "host_id": RECOVERY,
            "mesh_ip": "10.77.0.5",
            "site": "recovery",
        },
    ]
    store = SimpleNamespace(
        host=lambda ident: next(
            {**row, "status": "ready"} for row in pair if row["host_id"] == ident
        )
    )
    with pytest.raises(DomainError, match="two applied"):
        observability_host.scoped_sidecars(
            store, PILOT_ZONE, RECOVERY, pair, JOURNAL[:1]
        )
    with pytest.raises(DomainError, match="standalone recovery"):
        observability_host.scoped_sidecars(store, PILOT_ZONE, PRIMARY, pair, JOURNAL)
    pair[1]["mesh_ip"] = "0.0.0.0"
    with pytest.raises(DomainError, match="placement changed"):
        observability_host.scoped_sidecars(store, PILOT_ZONE, RECOVERY, pair, JOURNAL)


def test_writer_probe_refuses_unrecognized_ingress(monkeypatch):
    seen = []

    def unknown(request):
        seen.append(str(request.url))
        return httpx.Response(200)

    monkeypatch.setattr(
        observability_host,
        "create_http_client",
        lambda **_: httpx.Client(transport=httpx.MockTransport(unknown)),
    )
    with pytest.raises(DomainError, match="could not be verified"):
        observability_host.verify_sidecar_writers(SIDECARS, KEY, RECOVERY, lambda: None)
    assert seen == [SIDECARS[0] + "/v1/metrics"]


def test_pilot_policy_uses_existing_private_worker_state(tmp_path):
    record = {"zone_id": PILOT_ZONE, "host_id": RECOVERY}
    path = tmp_path / observability_host.metrics_policy_name(record)
    assert observability_host.read_metrics_policy(tmp_path, record) is None
    path.write_text(pilot_policy())
    path.chmod(0o644)
    with pytest.raises(DomainError, match="Unreadable scoped"):
        observability_host.read_metrics_policy(tmp_path, record)
    path.chmod(0o600)
    assert (
        observability_host.read_metrics_policy(tmp_path, record)
        == pilot_policy().encode()
    )
    assert (
        observability_host.read_metrics_policy(tmp_path, {**record, "host_id": PRIMARY})
        is None
    )
    target = tmp_path / "policy"
    path.rename(target)
    path.symlink_to(target)
    with pytest.raises(DomainError, match="Unreadable scoped"):
        observability_host.read_metrics_policy(tmp_path, record)
