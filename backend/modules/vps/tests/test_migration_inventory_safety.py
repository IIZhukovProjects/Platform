import json
from types import SimpleNamespace
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.vps import migration_inventory as module
from platform_backend.modules.vps import migration_native as native
from platform_backend.modules.vps.detachment import read_inventory


class Result:
    def __init__(self, values): self.values = values
    def mappings(self): return self.values
    def tuples(self): return self
    def all(self): return self.values


@pytest.mark.parametrize("protection", [None, "system", "vpn"])
@pytest.mark.parametrize("paused", [True, False])
def test_legacy_recipe_dependencies_preserve_protected_classification(monkeypatch, protection, paused):
    monkeypatch.setattr(module, "delivery_safety_configurations", lambda c: [])
    controller = SimpleNamespace(applicationId="app", vpsId="remote") if protection == "vpn" else None
    network = SimpleNamespace(controller=controller, proxies=(), ingresses=(), topology=SimpleNamespace(gateways=(), pools=())) if controller else None
    monkeypatch.setattr(module, "delivery_safety_configuration", lambda c: (None, network))
    active = {"deploymentId": "job", "releaseId": "release", "gateway": {"vpsId": "remote"}, "instances": [{"id": "instance", "vpsId": "remote"}]}
    state = {"id": "env", "revision": 1, "active": None if paused else active, "configuration": {"hosts": ["remote"], "resources": {}}, "suspended": {"active": active, "data": {"clusters": [{"id": "cluster"}], "resourceIds": ["resource"]}} if paused else None}
    if not paused: state["configuration"]["resources"] = {"database": "resource"}
    app = {"id": "app", "name": "app", "labels": {"system": "true"} if protection == "system" else {}}
    payloads = {"delivery_environments": [json.dumps(state)], "data_resources": [json.dumps({"id": "resource", "clusterId": "cluster"})], "data_infrastructure_nodes": [json.dumps({"id": "node", "instanceId": "engine", "clusterId": "cluster", "vpsId": "source", "revision": 1,
        "createdAt": "2026-12-17T00:00:00Z", "updatedAt": "2026-12-17T00:00:00Z", "address": "10.77.0.1", "zone": "dc", "port": 28000,
        "cpu": 1, "memoryBytes": 1073741824, "diskBytes": 10737418240})]}
    class Connection:
        def scalars(self, statement):
            table = statement.get_final_froms()[0].name
            if table.endswith("nodes"): return payloads["data_infrastructure_nodes"]
            if table.endswith("resources"): return payloads["data_resources"]
            if table.startswith("delivery_") and "environment" in table: return payloads["delivery_environments"]
            return []
        def execute(self, statement):
            table = statement.get_final_froms()[0].name
            if table == "catalog_applications": return Result([{"id": "app", "payload": json.dumps(app)}])
            if table == "catalog_environments": return Result([("env", "app")])
            if table.endswith("clusters"): return Result([{"id": "cluster", "payload": json.dumps({"id": "cluster", "name": "database", "revision": 1, "bindings": []})}])
            return Result([])
        def scalar(self, statement): return json.dumps({"dependencies": {"resources": []}})
    inventory = module.inventory(SimpleNamespace(network=lambda **k: {}), "source", Connection())
    kinds = [entry["kind"] for entry in inventory["workloads"]]
    if protection:
        assert "paused-consumer" not in kinds and "refresh" not in kinds
        assert next(e for e in inventory["workloads"] if e["kind"] == "data")["blockers"]
    else:
        assert ("paused-consumer" if paused else "refresh") in kinds


def test_full_native_gate_blocks_orphan_platform_and_docker(monkeypatch):
    value = {"delivery": {"version": 1, "instances": [], "legacyProjectCount": 0}, "platform": {"version": 1, "installations": [], "blockers": []}, "docker": {"containers": []}}
    monkeypatch.setattr(native, "read_native", lambda *a: value)
    assert read_inventory(None, {})["instances"] == []
    value["platform"]["installations"] = [{"installationId": "orphan"}]
    with pytest.raises(DomainError, match="Platform"): read_inventory(None, {})
    value["platform"]["installations"] = []
    value["docker"]["containers"] = [{"containerId": "stopped-orphan"}]
    with pytest.raises(DomainError, match="Docker"): read_inventory(None, {})


