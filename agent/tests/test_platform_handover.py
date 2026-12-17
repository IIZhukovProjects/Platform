"""Fixture-only tests: no Docker daemon, SSH, network or real credentials."""

import base64
import ipaddress
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from agent.src.tasks.platform_handover import (
    Guardian,
    encoded,
    key_material,
    rebase,
    write_binary,
)
from agent.src.tasks.platform_installation import (
    digest,
    installation,
    inventory,
    metadata_endpoint,
)

RUNTIME = "ctl-" + "a" * 16
IMAGE = "sha256:" + "a" * 64
BINDING = dict(migrationId="mig_fixture", runtimeId=RUNTIME,
    sourceVpsId="vps_source", targetVpsId="vps_target", sourceAgentId="agent_source",
    targetAgentId="agent_target", sourceMesh="10.77.0.2", targetMesh="10.77.0.3", proofHash="a" * 64)


class Runtime:
    def __init__(self, path):
        self.root = path
        self.root.mkdir(exist_ok=True)
        self.settings = SimpleNamespace(private_ip="10.77.0.3", wg_network=ipaddress.ip_network("10.77.0.0/24"), port=1111)
        self.calls = []
        self.rows = []

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o600)

    def run(self, args, **kwargs):
        self.calls.append(args)
        if args[:3] == ["docker", "ps", "-aq"]:
            return (" ".join(row["Id"] for row in self.rows)).encode()
        if args[:2] == ["docker", "inspect"]:
            return json.dumps(self.rows).encode()
        if args[:3] == ["docker", "image", "inspect"]:
            return json.dumps([{"Id": IMAGE, "Size": 1024}]).encode()
        raise AssertionError("Unexpected mutation in inventory")


def native(runtime, *, endpoint="10.77.0.9"):
    state = runtime.root / "installation/state"
    state.mkdir(parents=True)
    (state / "keyring").write_bytes(b"private-fixture-key")
    (state.parent / "config.env").write_text("FIXTURE=private-value")
    root = runtime.root / "instances" / RUNTIME
    root.mkdir(parents=True)
    spec = {"services": {"api": {"image": IMAGE, "environment": {"DATABASE_URL": "postgresql://fixture:password@" + endpoint + ":5432/platform"}, "volumes": [str(state) + ":/state"]}}}
    (root / "compose.json").write_text(json.dumps(spec))
    (root / "fence").write_text("2")
    runtime.rows = [{"Id": "b" * 64, "Image": IMAGE, "Config": {"Labels": {"com.docker.compose.service": "api"}}, "HostConfig": {}, "Mounts": [], "State": {"Running": True}}]
    return root


def test_inventory_discovers_uncatalogued_control_without_secret_or_path(tmp_path):
    runtime = Runtime(tmp_path)
    native(runtime)
    result = inventory(runtime)
    assert result["installations"][0]["components"][0]["role"] == "api"
    assert not result["installations"][0]["blockers"]
    raw = json.dumps(result)
    assert all(value not in raw for value in ("private-fixture-key", "private-value", "password", str(tmp_path), "DATABASE_URL"))
    assert all(call[:2] in (["docker", "ps"], ["docker", "inspect"], ["docker", "image"]) for call in runtime.calls)


def test_unknown_vpn_and_local_metadata_block_without_mutation(tmp_path):
    runtime = Runtime(tmp_path)
    root = native(runtime, endpoint=runtime.settings.private_ip)
    spec = json.loads((root / "compose.json").read_text())
    spec["services"]["vpn"] = {"image": IMAGE}
    (root / "compose.json").write_text(json.dumps(spec))
    blockers = installation(runtime, RUNTIME)["blockers"]
    assert any("VPN" in value for value in blockers)
    assert any("Metadata database" in value for value in blockers)


def test_runtime_configuration_changes_are_in_approval_fingerprint(tmp_path):
    runtime = Runtime(tmp_path)
    native(runtime)
    before = installation(runtime, RUNTIME)["proofHash"]
    runtime.rows[0]["HostConfig"]["Privileged"] = True
    assert installation(runtime, RUNTIME)["proofHash"] != before


