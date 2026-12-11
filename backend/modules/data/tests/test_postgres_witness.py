"""A quorum witness must never become a third PostgreSQL data member."""
from contextlib import contextmanager
import json
from types import SimpleNamespace
import pytest
import yaml
from pydantic import ValidationError
from platform_backend.api.data.requests import PlanRequest
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.templates import EngineBundles, certificate_bundle
from platform_backend.infrastructure.data.health import ClusterHealth
from platform_backend.modules.data.tests.test_infrastructure import setup, store, ADMIN


def witness_plan(setup):
    service, data, cluster, _, request, _, _ = setup
    plan = service.plan(ADMIN, cluster.id, {**request, "vpsIds": ["vps_one", "vps_2"], "witnessVpsId": "vps_3"})
    return service, cluster, plan


def test_witness_plan_reserves_only_two_data_members_and_separate_quorum(setup):
    service, _, plan = witness_plan(setup)
    assert {n.vpsId for n in plan.assignments if n.memberRole == "data"} == {"vps_one", "vps_2"}
    witness, = [n for n in plan.assignments if n.memberRole == "witness"]
    assert witness.vpsId == "vps_3" and witness.memoryBytes == 268435456
    assert witness.cpu == .15 and witness.diskBytes == 1073741824
    job = service.apply(ADMIN, plan.id, plan.revision, plan.specHash, "witness-apply")
    assert job.status == "queued"
    assert {n.memberRole for n in service.listing(ADMIN, "nodes", plan.clusterId)} == {"data", "witness"}


@pytest.mark.parametrize("hosts,witness", [([], "vps_3"), (["vps_one"], "vps_3"), (["vps_one", "vps_2"], "vps_one")])
def test_witness_request_rejects_ambiguous_or_colocated_quorum(hosts, witness):
    with pytest.raises(ValidationError):
        PlanRequest(vpsIds=hosts, witnessVpsId=witness)


def test_witness_capacity_is_rechecked_before_approval(setup):
    service, _, plan = witness_plan(setup)
    service.store.save_host("vps_3", observation="{}")
    with pytest.raises(DomainError, match="capacity"):
        service.apply(ADMIN, plan.id, plan.revision, plan.specHash, "stale-witness")


def test_witness_cannot_be_added_to_a_single_node_cluster(setup):
    service, data, cluster, _, request, _, _ = setup
    single = data.create_cluster(ADMIN, {"name": "single", "kind": "postgresql", "engine": "postgresql", "management": "managed", "profile": "single", "bindings": []})
    with pytest.raises(DomainError, match="witness"):
        service.plan(ADMIN, single.id, {**request, "vpsIds": ["vps_one", "vps_2"], "witnessVpsId": "vps_3"})


def bundles(setup):
    _, cluster, plan = witness_plan(setup)
    secret = {"postgresPassword": "qa-pg", "replicationPassword": "qa-repl", "patroniPassword": "qa-patroni", "certificates": certificate_bundle([n.address for n in plan.assignments])}
    return cluster, plan.assignments, secret


def test_witness_has_no_postgres_data_or_sql_proxy(setup):
    cluster, nodes, secret = bundles(setup)
    witness = next(n for n in nodes if n.memberRole == "witness")
    files = EngineBundles().render(cluster, witness, nodes, secret)["files"]
    services = json.loads(files["compose.json"])["services"]
    assert set(services) == {"etcd"}
    assert services["etcd"]["mem_limit"] == witness.memoryBytes
    assert services["etcd"]["cpus"] == witness.cpu
    assert not {"postgres.yaml", "postgres.pass", "pgpass", "Dockerfile"}.intersection(files)
    assert all("postgresql" not in v and "/snapshots" not in v for v in services["etcd"]["volumes"])


