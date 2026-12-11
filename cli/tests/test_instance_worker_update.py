"""A single non-VPN worker update retains its own immutable tools image."""
import hashlib
import json
from pathlib import Path
import pytest
from platform_cli.instance_update import stage, running_worker_base
from platform_cli.instance_remote import base_container_guard
from platform_cli.client import ClientError


class Node:
    def __init__(self, changed=False, directory="vps"): self.commands, self.changed, self.directory = [], changed, directory
    def put(self, *args): pass
    def read(self, path): return b"current-manifest"
    def command(self, *args, **kwargs):
        self.commands.append(args)
        if args[:3] == ("docker", "image", "inspect"): return "sha256:" + "a" * 64
        if args[:2] == ("docker", "run") and "hashlib.sha256" in args[-1]:
            paths = ["agent/pyproject.toml", "backend/pyproject.toml", "backend/workers/" + self.directory + "/pyproject.toml"]
            return json.dumps({p: hashlib.sha256(b"changed" if self.changed else b"current-manifest").hexdigest() for p in paths})
        return ""


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("role,directory", [("vps", "vps"), ("projects", "projects"), ("data-access", "data_access"), ("data-infra", "data_infra"), ("delivery", "delivery"), ("documentation", "documentation")])
def test_vps_update_uses_its_base_and_resolves_only_changed_manifests(tmp_path, changed, role, directory):
    node = Node(changed, directory)
    archive = tmp_path / "source.tgz"; archive.write_bytes(b"immutable-git-archive")
    images = stage(node, "/private/staged", archive, "b" * 40, [role], "api-image", worker_image="actual-worker-image")
    inspected = [c for c in node.commands if c[:3] == ("docker", "image", "inspect")]
    assert inspected == [("docker", "image", "inspect", "actual-worker-image", "--format", "{{.Id}}")]
    build, = [c for c in node.commands if c[:4] == ("env", "DOCKER_BUILDKIT=0", "docker", "build")]
    assert "BASE_IMAGE=sha256:" + "a" * 64 in build
    assert "WORKER_DIRECTORY=" + directory in build
    assert "DEPENDENCY_OPTIONS=" + ("" if changed else "--no-deps") in build
    assert build[-2].endswith("worker-update.Dockerfile")
    assert not any("--target=installation" in c for c in node.commands)
    assert list(images) == [role]
    assert any("platform_" + directory + "_worker.main" in c[-1] for c in node.commands if c[:2] == ("docker", "run"))


def test_vpn_update_does_not_use_worker_optimization(tmp_path):
    node = Node(); archive = tmp_path / "source.tgz"; archive.write_bytes(b"archive")
    stage(node, "/private/staged", archive, "b" * 40, ["vpn"], "api", worker_image="vpn")
    build, = [c for c in node.commands if c[:4] == ("env", "DOCKER_BUILDKIT=0", "docker", "build")]
    assert "--target=installation" in build
    assert not any("worker-update" in a or "WORKER_DIRECTORY=" in a for a in build)


@pytest.mark.parametrize("role", ["vps", "projects", "data-access", "data-infra", "delivery", "documentation"])
def test_runtime_image_is_chosen_independently_of_rebound_desired_tag(role):
    runtime_id, actual_image = "c" * 64, "sha256:" + "a" * 64
    class Runtime:
        def command(self, *args):
            if args[:2] == ("docker", "ps"): return runtime_id
            assert args[:3] == ("docker", "inspect", runtime_id)
            return json.dumps(dict(id=runtime_id, image=actual_image, running=True,
                labels={"com.docker.compose.project": "project", "com.docker.compose.service": role}))
    assert running_worker_base(Runtime(), "project", role) == {"id": runtime_id, "image": actual_image}


@pytest.mark.parametrize("ids", ["", "a" * 64 + " " + "b" * 64, "short"])
def test_missing_or_ambiguous_runtime_base_is_rejected(ids):
    class Runtime:
        def command(self, *args): return ids
    with pytest.raises(ClientError): running_worker_base(Runtime(), "project", "vps")


def test_runtime_swap_after_image_build_cannot_reach_apply():
    proof = dict(id="c" * 64, image="sha256:" + "a" * 64)
    request = dict(images={"vps": "candidate"}, baseContainers={"vps": proof})
    row = dict(Id=proof["id"], Image=proof["image"], State={"Running": True})
    base_container_guard(request, {"vps": row})
    row["Id"] = "d" * 64
    with pytest.raises(AssertionError, match="changed"):
        base_container_guard(request, {"vps": row})
