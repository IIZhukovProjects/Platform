"""Private dependency pulls keep authentication ephemeral and trust additive."""

import base64
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from agent.src.infrastructure import registry
from agent.src.settings import Settings
from agent.src.tasks.delivery.runtime import DeploymentRuntime
from agent.src.tasks.runtime import DataRuntime, DataTask

SERVER = "10.77.0.5:5443"
IMAGE = SERVER + "/platform/observability-alloy@sha256:" + "a" * 64
SECRET = "qa-only-private-registry-password"


def certificate():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "QA registry CA")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode()


@pytest.fixture
def ca(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "CA_ROOT", tmp_path / "certs.d")
    monkeypatch.setattr(registry, "_FS_ANCHOR", tmp_path)
    return certificate()


def credentials(ca=None):
    return {
        "server": SERVER,
        "username": "qa-user",
        "password": SECRET,
        **({"caPem": ca} if ca else {}),
    }


def test_temporary_config_has_exact_auth_and_cleanup_on_pull_failure(tmp_path, ca):
    directory = None
    with pytest.raises(RuntimeError, match="synthetic pull failure"):
        with registry.registry_session(tmp_path, [IMAGE], credentials(ca)) as (
            docker,
            directory,
        ):
            config = Path(directory) / "config.json"
            assert Path(directory).stat().st_mode & 0o777 == 0o700
            assert config.stat().st_mode & 0o777 == 0o600
            assert json.loads(config.read_text()) == {
                "auths": {
                    SERVER: {
                        "auth": base64.b64encode(
                            ("qa-user:" + SECRET).encode()
                        ).decode()
                    }
                }
            }
            assert "qa-user" not in str(docker) and SECRET not in str(docker)
            assert (registry.CA_ROOT / SERVER / "ca.crt").read_text() == ca
            raise RuntimeError("synthetic pull failure")
    assert not Path(directory).exists()
    assert not list(tmp_path.rglob("config.json"))


@pytest.mark.parametrize(
    "server",
    [
        "127.0.0.1:5443",
        "169.254.169.254:80",
        "8.8.8.8:443",
        "10.77.0.5:05443",
        "../escape",
        "https://10.77.0.5:5443",
    ],
)
def test_ca_cannot_install_for_other_endpoint_classes(tmp_path, ca, server):
    with pytest.raises(ValueError, match="authorization or trust"):
        with registry.registry_session(
            tmp_path,
            [server + "/image@sha256:" + "a" * 64],
            {**credentials(ca), "server": server},
        ):
            pytest.fail("Invalid endpoint must not reach pull")
    assert not registry.CA_ROOT.exists()


@pytest.mark.parametrize(
    "unsafe", ["different", "file-symlink", "directory-symlink", "root-symlink"]
)
def test_existing_trust_is_never_replaced_or_followed(tmp_path, ca, unsafe):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "ca.crt"
    target.write_text("existing CA")
    if unsafe == "root-symlink":
        registry.CA_ROOT.symlink_to(outside, target_is_directory=True)
    else:
        registry.CA_ROOT.mkdir()
        directory = registry.CA_ROOT / SERVER
        if unsafe == "directory-symlink":
            directory.symlink_to(outside, target_is_directory=True)
        else:
            directory.mkdir()
            if unsafe == "file-symlink":
                (directory / "ca.crt").symlink_to(target)
            else:
                (directory / "ca.crt").write_text("existing CA")
    with pytest.raises(ValueError, match="authorization or trust"):
        with registry.registry_session(tmp_path, [IMAGE], credentials(ca)):
            pytest.fail("Unsafe trust must not reach pull")
    assert target.read_text() == "existing CA"