def test_native_source_owner_is_not_inferred_from_other_vps():
    snapshot = {"workloads": [], "infrastructure": [], "excluded": []}
    state = {"id": "env", "active": {"gateway": {"vpsId": "remote"}, "instances": [{"id": "instance", "vpsId": "remote"}]}}
    value = {"sourceVpsId": "source", "delivery": {"instances": [{"id": "instance", "containerId": "native"}], "legacyProjectCount": 0}, "platform": {"installations": [], "blockers": []}, "docker": {"containers": [{"containerId": "native", "name": "orphan", "dataInstanceId": None}]}}
    result = native.add_native(snapshot, value, [state])
    assert {e["kind"] for e in result["workloads"]} == {"unknown-delivery", "unknown-native"}


def test_exact_platform_component_does_not_mask_foreign_docker():
    snapshot = {"workloads": [], "infrastructure": [], "excluded": []}
    value = {"sourceVpsId": "source", "delivery": {"instances": [], "legacyProjectCount": 0}, "platform": {"installations": [{"installationId": "platform", "components": [{"containerId": "known"}]}], "blockers": []}, "docker": {"containers": [{"containerId": "known", "name": "platform"}, {"containerId": "foreign", "name": "foreign"}]}}
    result = native.add_native(snapshot, value, [])
    assert [entry["payload"]["containerId"] for entry in result["workloads"]] == ["foreign"]


def test_configuration_only_reference_blocks_shared_detach(monkeypatch):
    import sys
    from contextlib import nullcontext
    from sqlalchemy import Table, MetaData, Column, String
    from platform_backend.modules.vps.detachment import require_no_consumers
    locks = Table("test_locks", MetaData(), Column("host", String), Column("operation", String))
    monkeypatch.setitem(sys.modules, "platform_backend.modules.vps.migration_state", SimpleNamespace(locks=locks))
    monkeypatch.setattr(module, "inventory", lambda *a: {"workloads": [{"id": "configuration:env"}], "infrastructure": [], "excluded": []})
    store = SimpleNamespace(engine=SimpleNamespace(connect=lambda: nullcontext(SimpleNamespace(scalar=lambda *a: None))))
    with pytest.raises(DomainError, match="configuration:env"):
        require_no_consumers(store, "source")


def test_unknown_or_unavailable_full_docker_inventory_fails_closed(monkeypatch):
    class Client:
        def request(self, method, path):
            if path == "/v1/delivery/inventory": return {"version": 1, "instances": [], "legacyProjectCount": 0}
            if path == "/v1/platform/installation": return {"version": 1, "installations": [], "blockers": []}
            return {"docker": {"availability": "unavailable", "containers": []}}
        def close(self): pass
    monkeypatch.setattr(native, "agent_client", lambda *a: Client())
    with pytest.raises(DomainError, match="Complete native Docker"):
        native.read_native(None, {"id": "source"})


def test_only_verified_retired_exact_ids_pass_native_empty_gate(monkeypatch):
    value = {"delivery": {"version": 1, "instances": [], "legacyProjectCount": 0}, "platform": {"installations": [], "blockers": []}, "docker": {"containers": [{"containerId": "retired"}]}, "retiredContainerIds": ["retired"]}
    monkeypatch.setattr(native, "read_native", lambda *a: value)
    assert read_inventory(None, {})["retiredPlatformContainerIds"] == ["retired"]
    value["docker"]["containers"].append({"containerId": "unproved-stopped-data"})
    with pytest.raises(DomainError, match="Docker"): read_inventory(None, {})


def test_exact_source_public_proxy_is_owned_but_foreign_label_is_not():
    snapshot = {"workloads": [{"id": "ingress:edge_test", "kind": "ingress", "payload": {"poolId": "edge_test"}}], "infrastructure": [], "excluded": []}
    value = {"sourceVpsId": "source", "delivery": {"instances": [], "legacyProjectCount": 0}, "platform": {"installations": [], "blockers": []}, "docker": {"containers": [
        {"containerId": "owned", "name": "platform-public-edge_test", "publicProxyPoolId": "edge_test"},
        {"containerId": "foreign", "name": "other-container", "publicProxyPoolId": "edge_test"},
    ]}}
    result = native.add_native(snapshot, value, [])
    assert [entry["payload"]["containerId"] for entry in result["workloads"] if entry["kind"] == "unknown-native"] == ["foreign"]
