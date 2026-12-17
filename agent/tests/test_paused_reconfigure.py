import json

import pytest

from agent.src.tasks.delivery import paused_reconfigure as module


def test_prepare_adopt_finish_crash_recovery_never_starts(tmp_path, monkeypatch):
    root = tmp_path / "instance"
    root.mkdir()
    old = {
        "Id": "a" * 64,
        "Image": "sha256:" + "b" * 64,
        "State": {"Running": False, "Restarting": False},
        "HostConfig": {"NetworkMode": "bridge"},
        "Mounts": [],
    }
    new = {**old, "Id": "c" * 64, "Image": "sha256:" + "d" * 64}
    containers = {"canonical": old}
    commands = []

    class Runtime:
        def write(self, path, text):
            path.write_text(text)

        def run(self, argv, **kwargs):
            commands.append(argv)
            if argv[1] == "rm":
                assert containers["canonical"]["Id"] == argv[2]
                del containers["canonical"]
            elif argv[1] == "rename":
                key = next(k for k, v in containers.items() if v["Id"] == argv[2])
                containers[argv[3]] = containers.pop(key)
            else:
                raise AssertionError(argv)

    runtime = Runtime()
    runtime.root = tmp_path

    class Deployment:
        name = "canonical"
        ip = "10.77.0.5"

        def inspect(self):
            return containers.get(self.name)

    deployment = Deployment()
    deployment.runtime, deployment.root = runtime, root

    def perform(d, action, payload):
        if action.endswith("export"):
            return {"sha256": "hash", "rootfsImageId": new["Image"]}
        assert action.endswith("import")
        containers[d.name] = new
        return {
            "containerId": new["Id"],
            "imageId": new["Image"],
            "ip": d.ip,
            "stopped": True,
        }

    monkeypatch.setattr(module, "perform", perform)
    request = {
        "snapshotId": "fixture",
        "expectedContainerId": old["Id"],
        "expectedImageId": old["Image"],
        "environmentRebase": {"variables": {}},
        "archiveBound": 100,
    }
    result = module.reconfigure(deployment, "delivery-paused-reconfigure", request)
    assert containers["canonical"] == old
    assert len(containers) == 2 and commands == []
    assert (
        module.reconfigure(deployment, "delivery-paused-reconfigure", request) == result
    )
    # Simulate crash after old exact-ID removal but before canonical rename.
    del containers["canonical"]
    finish = {**request, "newContainerId": result["containerId"]}
    assert module.reconfigure(deployment, "delivery-paused-reconfigure-finish", finish)[
        "finished"
    ]
    assert containers == {"canonical": new}
    assert module.reconfigure(deployment, "delivery-paused-reconfigure-finish", finish)[
        "finished"
    ]
    assert all(c[1] in {"rename", "rm"} for c in commands)
    assert not any(c["State"]["Running"] for c in containers.values())
    assert (
        json.loads((root / "fixture.reconfigure.json").read_text())["new"][
            "containerId"
        ]
        == new["Id"]
    )
    with pytest.raises(ValueError):
        module.reconfigure(
            deployment,
            "delivery-paused-reconfigure-finish",
            {**finish, "newContainerId": "wrong"},
        )