def test_symlinks_and_incomplete_native_layout_fail_closed(tmp_path):
    runtime = Runtime(tmp_path)
    native(runtime)
    (runtime.root / "installation/state/link").symlink_to(tmp_path / "escape")
    assert any("safely captured" in value for value in installation(runtime, RUNTIME)["blockers"])
    (runtime.root / "instances" / RUNTIME / "fence").unlink()
    assert inventory(runtime)["blockers"]


@pytest.mark.parametrize("raw", ["postgresql://x@one,two/db", "postgresql://x@host/db?hostaddr=1", "postgresql://x@host/db?service=x", "https://host/db"])
def test_ambiguous_metadata_refused(raw):
    with pytest.raises(ValueError):
        metadata_endpoint(raw)


def test_private_key_persisted_and_binding_cannot_be_reused(tmp_path):
    guardian = Guardian(Runtime(tmp_path), "agent_target")
    first = guardian.key(BINDING)
    assert guardian.key(BINDING) == first
    assert "private" not in json.dumps(first)
    with pytest.raises(ValueError, match="another request"):
        guardian.key({**BINDING, "proofHash": "b" * 64})
    restarted = Guardian(guardian.runtime, "agent_target")
    assert restarted.key(BINDING) == first


def test_capsule_is_authenticated_to_exact_parent_and_target(tmp_path, monkeypatch):
    guardian = Guardian(Runtime(tmp_path), "agent_target")
    target_public = guardian.key(BINDING)["publicKey"]
    source = X25519PrivateKey.generate()
    nonce = b"n" * 12
    capture = {"binding": BINDING, "privateFixture": "never-public", "grant": "fixture", "expiresAt": 9999999999}
    ciphertext = AESGCM(key_material(source, target_public, BINDING)).encrypt(nonce, json.dumps(capture).encode(), json.dumps(BINDING, sort_keys=True).encode())
    envelope = json.dumps({"publicKey": encoded(source.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)), "nonce": encoded(nonce), "ciphertext": encoded(ciphertext)})
    monkeypatch.setattr(guardian, "schedule", lambda binding: None)
    receipt = guardian.submit(BINDING, envelope)
    assert receipt["state"] == "prepared"
    assert "never-public" not in json.dumps(receipt)
    assert "never-public" not in envelope
    outer = json.loads(envelope)
    outer["ciphertext"] = encoded(b"x" + base64.b64decode(outer["ciphertext"])[1:])
    with pytest.raises(Exception):
        guardian.submit(BINDING, json.dumps(outer))


def test_worker_cutover_rebases_identity_without_mutating_tokens():
    compose = {"services": {"api": {"environment": {"DATABASE_URL": "fixture-db", "PLATFORM_CONTROL_TOKEN": "same-fixture-token", "PLATFORM_VPS_ID": "vps_source", "OTEL_RESOURCE_ATTRIBUTES": "service.name=api,host.id=vps_source"}}, "ui": {"environment": {"PLATFORM_API_UPSTREAM": "10.77.0.2:8000"}, "ports": ["10.77.0.2:8080:80"]}}}
    result = rebase(compose, BINDING)
    assert result["services"]["api"]["environment"]["PLATFORM_CONTROL_TOKEN"] == "same-fixture-token"
    assert result["services"]["api"]["environment"]["PLATFORM_VPS_ID"] == "vps_target"
    assert result["services"]["ui"]["ports"] == ["10.77.0.3:8080:80"]
    assert compose["services"]["api"]["environment"]["PLATFORM_VPS_ID"] == "vps_source"


def test_binary_capsule_write_is_private_and_exact(tmp_path):
    path = tmp_path / "keyring"
    write_binary(None, path, bytes(range(256)))
    assert path.read_bytes() == bytes(range(256))
    assert path.stat().st_mode & 0o777 == 0o600


def test_confirm_never_promotes_prepared_or_failed_receipt(tmp_path):
    guardian = Guardian(Runtime(tmp_path), "agent_target")
    guardian.key(BINDING)
    guardian.write(guardian.directory(BINDING) / "state.json", {"state": "prepared"})
    with pytest.raises(ValueError, match="not ready"):
        guardian.confirm(BINDING["migrationId"])
    assert guardian.status(BINDING["migrationId"])["state"] == "prepared"