@pytest.mark.parametrize("point", ["fsync", "link"])
def test_failed_publication_never_leaves_partial_ca_and_retry_succeeds(
    tmp_path, monkeypatch, ca, point
):
    original = getattr(registry.os, point)

    def fail(*args, **kwargs):
        raise OSError("synthetic before-publish failure")

    monkeypatch.setattr(registry.os, point, fail)
    with pytest.raises(ValueError):
        with registry.registry_session(tmp_path, [IMAGE], credentials(ca)):
            pytest.fail("Failure must not reach pull")
    directory = registry.CA_ROOT / SERVER
    assert not (directory / "ca.crt").exists()
    assert not list(directory.glob(".platform-ca-*"))
    monkeypatch.setattr(registry.os, point, original)
    with registry.registry_session(tmp_path, [IMAGE], credentials(ca)):
        assert (directory / "ca.crt").read_text() == ca


@pytest.mark.parametrize("different", [False, True])
def test_concurrent_publication_is_atomic_no_replace(
    tmp_path, monkeypatch, ca, different
):
    barrier = threading.Barrier(2)
    original = os.link

    def publish(*args, **kwargs):
        barrier.wait(timeout=5)
        return original(*args, **kwargs)

    monkeypatch.setattr(registry.os, "link", publish)

    def trust(pem):
        try:
            with registry.registry_session(tmp_path, [IMAGE], credentials(pem)):
                return ("accepted", pem)
        except ValueError:
            return ("rejected", pem)

    other = certificate() if different else ca
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(trust, [ca, other]))
    accepted = [value for state, value in results if state == "accepted"]
    assert len(accepted) == (1 if different else 2)
    directory = registry.CA_ROOT / SERVER
    assert (directory / "ca.crt").read_text() == accepted[0]
    assert not list(directory.glob(".platform-ca-*"))


def test_unsafe_ancestor_blocks_ca_install_before_creating_children(
    tmp_path, monkeypatch, ca
):
    unsafe = tmp_path / "unsafe-parent"
    unsafe.mkdir()
    unsafe.chmod(0o777)
    monkeypatch.setattr(registry, "CA_ROOT", unsafe / "certs.d")
    with pytest.raises(ValueError):
        with registry.registry_session(tmp_path, [IMAGE], credentials(ca)):
            pytest.fail("Unsafe parent must block pull")
    assert not registry.CA_ROOT.exists()


def test_ca_payload_cannot_publish_private_key_material(tmp_path, ca):
    with pytest.raises(ValueError):
        with registry.registry_session(
            tmp_path, [IMAGE], credentials(ca + "\n-----BEGIN PRIVATE KEY-----\n")
        ):
            pytest.fail("A public CA bundle cannot contain private key material")
    assert not registry.CA_ROOT.exists()


def test_legacy_delivery_private_and_public_sessions_remain_supported(tmp_path):
    legacy = {"username": "qa-user", "password": SECRET}
    image = "registry.example.test/team/image@sha256:" + "b" * 64
    with registry.registry_session(tmp_path, [image], legacy) as (_, directory):
        assert set(
            json.loads((Path(directory) / "config.json").read_text())["auths"]
        ) == {"registry.example.test"}
    with registry.registry_session(tmp_path, [image]) as (_, directory):
        assert not (Path(directory) / "config.json").exists()
    with pytest.raises(ValueError):
        with registry.registry_session(
            tmp_path, ["registry.example.test/team/image:latest"], legacy
        ):
            pytest.fail("Cannot infer registry from unpinned image")


