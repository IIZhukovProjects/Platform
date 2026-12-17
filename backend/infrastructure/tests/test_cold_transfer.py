"""Offline relay never switches identities or publishes unverified bytes."""

import hashlib
from types import SimpleNamespace

import pytest
from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.data.cold_transfer import transfer_volume


class Context:
    def __init__(self):
        self.request = {}
        self.job = {"id": "migration"}
        self.saves = 0

    def save(self):
        self.saves += 1

    def check(self):
        pass


class Agents:
    def __init__(self, *, corrupt=False):
        self.calls = []
        self.corrupt = corrupt

    def client(self, host):
        return SimpleNamespace(request=lambda *args: {"available": True}, close=lambda: None)

    def call(self, node, action, payload, ctx, step, **kwargs):
        self.calls.append((node.vpsId, action))
        if action == "cold-volume-status":
            return {"images": ["sha256:engine"], "serviceImages": {"db": "sha256:engine"}, "containers": [{"id": "a" * 64, "image": "sha256:" + "b" * 64}]}
        if action in ("cold-volume-export", "cold-image-export"):
            return {"size": 7, "sha256": hashlib.sha256(b"archive").hexdigest(),
                    "images": ["sha256:engine"]}
        return {}

    def export(self, node, snapshot):
        yield b"corrupt" if self.corrupt else b"archive"

    def upload(self, *args, **kwargs):
        self.calls.append(("target", "upload"))

    def publish(self, *args, **kwargs):
        self.calls.append(("target", "publish"))


@pytest.fixture
def nodes():
    return (SimpleNamespace(vpsId="source", instanceId="stable"),
            SimpleNamespace(vpsId="target", instanceId="stable"))


def test_verified_transfer_retries_without_restarting_source(nodes):
    ctx, agents = Context(), Agents()
    result = transfer_volume(agents, *nodes, ctx, max_bytes=1024)
    assert result["imported"]
    assert agents.calls[0] == ("source", "stop")
    assert agents.calls.index(("target", "cold-image-import")) < agents.calls.index(("target", "cold-volume-import"))
    calls = agents.calls.copy()
    assert transfer_volume(agents, *nodes, ctx, max_bytes=1024) == result
    assert agents.calls == calls


def test_corrupt_stream_never_published_or_imported(nodes):
    ctx, agents = Context(), Agents(corrupt=True)
    with pytest.raises(DomainError, match="checksum"):
        transfer_volume(agents, *nodes, ctx, max_bytes=1024)
    assert ("target", "publish") not in agents.calls
    assert ("target", "cold-volume-import") not in agents.calls
    assert not ctx.request["coldTransfer"].get("uploaded")


def test_reusing_context_for_another_target_is_refused(nodes):
    ctx, agents = Context(), Agents()
    transfer_volume(agents, *nodes, ctx, max_bytes=1024)
    calls = agents.calls.copy()
    with pytest.raises(DomainError, match="another placement"):
        transfer_volume(agents, nodes[0], SimpleNamespace(
            vpsId="another", instanceId="stable"), ctx, max_bytes=1024)
    assert agents.calls == calls


def test_catalog_cas_recovery_requires_all_original_identities_and_credentials():
    from platform_backend.infrastructure.data.cold_transfer import cutover_matches
    class Entity(SimpleNamespace):
        def model_dump(self, **kwargs):
            return dict(vars(self))
    source = Entity(id="node", revision=2, vpsId="source", address="10.0.0.1", port=28000,
                    state="running", updatedAt="before")
    destination = Entity(**{**vars(source), "vpsId": "target", "address": "10.0.0.2"})
    cluster = Entity(id="cluster", revision=5, phase="ready", generation=2, updatedAt="after")
    node = Entity(**{**vars(destination), "revision": 3, "updatedAt": "after"})
    connection = Entity(id="conn", revision=2, host="10.0.0.2", port=28000,
                        credentialRef="same-secret", updatedAt="after")
    saved = {"cluster": {**vars(cluster), "revision": 4, "updatedAt": "before"},
             "connections": {"conn": {**vars(connection), "revision": 1,
                 "host": "10.0.0.1", "updatedAt": "before"}}}
    assert cutover_matches(saved, cluster, [node], [connection], source, destination)
    connection.credentialRef = "changed-secret"
    assert not cutover_matches(saved, cluster, [node], [connection], source, destination)
    connection.credentialRef = "same-secret"
    connection.id = "new-identity"
    assert not cutover_matches(saved, cluster, [node], [connection], source, destination)
    connection.id = "conn"
    node.vpsId = "other"
    assert not cutover_matches(saved, cluster, [node], [connection], source, destination)


def test_occupied_target_is_refused_before_any_source_stop(nodes):
    ctx, agents = Context(), Agents()
    agents.client = lambda _: SimpleNamespace(request=lambda *args: {"available": False}, close=lambda: None)
    with pytest.raises(DomainError, match="occupied"):
        transfer_volume(agents, *nodes, ctx, max_bytes=1024)
    assert agents.calls == []


def test_own_imported_recovery_does_not_repeat_empty_target_admission(nodes):
    ctx, agents = Context(), Agents()
    transfer_volume(agents, *nodes, ctx, max_bytes=1024)
    agents.client = lambda _: (_ for _ in ()).throw(AssertionError("Already imported target must not be required empty"))
    result = transfer_volume(agents, *nodes, ctx, max_bytes=1024)
    assert result["imported"]


def test_read_only_preflight_refuses_occupied_destination(monkeypatch):
    from platform_backend.modules.data.relocation import check_agent_capabilities
    calls = []
    def client(host):
        def request(method, path):
            calls.append((host, method, path))
            if path.endswith("/capabilities"):
                return {"features": ["cold-data-volume-v1", "cold-data-target-v1"]}
            if path.endswith("/cold-target"):
                return {"available": False}
            return {"sourceFreeBytes": 100000, "sourceStagingMaxBytes": 100, "targetStagingMaxBytes": 200}
        return SimpleNamespace(request=request, close=lambda: None)
    monkeypatch.setattr("platform_backend.infrastructure.data.agent.AgentTasks", lambda _: SimpleNamespace(client=client))
    source = SimpleNamespace(vpsId="source", instanceId="stable", diskBytes=100)
    target = SimpleNamespace(vpsId="target", instanceId="stable")
    with pytest.raises(DomainError, match="occupied"):
        check_agent_capabilities(SimpleNamespace(), source, target)
    assert all(method == "GET" for _, method, _ in calls)
    assert ("target", "GET", "/v1/data/instances/stable/cold-target") in calls