def test_guardian_failure_keeps_receipt_and_source_retained(tmp_path):
    guardian = Guardian(Runtime(tmp_path), "agent_target")
    guardian.key(BINDING)
    guardian.write(guardian.directory(BINDING) / "state.json", {"state": "prepared"})
    guardian.write(guardian.directory(BINDING) / "target.json", {"expiresAt": 0})
    guardian.run(BINDING)
    receipt = guardian.status(BINDING["migrationId"])
    assert receipt["state"] == "needs_attention"
    assert receipt["sourceRetained"] is True
    assert "publicCutoverVerified" not in receipt
    assert "expiresAt" not in json.dumps(receipt)


def target_capture(guardian, tmp_path):
    import time
    base = tmp_path / "target-installation"
    archive = b"fixture-image-archive"
    capture = {"binding": BINDING, "root": str(base), "expiresAt": time.time() + 300,
        "imageSize": len(archive), "imageHash": digest(archive), "images": [IMAGE],
        "sourceFence": 4, "grant": "fixture-peer-grant", "capacity": {"cpu": 0.1, "memory": 1, "disk": 1}, "files": {"state/keyring": encoded(b"binary-keyring\x00")},
        "compose": {"services": {"vps": {"image": IMAGE, "environment": {}, "network_mode": "host"}}}}
    guardian.key(BINDING)
    guardian.write(guardian.directory(BINDING) / "state.json", {"state": "prepared"})
    guardian.write(guardian.directory(BINDING) / "target.json", capture)
    return capture, archive