def test_data_members_use_all_votes_but_only_data_sql_targets(setup):
    cluster, nodes, secret = bundles(setup)
    witness = next(n for n in nodes if n.memberRole == "witness")
    for node in nodes:
        if node.memberRole == "witness":
            continue
        files = EngineBundles().render(cluster, node, nodes, secret)["files"]
        config = yaml.safe_load(files["postgres.yaml"])
        assert len(config["etcd3"]["hosts"]) == 3
        assert f"{witness.address}:{witness.port + 1}" in config["etcd3"]["hosts"]
        assert config["bootstrap"]["dcs"]["synchronous_mode"] is True
        assert config["bootstrap"]["dcs"]["synchronous_mode_strict"] is False
        assert f"{witness.address}:{witness.port} " not in files["haproxy.cfg"]
        assert files["haproxy.cfg"].count("  server ") == 2
        assert "fsync" not in config["postgresql"]["parameters"]
        assert "synchronous_commit" not in config["postgresql"]["parameters"]


@pytest.mark.parametrize("sync_state,healthy", [("sync", True), ("async", False)])
def test_witness_health_does_not_require_a_third_replica_or_patroni(setup, monkeypatch, sync_state, healthy):
    cluster, nodes, _ = bundles(setup)
    class Query:
        def __init__(self, value): self.value = value
        def fetchone(self): return self.value
        def fetchall(self): return self.value
    class Connection:
        def execute(self, query):
            if "inet_server_addr" in query: return Query((nodes[0].address,))
            if "pg_stat_replication" in query: return Query([("replica", None, sync_state)])
            return Query((1,))
    @contextmanager
    def postgres(*args): yield Connection()
    health = object.__new__(ClusterHealth)
    health.admin = SimpleNamespace(postgres=postgres, policy=SimpleNamespace(address=lambda ip, port: ip))
    votes = []
    health._etcd = lambda node, secrets: votes.append(node.id)
    class Client:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, url, **kwargs):
            witness = next(n for n in nodes if n.memberRole == "witness")
            assert witness.address not in url
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"state": "running", "role": "primary" if nodes[0].address in url else "replica"})
    monkeypatch.setattr("platform_backend.infrastructure.data.health.traced_http.Client", Client)
    result = health.inspect(cluster, nodes, None, '{"patroniPassword":"test"}')
    assert result["healthy"] is healthy
    witness = next(n for n in nodes if n.memberRole == "witness")
    assert result["nodes"][witness.id] == {"healthy": True, "observedRole": "witness"}
    assert set(votes) == {n.id for n in nodes}


def test_small_witness_is_admitted_by_its_own_sizing_not_data_node_sizing(setup):
    service, _, _, _, _, _, store = setup
    host = store.host("vps_3")
    observed = json.loads(host["observation"])
    observed.update(cpu={"cores": 1, "usageRatio": .8},
        memory={"totalBytes": 512 * 1024**2, "availableBytes": 400 * 1024**2},
        disk={"totalBytes": 4 * 1024**3, "freeBytes": 3 * 1024**3})
    store.save_host("vps_3", observation=json.dumps(observed))
    service, _, plan = witness_plan(setup)
    assert service.apply(ADMIN, plan.id, plan.revision, plan.specHash, "small-witness").status == "queued"


def test_distinct_witness_zone_does_not_hide_colocated_data_replicas(setup):
    service, _, _, _, _, _, store = setup
    for ident in ("vps_one", "vps_2"):
        public = json.loads(store.host(ident)["public"])
        public["region"] = {"code": "one-data-zone"}
        store.save_host(ident, public=json.dumps(public))
    _, _, plan = witness_plan(setup)
    assert any("Replicas share a zone" in w for w in plan.warnings)


def test_quorum_certificates_include_strict_tls_issuer_and_usage_extensions():
    from cryptography import x509
    from cryptography.x509.oid import ExtensionOID
    bundle = certificate_bundle(["10.77.0.1"])
    ca = x509.load_pem_x509_certificate(bundle["ca"].encode())
    leaf = x509.load_pem_x509_certificate(bundle["nodes"]["10.77.0.1"]["cert"].encode())
    root_id = ca.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_KEY_IDENTIFIER).value.digest
    assert leaf.extensions.get_extension_for_oid(ExtensionOID.AUTHORITY_KEY_IDENTIFIER).value.key_identifier == root_id
    assert ca.extensions.get_extension_for_oid(ExtensionOID.KEY_USAGE).value.key_cert_sign
    assert not leaf.extensions.get_extension_for_oid(ExtensionOID.BASIC_CONSTRAINTS).value.ca
    assert not leaf.extensions.get_extension_for_oid(ExtensionOID.KEY_USAGE).value.key_cert_sign
