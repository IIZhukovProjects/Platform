import json
from types import SimpleNamespace
import pytest
from platform_backend.common.errors import DomainError
from platform_backend.modules.data.placement_ports import free_blocks
from platform_backend.modules.data.tests.test_infrastructure import setup, store, ADMIN


def snapshot(store, vps, blocks):
    host = store.host(vps)
    sample = json.loads(host["observation"])
    store.save_host(vps, observation=json.dumps(dict(sample, dataPortBlocks=blocks)))


def single(setup):
    service, data, _, _, request, _, store = setup
    cluster = data.create_cluster(ADMIN, {
        "name": "single", "kind": "postgresql", "engine": "postgresql",
        "management": "managed", "profile": "single", "bindings": [],
    })
    return service, cluster, dict(request, vpsIds=["vps_one"]), store


def test_mesh_nginx_and_reserved_ports_exclude_whole_blocks(setup):
    service, cluster, request, store = single(setup)
    snapshot(store, "vps_one", [28000])
    public = json.loads(store.host("vps_one")["public"])
    public["labels"] = {"reservedDataPorts": "28033, 28095"}
    store.save_host("vps_one", public=json.dumps(public))
    plan = service.plan(ADMIN, cluster.id, request)
    assert [n.port for n in plan.assignments] == [28096]
    assert not any("Legacy agent" in w for w in plan.warnings)
    first = service.apply(ADMIN, plan.id, plan.revision, plan.specHash, "approved")
    snapshot(store, "vps_one", [28000, 28096])
    assert service.apply(ADMIN, plan.id, plan.revision, plan.specHash, "approved").id == first.id


def test_new_listener_rejects_apply_without_changing_approved_port(setup):
    service, cluster, request, store = single(setup)
    snapshot(store, "vps_one", [])
    plan = service.plan(ADMIN, cluster.id, request)
    assert plan.assignments[0].port == 28000
    snapshot(store, "vps_one", [28000])
    with pytest.raises(DomainError, match="ports changed"):
        service.apply(ADMIN, plan.id, 1, plan.specHash, "stale")
    assert service.listing(ADMIN, "nodes", cluster.id) == []
    replacement = service.plan(ADMIN, cluster.id, request)
    assert replacement.assignments[0].port == 28032


def test_ha_witness_needs_same_block_across_hosts(setup):
    service, _, cluster, _, request, _, store = setup
    for vps, base in zip(("vps_one", "vps_2", "vps_3", "vps_4"), (28000, 28032, 28064, 28096)):
        snapshot(store, vps, [base])
    request = dict(request, vpsIds=["vps_one", "vps_2"], witnessVpsId="vps_3")
    plan = service.plan(ADMIN, cluster.id, request)
    assert {node.port for node in plan.assignments} == {28096}
    snapshot(store, "vps_3", [28096])
    with pytest.raises(DomainError, match="ports changed"):
        service.apply(ADMIN, plan.id, 1, plan.specHash, "stale")


@pytest.mark.parametrize("bad", [None, [True], [28001], [28000, 28000], "28000", list(range(28000,58000,32))])
def test_bad_failed_or_exhausted_observation_never_treated_as_free(setup, bad):
    service, cluster, request, store = single(setup)
    snapshot(store, "vps_one", bad)
    with pytest.raises(DomainError):
        service.plan(ADMIN, cluster.id, request)


def test_connections_and_unaligned_assignments_reserve_their_blocks(setup):
    *_, store = setup
    host = store.host("vps_one")
    address = host["mesh_ip"]
    node = SimpleNamespace(vpsId="vps_one", address=address, port=28001)
    conn = SimpleNamespace(host="elsewhere", port=28064, fallbackHosts=[address],
                           sentinelHosts=[address], sentinelPort=28100)
    assert min(free_blocks(host, [node], [conn])) == 28128


def test_legacy_warns_and_invalid_reservation_blocks_placement(setup):
    service, cluster, request, store = single(setup)
    assert any("Legacy agent" in w for w in service.plan(ADMIN, cluster.id, request).warnings)
    public = json.loads(store.host("vps_one")["public"])
    public["labels"] = {"reservedDataPorts": "28ooo"}
    store.save_host("vps_one", public=json.dumps(public))
    with pytest.raises(DomainError):
        service.plan(ADMIN, cluster.id, request)


def test_listener_coverage_cannot_disappear_before_approval(setup):
    service, cluster, request, store = single(setup)
    original = store.host("vps_one")["observation"]
    snapshot(store, "vps_one", [])
    plan = service.plan(ADMIN, cluster.id, request)
    store.save_host("vps_one", observation=original)
    with pytest.raises(DomainError, match="checks changed"):
        service.apply(ADMIN, plan.id, 1, plan.specHash, "stale")
    assert service.listing(ADMIN, "nodes", cluster.id) == []