def test_guardian_proves_source_fence_before_starting_any_target(tmp_path, monkeypatch):
    import agent.src.tasks.platform_handover as module
    guardian = Guardian(Runtime(tmp_path), "agent_target")
    capture, archive = target_capture(guardian, tmp_path)
    monkeypatch.setattr(module, "INSTALL_ROOT", re.compile(re.escape(capture["root"]) + r"\Z"))
    monkeypatch.setattr(module, "private_ready", lambda *args: True)
    monkeypatch.setattr(module, "require_runtime_configuration", lambda *args: None)
    clock = iter(range(0, 1000, 20))
    monkeypatch.setattr(module.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    events = []
    def peer(capture, action, destination=None):
        events.append(action)
        if destination:
            destination.write_bytes(archive)
            return
        return {"state": "fenced", "proofHash": BINDING["proofHash"]}
    guardian.peer_request = peer
    original_run = guardian.runtime.run
    def run(args, **kwargs):
        if args[:3] == ["docker", "image", "load"]:
            return b""
        if args[:3] == ["docker", "image", "inspect"]:
            return json.dumps([{"Id": IMAGE}]).encode()
        return original_run(args, **kwargs)
    guardian.runtime.run = run
    def compose(root, *args):
        events.append(args[0])
        if args[0] == "up":
            assert "fence" in events
            guardian.runtime.rows = [{"Id": "c" * 64, "Image": IMAGE,
                "Config": {"Labels": {"com.docker.compose.service": "vps"}}, "State": {"Running": True}}]
        return b""
    guardian.runtime.compose = compose
    guardian.run(BINDING)
    receipt = guardian.status(BINDING["migrationId"])
    assert receipt["state"] == "private-ready"
    assert receipt["sourceFenced"]
    assert not receipt["publicCutoverVerified"]
    assert events.index("fence") < events.index("up")
    assert (Path(capture["root"]) / "state/keyring").read_bytes() == b"binary-keyring\x00"


def test_invalid_fence_receipt_cannot_start_target(tmp_path, monkeypatch):
    import agent.src.tasks.platform_handover as module
    guardian = Guardian(Runtime(tmp_path), "agent_target")
    capture, archive = target_capture(guardian, tmp_path)
    monkeypatch.setattr(module, "INSTALL_ROOT", re.compile(re.escape(capture["root"]) + r"\Z"))
    def peer(capture, action, destination=None):
        if destination:
            destination.write_bytes(archive)
            return
        return {"state": "fenced", "proofHash": "forged"}
    guardian.peer_request = peer
    guardian.runtime.run = lambda args, **kwargs: json.dumps([{"Id": IMAGE}]).encode()
    guardian.runtime.compose = lambda *args: pytest.fail("must not start an unproved target")
    guardian.run(BINDING)
    assert guardian.status(BINDING["migrationId"])["state"] == "needs_attention"
    assert not (Path(capture["root"]) / "state/keyring").exists()


def test_source_fence_is_persistent_and_retirement_retains_private_state(tmp_path):
    import time
    from contextlib import contextmanager
    runtime = Runtime(tmp_path)
    runtime.settings.private_ip = BINDING["sourceMesh"]
    root = native(runtime)
    proof = installation(runtime, RUNTIME)
    binding = {**BINDING, "proofHash": proof["proofHash"]}
    guardian = Guardian(runtime, "agent_source")
    with guardian.journal(binding) as directory:
        guardian.write(directory / "source.json", {"binding": binding, "expiresAt": time.time() + 60,
            "grant": "fixture-narrow-grant", "sourceFence": 2, "root": str(runtime.root / "installation"),
            "sourceComponents": proof["components"], "files": {"state/keyring": encoded(b"private-fixture-key")}})
    @contextmanager
    def instance(*args, **kwargs):
        yield root
    runtime.instance = instance
    original_run = runtime.run
    events = []
    def run(args, **kwargs):
        if args[:2] == ["docker", "update"]:
            events.append("persistent-fence")
            runtime.rows[0]["HostConfig"]["RestartPolicy"] = {"Name": "no"}
            return b""
        return original_run(args, **kwargs)
    runtime.run = run
    def compose(root, *args):
        events.append("stop")
        assert events[0] == "persistent-fence"
        runtime.rows[0]["State"]["Running"] = False
        return b""
    runtime.compose = compose
    receipt = guardian.fence_source(binding["migrationId"], "Bearer fixture-narrow-grant")
    assert receipt["state"] == "fenced"
    assert (root / "compose.json").exists()
    assert (runtime.root / "installation/state/keyring").read_bytes() == b"private-fixture-key"
    result = guardian.retire_source(binding["migrationId"], "Bearer fixture-narrow-grant")
    assert result["state"] == "retired"
    observed = inventory(runtime)
    assert observed["installations"] == []
    assert observed["retiredInstallations"][0]["runtimeId"] == RUNTIME
    # Retained stopped files are recovery material, not active consumers.
    assert (root / "compose.json").exists()


def test_generic_runtime_cannot_override_native_handover_fence(tmp_path):
    from agent.src.settings import Settings
    from agent.src.tasks.runtime import DataRuntime
    runtime = DataRuntime(Settings.load(tmp_path, "fixture-agent-token-long-enough"))
    try:
        with runtime.instance(RUNTIME, 3) as root:
            runtime.write(root / "platform-handover.json", json.dumps({"migrationId": "fixture", "state": "fenced"}))
        with pytest.raises(ValueError, match="reserved"):
            with runtime.instance(RUNTIME, 999):
                pytest.fail("must not acquire control runtime")
        assert (root / "fence").read_text() == "3"
    finally:
        runtime.close()


def test_confirmed_target_releases_only_own_migration_marker(tmp_path):
    guardian = Guardian(Runtime(tmp_path), "agent_target")
    guardian.key(BINDING)
    root = guardian.runtime.root / "instances" / RUNTIME
    root.mkdir(parents=True)
    marker = root / "platform-handover.json"
    guardian.write(marker, {"migrationId": BINDING["migrationId"], "state": "target"})
    guardian.write(guardian.directory(BINDING) / "state.json", {"state": "committed", "sourceRetired": True})
    assert guardian.confirm(BINDING["migrationId"])["state"] == "committed"
    assert not marker.exists()
    guardian.write(marker, {"migrationId": "other-operation", "state": "target"})
    with pytest.raises(ValueError, match="ownership"):
        guardian.confirm(BINDING["migrationId"])
    assert marker.exists()


def test_runtime_baseline_accepts_docker_security_normalization_but_refuses_cpu_drift(tmp_path):
    from agent.src.tasks.platform_handover import require_runtime_configuration
    runtime = Runtime(tmp_path)
    runtime.run = lambda *args, **kwargs: json.dumps([{"Id": IMAGE, "Config": {"Env": ["PATH=/fixture"], "Cmd": ["python"]}}]).encode()
    spec = {"services": {"vps": {"image": IMAGE, "environment": {}, "network_mode": "host", "security_opt": ["no-new-privileges:true"]}}}
    rows = {"vps": {"Image": IMAGE, "Config": {"Env": ["PATH=/fixture"], "Cmd": ["python"], "Labels": {"com.docker.compose.project": "pd-" + RUNTIME}},
        "HostConfig": {"NetworkMode": "host", "SecurityOpt": ["no-new-privileges"]}, "Mounts": []}}
    require_runtime_configuration(runtime, spec, rows)
    rows["vps"]["HostConfig"]["CpuQuota"] = 10000
    with pytest.raises(ValueError, match="privileges"):
        require_runtime_configuration(runtime, spec, rows)


@pytest.mark.parametrize("phase", ["source-proof", "files", "up"])
def test_native_replays_owned_publication_after_process_loss(tmp_path, monkeypatch, phase):
    import agent.src.tasks.platform_handover as module
    guardian = Guardian(Runtime(tmp_path), "agent_target")
    capture, archive = target_capture(guardian, tmp_path)
    monkeypatch.setattr(module, "INSTALL_ROOT", re.compile(re.escape(capture["root"]) + r"\Z"))
    monkeypatch.setattr(module, "private_ready", lambda *args: True)
    monkeypatch.setattr(module, "require_runtime_configuration", lambda *args: None)
    clock = iter(range(0, 10000, 20))
    monkeypatch.setattr(module.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    class ProcessLost(BaseException):
        pass
    crashed, fences = [], []
    def crash(name):
        if phase == name and not crashed:
            crashed.append(name)
            raise ProcessLost()
    def peer(capture, action, destination=None):
        if destination:
            destination.write_bytes(archive)
            return
        fences.append(action)
        return {"state": "fenced", "proofHash": BINDING["proofHash"]}
    guardian.peer_request = peer
    original_run = guardian.runtime.run
    guardian.runtime.run = lambda args, **kwargs: json.dumps([{"Id": IMAGE}]).encode() if args[:2] == ["docker", "image"] else original_run(args, **kwargs)
    def compose(root, *args):
        if args[0] == "up":
            guardian.runtime.rows = [{"Id": "c" * 64, "Image": IMAGE, "Config": {"Labels": {"com.docker.compose.service": "vps"}}, "State": {"Running": True}}]
            crash("up")
        return b""
    guardian.runtime.compose = compose
    original_write = guardian.write
    def write(path, value):
        original_write(path, value)
        if path.name == "source-proof.json":
            crash("source-proof")
    guardian.write = write
    original_binary = module.write_binary
    def binary(runtime, path, raw):
        original_binary(runtime, path, raw)
        crash("files")
    monkeypatch.setattr(module, "write_binary", binary)
    with pytest.raises(ProcessLost):
        guardian.run(BINDING)
    guardian.run(BINDING)
    assert guardian.status(BINDING["migrationId"])["state"] == "private-ready"
    assert fences == ["fence"]


@pytest.mark.parametrize("host", ["alias.fixture", "198.51.100.8", "::1"])
def test_metadata_alias_or_other_local_interface_is_blocked(tmp_path, monkeypatch, host):
    import agent.src.tasks.platform_installation as module
    runtime = Runtime(tmp_path)
    root = native(runtime)
    spec = json.loads((root / "compose.json").read_text())
    endpoint = "[::1]" if host == "::1" else host
    spec["services"]["api"]["environment"]["DATABASE_URL"] = "postgresql://fixture@" + endpoint + ":5432/platform"
    (root / "compose.json").write_text(json.dumps(spec))
    resolved = "::1" if host == "::1" else "198.51.100.8"
    monkeypatch.setattr(module.socket, "getaddrinfo", lambda *args, **kwargs: [(module.socket.AF_INET6 if host == "::1" else module.socket.AF_INET, 1, 6, "", (resolved, 5432))])
    monkeypatch.setattr(module.psutil, "net_if_addrs", lambda: {"eth0": [SimpleNamespace(family=module.socket.AF_INET, address="198.51.100.8")]})
    assert any("Metadata database requires" in value for value in installation(runtime, RUNTIME)["blockers"])


def test_source_only_upgrade_without_crypto_keeps_normal_agent_available(tmp_path, monkeypatch):
    import builtins

    from agent.src.app import create_app
    original = builtins.__import__
    def importer(name, *args, **kwargs):
        if "platform_handover" in name:
            raise ImportError("optional crypto prerequisite missing")
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", importer)
    app = create_app(tmp_path, "fixture-agent-token-long-enough")
    assert hasattr(app.state, "data_runtime")
    assert not hasattr(app.state, "platform_guardian")
    app.state.data_runtime.close()


def test_owned_compose_without_running_containers_receives_no_capacity_credit(tmp_path, monkeypatch):
    import agent.src.tasks.platform_handover as module
    guardian = Guardian(Runtime(tmp_path), "agent_target")
    capture, _ = target_capture(guardian, tmp_path)
    root = guardian.runtime.root / "instances" / RUNTIME
    root.mkdir(parents=True)
    guardian.write(root / "compose.json", capture["compose"])
    monkeypatch.setattr(module.psutil, "virtual_memory", lambda: SimpleNamespace(available=0))
    with pytest.raises(ValueError, match="remaining CPU and memory"):
        guardian.readmit(capture, BINDING)
    assert guardian.runtime.rows == []


def test_partial_running_owned_components_credit_only_bounded_running_demand(tmp_path, monkeypatch):
    import agent.src.tasks.platform_handover as module
    guardian = Guardian(Runtime(tmp_path), "agent_target")
    capture, _ = target_capture(guardian, tmp_path)
    capture["capacity"] = {"cpu": 2.0, "memory": 2000, "disk": 1}
    capture["compose"]["services"]["projects"] = {"image": IMAGE}
    guardian.runtime.rows = [{"Id": "c" * 64, "Image": IMAGE,
        "Config": {"Labels": {"com.docker.compose.service": "vps"}},
        "HostConfig": {"Memory": 1200, "NanoCpus": 1000000000}, "State": {"Running": True}}]
    monkeypatch.setattr(module, "require_runtime_configuration", lambda *args: None)
    monkeypatch.setattr(module.psutil, "virtual_memory", lambda: SimpleNamespace(available=900))
    remaining = guardian.readmit(capture, BINDING)
    assert remaining["memory"] == 800
    assert remaining["cpu"] == 1.0
    guardian.runtime.rows[0]["State"]["Running"] = False
    with pytest.raises(ValueError, match="remaining CPU and memory"):
        guardian.readmit(capture, BINDING)


def test_recovery_with_published_compose_zero_containers_low_ram_never_calls_up(tmp_path, monkeypatch):
    import hashlib

    import agent.src.tasks.platform_handover as module
    guardian = Guardian(Runtime(tmp_path), "agent_target")
    capture, _ = target_capture(guardian, tmp_path)
    directory = guardian.directory(BINDING)
    root = guardian.runtime.root / "instances" / RUNTIME
    root.mkdir(parents=True)
    guardian.write(root / "compose.json", capture["compose"])
    guardian.write(directory / "publication-intent.json", {
        "bindingHash": hashlib.sha256(json.dumps(BINDING, sort_keys=True).encode()).hexdigest(),
        "captureHash": guardian.capsule_hash(capture)})
    monkeypatch.setattr(module, "INSTALL_ROOT", re.compile(re.escape(capture["root"]) + r"\Z"))
    monkeypatch.setattr(module.psutil, "virtual_memory", lambda: SimpleNamespace(available=0))
    guardian.runtime.compose = lambda *args: pytest.fail("recovery must not start controls without actual remaining capacity")
    guardian.run(BINDING)
    assert guardian.status(BINDING["migrationId"])["state"] == "needs_attention"
    assert guardian.runtime.rows == []


@pytest.mark.parametrize("phase", ["before-fence", "after-fence-restart", "retire-long-dns", "partial-fence-before-update", "partial-fence-after-update"])
def test_expired_peer_grant_renews_without_changing_capsule_or_source_lifecycle(tmp_path, monkeypatch, phase):
    import time

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    source_runtime = Runtime(tmp_path / "source-agent")
    source_runtime.settings.private_ip = BINDING["sourceMesh"]
    root = native(source_runtime)
    if phase.startswith("partial-fence"):
        source_runtime.rows[0]["HostConfig"]["RestartPolicy"] = {"Name": "unless-stopped", "MaximumRetryCount": 0}
        spec = json.loads((root / "compose.json").read_text())
        spec["services"]["api"]["restart"] = "unless-stopped"
        (root / "compose.json").write_text(json.dumps(spec))
    proof = installation(source_runtime, RUNTIME)
    binding = {**BINDING, "proofHash": proof["proofHash"]}
    source = Guardian(source_runtime, "agent_source")
    target = Guardian(Runtime(tmp_path / "target-agent"), "agent_target")
    key = target.key(binding)["publicKey"]
    signer = Ed25519PrivateKey.generate()
    capture = {"binding": binding, "compose": json.loads((root / "compose.json").read_text()), "grant": "expired-fixture", "expiresAt": time.time() - 10,
        "sourceComponents": proof["components"], "sourceFence": 2, "renewalPublicKey": encoded(signer.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))}
    with source.journal(binding) as directory:
        source.write(directory / "source.json", capture)
        source.write(directory / "export.json", {"targetPublicKey": key, "envelope": "immutable-source-envelope"})
        source.write(directory / "renewal-key.json", {"private": encoded(signer.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()))})
    target.write(target.directory(binding) / "target.json", capture)
    target.write(target.directory(binding) / "state.json", {"state": "private-ready" if phase == "retire-long-dns" else "prepared"})
    original_target = (target.directory(binding) / "target.json").read_bytes()
    original_hash = target.capsule_hash(capture)
    if phase.startswith("partial-fence"):
        source.write(root / "platform-handover.json", {"migrationId": binding["migrationId"], "state": "fencing"})
        if phase.endswith("after-update"):
            source_runtime.rows[0]["HostConfig"]["RestartPolicy"] = {"Name": "no", "MaximumRetryCount": 0}
    elif phase != "before-fence":
        source_runtime.rows[0]["State"]["Running"] = False
        source_runtime.rows[0]["HostConfig"]["RestartPolicy"] = {"Name": "no"}
        source.write(root / "platform-handover.json", {"migrationId": binding["migrationId"], "state": "fenced"})
        target = Guardian(target.runtime, "agent_target")
    monkeypatch.setattr(source_runtime, "compose", lambda *args: pytest.fail("renewal must not stop, start or recopy"), raising=False)
    renewed = source.renew_source(binding, key)
    result = target.accept_grant(binding, renewed["envelope"])
    assert result["grantExpiresAt"] > time.time()
    assert (target.directory(binding) / "target.json").read_bytes() == original_target
    assert target.capsule_hash(capture) == original_hash
    grant = target.grant(capture)
    assert source.peer(binding["migrationId"], "Bearer " + grant["grant"])
    with pytest.raises(Exception):
        source.peer(binding["migrationId"], "Bearer expired-fixture")
    if phase == "retire-long-dns":
        from contextlib import contextmanager
        @contextmanager
        def instance(*args, **kwargs):
            yield root
        source_runtime.instance = instance
        assert source.retire_source(binding["migrationId"], "Bearer " + grant["grant"])["state"] == "retired"
    # A caller knowing the target public encryption key cannot forge source signature.
    attacker = X25519PrivateKey.generate()
    nonce = b"f" * 12
    forged = {"binding": binding, "capsuleHash": original_hash, "grant": "forged", "expiresAt": time.time() + 9000,
        "signature": encoded(b"x" * 64)}
    cipher = AESGCM(key_material(attacker, key, binding)).encrypt(nonce, json.dumps(forged).encode(), json.dumps(binding, sort_keys=True).encode())
    envelope = json.dumps({"publicKey": encoded(attacker.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)), "nonce": encoded(nonce), "ciphertext": encoded(cipher)})
    with pytest.raises(Exception):
        target.accept_grant(binding, envelope)
    assert target.grant(capture) == grant


@pytest.mark.parametrize("change", ["container", "runtime", "private-state"])
def test_partial_fence_renewal_refuses_foreign_or_changed_source(tmp_path, change):
    runtime = Runtime(tmp_path)
    runtime.settings.private_ip = BINDING["sourceMesh"]
    root = native(runtime)
    proof = installation(runtime, RUNTIME)
    binding = {**BINDING, "proofHash": proof["proofHash"]}
    capture = {"binding": binding, "sourceComponents": proof["components"],
               "compose": json.loads((root / "compose.json").read_text())}
    if change == "container":
        runtime.rows[0]["Id"] = "c" * 64
    elif change == "runtime":
        runtime.rows[0]["Config"]["Env"] = ["UNAPPROVED=value"]
    else:
        (runtime.root / "installation/state/keyring").write_bytes(b"changed-key")
    rows = {"api": runtime.rows[0]}
    with pytest.raises(ValueError):
        Guardian(runtime, "agent_source").verify_partial_fence(capture, rows)
    assert all(call[1] not in ("stop", "start", "update") for call in runtime.calls)