@pytest.mark.parametrize("pull_fails", [False, True])
def test_fresh_bundle_pulls_private_image_before_compose_without_persisting_auth(
    tmp_path, monkeypatch, ca, pull_fails
):
    runtime = DataRuntime(
        Settings.load(tmp_path / "state", "qa-agent-token-that-is-long-enough")
    )
    root = runtime.root / "instances" / "qa"
    root.mkdir(parents=True)
    monkeypatch.setattr("agent.src.tasks.data.bundles.os.chown", lambda *_: None)
    events, auth_dirs = [], []

    def run(argv, **kwargs):
        events.append(argv)
        assert argv[-2:] == ["pull", IMAGE]
        directory = Path(argv[2])
        auth_dirs.append(directory)
        assert SECRET not in str(argv) and "qa-user" not in str(argv)
        assert set(json.loads((directory / "config.json").read_text())["auths"]) == {
            SERVER
        }
        if pull_fails:
            raise RuntimeError("synthetic pull failure")
        return b""

    monkeypatch.setattr(runtime, "run", run)
    monkeypatch.setattr(
        runtime, "compose", lambda root, *args: events.append(list(args)) or b"[]"
    )
    payload = {
        "files": {"compose.json": json.dumps({"services": {"logs": {"image": IMAGE}}})},
        "registry": credentials(ca),
    }
    try:
        if pull_fails:
            with pytest.raises(RuntimeError):
                runtime.perform(root, "apply", payload)
            assert not (root / "compose.json").exists()
        else:
            assert runtime.perform(root, "apply", payload) == {"applied": True}
            assert events[0][-2:] == ["pull", IMAGE] and events[1] == [
                "config",
                "--quiet",
            ]
            assert "registry" not in json.loads((root / "compose.json").read_text())
        assert all(not directory.exists() for directory in auth_dirs)
        assert all(
            SECRET.encode() not in path.read_bytes()
            for path in root.rglob("*")
            if path.is_file()
        )
    finally:
        runtime.close()


def test_delivery_uses_shared_session_and_does_not_log_credentials(
    tmp_path, monkeypatch
):
    events = []

    def run(argv, **kwargs):
        events.append(argv)
        assert SECRET not in str(argv) and "qa-user" not in str(argv)
        config = Path(argv[2]) / "config.json"
        assert config.exists()
        return b""

    runtime = SimpleNamespace(settings=SimpleNamespace(private_ip="10.77.0.5"), run=run)
    deployment = DeploymentRuntime(runtime, tmp_path)
    monkeypatch.setattr(
        deployment,
        "inspect",
        lambda: {"Config": {"Image": IMAGE}, "State": {"Running": True}},
    )
    monkeypatch.setattr(deployment, "state", lambda _: {"running": True})
    assert deployment.start(
        {"image": IMAGE, "registry": credentials(), "port": 80}
    ) == {"running": True}
    assert events[0][-2:] == ["pull", IMAGE]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "service",
    [
        {"image": SERVER + "/image:latest"},
        {"image": "other.example.test/image@sha256:" + "a" * 64},
        {"image": IMAGE, "pull_policy": "always"},
        {"image": IMAGE, "build": "."},
    ],
)
def test_private_bundle_rejects_unpinned_or_uncacheable_image_before_any_mutation(
    tmp_path, monkeypatch, service
):
    runtime = DataRuntime(Settings.load(tmp_path, "qa-agent-token-that-is-long-enough"))
    root = runtime.root / "qa"
    root.mkdir()
    monkeypatch.setattr(
        runtime,
        "run",
        lambda *_args, **_kwargs: pytest.fail("No pull for unsafe bundle"),
    )
    try:
        with pytest.raises(ValueError):
            runtime.perform(
                root,
                "apply",
                {
                    "files": {
                        "compose.json": json.dumps({"services": {"logs": service}})
                    },
                    "registry": credentials(),
                },
            )
        assert not list(root.iterdir())
    finally:
        runtime.close()


def test_failed_task_receipt_and_model_repr_do_not_contain_registry_credentials(
    tmp_path, monkeypatch
):
    runtime = DataRuntime(Settings.load(tmp_path, "qa-agent-token-that-is-long-enough"))
    task = DataTask(
        taskId="qa-task",
        instanceId="qa",
        fence=1,
        action="apply",
        payload=json.dumps({"registry": credentials()}),
    )
    assert SECRET not in repr(task)

    def fail(*_):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(runtime, "perform", fail)
    try:
        with runtime.connect() as connection:
            connection.execute(
                "INSERT INTO tasks VALUES(?,?,?,?)",
                (task.taskId, "qa-digest", "queued", "{}"),
            )
        runtime._execute(task)
        assert SECRET.encode() not in runtime.db.read_bytes()
        assert SECRET not in json.dumps(runtime.status(task.taskId))
    finally:
        runtime.close()
