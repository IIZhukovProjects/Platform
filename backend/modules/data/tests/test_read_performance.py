"""Read scaling, metadata isolation and scoped catalog response regressions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta, timezone

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import event, insert

from platform_backend.api.data.infrastructure import create_infrastructure_router
from platform_backend.common.errors import DomainError
from platform_backend.modules.data.models import Cluster, DataAudit, NodeAssignment, Resource
from platform_backend.modules.data.repository import audit, now, resources
from platform_backend.modules.identity.permissions import Principal
from platform_backend.modules.vps.tests.support import store as store
from .test_catalog import setup as catalog_setup, ADMIN, reader
from .test_infrastructure import setup as infra_setup
from .test_infrastructure_authorization import setup as postgres_setup
from platform_backend.modules.network.tests.test_receipt_transactions import postgres_system


class Reads:
    def __init__(self, engine):
        self.engine = engine
        self.sql = []
        self.checkouts = 0

    def before(self, connection, cursor, statement, params, context, many):
        self.sql.append(statement)

    def checkout(self, *args):
        self.checkouts += 1

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self.before)
        event.listen(self.engine, "checkout", self.checkout)
        return self

    def __exit__(self, *args):
        event.remove(self.engine, "before_cursor_execute", self.before)
        event.remove(self.engine, "checkout", self.checkout)


def count_decodes(monkeypatch, model):
    seen = []
    original = model.model_validate_json
    def parse(cls, raw, *args, **kwargs):
        result = original(raw, *args, **kwargs)
        seen.append(result.id)
        return result
    monkeypatch.setattr(model, "model_validate_json", classmethod(parse))
    return seen


def test_cluster_resources_filters_in_sql_and_shares_checkout(catalog_setup, monkeypatch):
    service, cluster, resource, a, b, _, _, store = catalog_setup
    other = service.create_cluster(ADMIN, dict(name="Other", kind="postgresql", engine="postgresql",
        management="external", bindings=[]))
    with store.engine.begin() as connection:
        connection.execute(insert(resources), [dict(id="other-resource-" + str(i), cluster_id=other.id,
            payload=resource.model_copy(update={"id": "other-resource-" + str(i), "clusterId": other.id}).model_dump_json())
            for i in range(1000)])
    seen = count_decodes(monkeypatch, Resource)
    with Reads(store.engine) as captured:
        result = service.cluster_resources(reader(a), cluster.id)
    assert [r.id for r in result] == [resource.id]
    assert seen == [resource.id], "Unrelated resources must not be fetched or decoded"
    assert captured.checkouts == 1
    assert len(captured.sql) == 2
    assert "data_resources.cluster_id" in captured.sql[-1] and "WHERE" in captured.sql[-1]
    # Sharing a cluster is not permission to read databases bound to another project.
    assert service.cluster_resources(reader(b), cluster.id) == []
    with pytest.raises(DomainError) as error:
        service.cluster_resources(Principal("revoked", False), cluster.id)
    assert error.value.code == "forbidden"
    with pytest.raises(DomainError) as error:
        service.cluster_resources(ADMIN, "missing-cluster")
    assert error.value.code == "not_found"


def seed_nodes(service, data, cluster, count=200):
    from platform_backend.modules.data.infra_repository import nodes
    other = data.create_cluster(ADMIN, dict(name="Other", kind="postgresql", engine="postgresql",
        management="external", bindings=[]))
    stamp = now()
    model = NodeAssignment(id="node", revision=1, createdAt=stamp, updatedAt=stamp,
        clusterId=cluster.id, vpsId="vps_one", address="10.77.0.1", instanceId="instance",
        zone="zone", port=28000, cpu=1, memoryBytes=1024**3, diskBytes=1024**3)
    rows = []
    for owner in (cluster, other):
        for i in range(count):
            ident = owner.id + "-node-" + str(i)
            payload = model.model_copy(update={"id": ident, "clusterId": owner.id})
            rows.append(dict(id=ident, cluster_id=owner.id, vps_id="vps_one", payload=payload.model_dump_json()))
    with service.repository.engine.begin() as connection:
        connection.execute(insert(nodes), rows)
    return other


def test_infrastructure_lists_batch_cluster_checks_and_filter_before_decode(infra_setup, monkeypatch):
    service, data, cluster, _, _, project, store = infra_setup
    other = seed_nodes(service, data, cluster)
    decoded = count_decodes(monkeypatch, Cluster)
    actor = Principal("viewer", False, (("project", project.id, ("data.cluster.read",)),))
    with Reads(store.engine) as captured:
        result = service.listing(actor, "nodes", cluster.id)
    assert len(result) == 200 and {n.clusterId for n in result} == {cluster.id}
    assert decoded == [cluster.id]
    assert captured.checkouts == 1 and len(captured.sql) == 2
    assert "data_nodes.cluster_id" in captured.sql[0] and "WHERE" in captured.sql[0]
    assert not any("advisory" in sql or "BEGIN IMMEDIATE" in sql for sql in captured.sql)
    # Listing all nodes still authorizes each owning cluster, without N+1 reads.
    decoded.clear()
    with Reads(store.engine) as captured:
        result = service.listing(actor, "nodes")
    assert len(result) == 200 and set(decoded) == {cluster.id, other.id}
    assert len(captured.sql) == 2
    assert service.listing(Principal("revoked", False), "nodes") == []


def test_data_nodes_endpoint_filters_vps_and_preserves_cluster_scope(infra_setup):
    service, data, cluster, _, _, project, _ = infra_setup
    seed_nodes(service, data, cluster, count=3)
    actor = Principal("viewer", False, (("project", project.id, ("data.cluster.read",)),))
    app = FastAPI()
    @app.middleware("http")
    async def principal(request: Request, call_next):
        request.state.principal = actor
        return await call_next(request)
    app.include_router(create_infrastructure_router(service))
    with TestClient(app) as client:
        response = client.get("/api/v1/data-nodes", params={"vpsId": "vps_one"})
        assert response.status_code == 200
        assert len(response.json()) == 3
        assert {n["clusterId"] for n in response.json()} == {cluster.id}
        old = client.get("/api/v1/data-clusters/" + cluster.id + "/nodes")
        both = client.get("/api/v1/data-nodes", params={"vpsId": "vps_one", "clusterId": cluster.id})
        assert old.json() == both.json()
        assert client.get("/api/v1/data-nodes", params={"vpsId": "vps_2"}).json() == []
    with pytest.raises(DomainError) as error:
        service.listing(actor, "nodes", vps_id="missing-vps")
    assert error.value.code == "not_found"


def test_audit_history_decodes_only_the_latest_200_without_writer_lock(catalog_setup, monkeypatch):
    service, _, _, _, _, _, _, store = catalog_setup
    stamp = now()
    events = [DataAudit(id="audit-" + str(i), actorId="admin", entityId="entity", action="test",
        createdAt=stamp + timedelta(seconds=i), jobId=None) for i in range(450)]
    with store.engine.begin() as connection:
        connection.execute(insert(audit), [dict(id=e.id, payload=e.model_dump_json()) for e in events])
    decoded = count_decodes(monkeypatch, DataAudit)
    with Reads(store.engine) as captured:
        result = service.audit(ADMIN)
    assert [e.id for e in result] == [e.id for e in events[-200:]]
    assert len(decoded) == 200 and len(captured.sql) == 1
    assert "LIMIT" in captured.sql[0] and not any("BEGIN IMMEDIATE" in sql for sql in captured.sql)


def assert_audit_precision(service, store):
    stamp = (now() + timedelta(days=1)).replace(microsecond=0)
    zones = [timezone.utc, timezone(timedelta(hours=3)), timezone(timedelta(hours=-5))]
    events = [DataAudit(id=f"fraction-{201-i:03d}", actorId="admin", entityId="entity", action="test",
        createdAt=(stamp + timedelta(microseconds=i)).astimezone(zones[i % len(zones)]), jobId=None)
        for i in range(201)]
    with store.engine.begin() as connection:
        connection.execute(insert(audit), [dict(id=e.id, payload=e.model_dump_json()) for e in events])
    result = service.audit(ADMIN)
    assert [e.id for e in result] == [e.id for e in events[1:]], "The exact-second event is oldest"


def test_audit_limit_orders_exact_seconds_microseconds_and_offsets(catalog_setup):
    service, _, _, _, _, _, _, store = catalog_setup
    assert_audit_precision(service, store)


def test_postgres_audit_limit_preserves_exact_timestamp_order(postgres_setup):
    infrastructure, _, store = postgres_setup
    assert_audit_precision(infrastructure.data, store)


@pytest.mark.parametrize("path", ["listing", "get", "job"])
def test_metadata_reads_progress_while_a_catalog_writer_is_open(postgres_setup, path):
    service, cluster, store = postgres_setup
    job = service.request(ADMIN, cluster.id, "observe", {}, "read-progress")
    with ThreadPoolExecutor(max_workers=1) as pool, store.engine.begin() as writer:
        writer.exec_driver_sql("SELECT pg_advisory_xact_lock(721411)")
        call = (lambda: service.listing(ADMIN, "nodes", cluster.id)) if path == "listing" else (
            (lambda: service.job(ADMIN, job.id)) if path == "job" else
            (lambda: service.get(ADMIN, "plans", "missing")))
        if path == "get":
            with pytest.raises(DomainError) as error:
                pool.submit(call).result(2)
            assert error.value.code == "not_found"
        else:
            pool.submit(call).result(2)
