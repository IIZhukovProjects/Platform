"""Private publications survive restart, and observations never expose credentials."""

import copy
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from agent.src.tasks.delivery import ports as delivery_ports
from agent.src.tasks.delivery.runtime import (
    DeploymentRuntime,
    install_observation_routes,
)


@pytest.mark.parametrize("conflicts", [0, 1, 4])
def test_fixed_publication_retries_only_verified_conflicts(monkeypatch, conflicts):
    calls, removed = [], []

    def run(argv, **kwargs):
        calls.append(argv)
        if len(calls) <= conflicts:
            raise RuntimeError("private Docker error")

    dep = SimpleNamespace(
        ip="10.77.0.4",
        runtime=SimpleNamespace(run=run),
        inspect=lambda: {
            "State": {"Running": False, "Error": "port is already allocated"}
        },
        remove=lambda: removed.append(True),
    )
    values = iter(range(33000, 33006))
    monkeypatch.setattr(delivery_ports, "free_port", lambda ip: next(values))
    delivery_ports.run_published(dep, ["docker", "run"], 8080, ["image"])
    assert calls[-1] == [
        "docker",
        "run",
        "-p",
        f"10.77.0.4:{33000 + conflicts}:8080/tcp",
        "image",
    ]
    assert len(removed) == conflicts


def test_non_binding_failure_is_not_retried_or_removed(monkeypatch):
    calls = []

    def fail(*a, **k):
        calls.append(True)
        raise RuntimeError("runtime failure")

    dep = SimpleNamespace(
        ip="10.77.0.4",
        runtime=SimpleNamespace(run=fail),
        inspect=lambda: {"State": {"Running": False, "Error": "invalid mount"}},
        remove=lambda: pytest.fail("must retain failed container"),
    )
    monkeypatch.setattr(delivery_ports, "free_port", lambda ip: 33000)
    with pytest.raises(RuntimeError):
        delivery_ports.run_published(dep, ["docker", "run"], 8080, ["image"])
    assert len(calls) == 1


def inspection(identity, *, running=True):
    return {
        "Id": "c" * 64,
        "Image": "sha256:" + "b" * 64,
        "Config": {
            "Image": "repo/image@sha256:" + "b" * 64,
            "Labels": {"platform.delivery.instance": identity},
            "Env": ["SECRET=never-return-this"],
        },
        "State": {
            "Running": running,
            "Error": "" if running else "bind: address already in use",
        },
        "NetworkSettings": {
            "Ports": {"8080/tcp": [{"HostIp": "10.77.0.4", "HostPort": "33101"}]}
        },
        "HostConfig": {
            "PortBindings": {
                "8080/tcp": [{"HostIp": "10.77.0.4", "HostPort": "33100"}]
            },
            "NetworkMode": "default",
            "Memory": 128 * 1024**2,
            "RestartPolicy": {"Name": "unless-stopped"},
        },
        "Mounts": [
            {
                "Type": "volume",
                "Name": "persistent-test-volume",
                "Destination": "/data",
                "RW": True,
            }
        ],
    }


def test_observation_is_private_minimal_and_owned(tmp_path):
    identity = "di_" + "a" * 32
    root = tmp_path / identity
    root.mkdir()
    info = inspection(identity)
    runtime = SimpleNamespace(
        settings=SimpleNamespace(private_ip="10.77.0.4"),
        run=lambda *a, **k: json.dumps([info]).encode(),
    )
    dep = DeploymentRuntime(runtime, root)
    result = dep.observation()
    assert result["ports"] == [{"containerPort": 8080, "port": 33101}]
    assert "SECRET" not in json.dumps(result) and "Env" not in result
    info["Config"]["Labels"] = {}
    with pytest.raises(ValueError, match="owned"):
        dep.observation()


@pytest.mark.parametrize(
    "unsafe",
    [
        "none",
        "image-volume",
        "mount",
        "bind",
        "privileged",
        "devices",
        "host-network",
        "namespace",
    ],
)
def test_relocation_proof_is_read_only_and_refuses_local_state_or_privileges(
    tmp_path, unsafe
):
    identity = "di_" + "a" * 32
    info = inspection(identity)
    info["Mounts"] = []
    image = dict(Id=info["Image"], Config={})
    if unsafe == "image-volume":
        image["Config"]["Volumes"] = {"/qa-private-data": {}}
    if unsafe == "mount":
        info["Mounts"] = [dict(Type="volume", Source="/qa-private-data")]
    if unsafe == "bind":
        info["HostConfig"]["Binds"] = ["/qa-private-data:/data"]
    if unsafe == "privileged":
        info["HostConfig"]["Privileged"] = True
    if unsafe == "devices":
        info["HostConfig"]["Devices"] = [dict(PathOnHost="/dev/qa-private-device")]
    if unsafe == "host-network":
        info["HostConfig"]["NetworkMode"] = "host"
    if unsafe == "namespace":
        info["HostConfig"]["PidMode"] = "host"
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return json.dumps(
            [image if argv[1:3] == ["image", "inspect"] else info]
        ).encode()

    runtime = SimpleNamespace(settings=SimpleNamespace(private_ip="10.77.0.4"), run=run)
    result = DeploymentRuntime(runtime, tmp_path / identity).observation(
        relocation=True
    )
    assert result["relocation"]["safe"] is (unsafe == "none")
    assert bool(result["relocation"]["reasons"]) is (unsafe != "none")
    encoded = json.dumps(result)
    assert (
        "qa-private" not in encoded
        and "SECRET" not in encoded
        and "never-return" not in encoded
    )
    assert all(argv[1] in ("inspect", "image") for argv in calls)


def test_relocation_proof_detects_concurrent_container_replacement(tmp_path):
    identity = "di_" + "a" * 32
    info = inspection(identity)
    info["Mounts"] = []
    reads = 0

    def run(argv, **kwargs):
        nonlocal reads
        if argv[1:3] == ["image", "inspect"]:
            return json.dumps([dict(Id=info["Image"], Config={})]).encode()
        reads += 1
        row = copy.deepcopy(info)
        if reads > 1:
            row["Id"] = "d" * 64
        return json.dumps([row]).encode()

    runtime = SimpleNamespace(settings=SimpleNamespace(private_ip="10.77.0.4"), run=run)
    result = DeploymentRuntime(runtime, tmp_path / identity).observation(
        relocation=True
    )
    assert result["relocation"]["safe"] is False
    assert result["relocation"]["reasons"] == ["runtime_changed"]


@pytest.mark.parametrize(
    "action", ["delivery-stop-retain", "delivery-stop-remove", "delivery-restore"]
)
@pytest.mark.parametrize("race", [False, True])
def test_guarded_relocation_actions_use_exact_id_and_never_mutate_replacement(
    tmp_path, action, race
):
    identity = "di_" + "a" * 32
    info = inspection(identity, running=action != "delivery-restore")
    info["Mounts"] = []
    expected = info["Id"]
    image = dict(Id=info["Image"], Config={})
    mutations = []
    replacement = "d" * 64
    present = True

    def run(argv, **kwargs):
        nonlocal present
        if argv[1:3] == ["image", "inspect"]:
            return json.dumps([image]).encode()
        if argv[1] == "inspect":
            if not present:
                raise RuntimeError("No such QA container")
            return json.dumps([info]).encode()
        mutations.append(argv)
        if race:
            info["Id"] = replacement
            info["State"]["Running"] = True
        if argv[-1] == info["Id"]:
            if argv[1] == "rm":
                present = False
            else:
                info["State"]["Running"] = argv[1] == "start"
        return b""

    dep = DeploymentRuntime(
        SimpleNamespace(settings=SimpleNamespace(private_ip="10.77.0.4"), run=run),
        tmp_path / identity,
    )
    payload = dict(
        expectedContainerId=expected, expectedImageId=info["Image"], port=8080
    )
    if action == "delivery-stop-retain":
        payload["retain"] = True

    def perform():
        return dep.perform(
            "delivery-restore" if action == "delivery-restore" else "delivery-stop",
            payload,
        )

    if race:
        with pytest.raises(ValueError):
            perform()
        assert info["Id"] == replacement and info["State"]["Running"] is True
    else:
        perform()
    assert len(mutations) == 1 and mutations[0][-1] == expected


def test_guarded_relocation_rejects_replaced_source_before_any_mutation(tmp_path):
    identity = "di_" + "a" * 32
    info = inspection(identity)
    info["Mounts"] = []
    info["Id"] = "d" * 64
    mutations = []

    def run(argv, **kwargs):
        if argv[1] != "inspect":
            mutations.append(argv)
        return json.dumps([info]).encode()

    dep = DeploymentRuntime(
        SimpleNamespace(settings=SimpleNamespace(private_ip="10.77.0.4"), run=run),
        tmp_path / identity,
    )
    payload = dict(expectedContainerId="c" * 64, expectedImageId=info["Image"])
    for action in ("delivery-stop", "delivery-restore"):
        with pytest.raises(ValueError, match="identity changed"):
            dep.perform(action, {**payload, "port": 8080})
    assert not mutations


def test_repair_preserves_docker_configuration_and_secrets_on_host_only(
    tmp_path, monkeypatch
):
    identity = "di_" + "a" * 32
    old = inspection(identity, running=False)
    info = copy.deepcopy(old)
    calls, bodies = [], []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "inspect":
            return json.dumps([info]).encode()
        if argv[1] == "start":
            info["State"] = {"Running": True, "Error": ""}
        return b""

    runtime = SimpleNamespace(settings=SimpleNamespace(private_ip="10.77.0.4"), run=run)
    dep = DeploymentRuntime(runtime, tmp_path / identity)

    def request(method, path, body):
        bodies.append(body)
        info["Id"] = "d" * 64
        info["NetworkSettings"]["Ports"]["8080/tcp"][0]["HostPort"] = "34000"
        return {"Id": info["Id"]}

    monkeypatch.setattr(delivery_ports, "free_port", lambda ip: 34000)
    monkeypatch.setattr(delivery_ports, "docker_request", request)
    result = delivery_ports.recover_publication(dep, old, 8080)
    assert result["port"] == 34000
    assert bodies[0]["Env"] == old["Config"]["Env"]
    assert bodies[0]["HostConfig"]["Memory"] == old["HostConfig"]["Memory"]
    assert (
        bodies[0]["HostConfig"]["RestartPolicy"] == old["HostConfig"]["RestartPolicy"]
    )
    assert bodies[0]["HostConfig"]["Mounts"] == [
        {
            "Type": "volume",
            "Source": "persistent-test-volume",
            "Target": "/data",
            "ReadOnly": False,
        }
    ]
    assert old["HostConfig"]["PortBindings"]["8080/tcp"][0]["HostPort"] == "33100"
    assert "SECRET" not in json.dumps(result)
    assert calls[-1] == ["docker", "rm", old["Id"]]


def test_failed_recreation_restores_old_container_name(tmp_path, monkeypatch):
    old = inspection("di_" + "a" * 32, running=False)
    calls = []
    dep = SimpleNamespace(
        name="platform-test",
        ip="10.77.0.4",
        runtime=SimpleNamespace(run=lambda argv, **kw: calls.append(argv)),
        inspect=lambda: None,
    )
    monkeypatch.setattr(delivery_ports, "free_port", lambda ip: 34000)

    def fail(*a):
        raise RuntimeError("create failed")

    monkeypatch.setattr(delivery_ports, "docker_request", fail)
    with pytest.raises(RuntimeError):
        delivery_ports.recover_publication(dep, old, 8080)
    assert calls[-1] == ["docker", "rename", old["Id"], "platform-test"]


def test_running_container_is_never_recreated(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        delivery_ports.recover_publication(
            SimpleNamespace(), inspection("di_" + "a" * 32), 8080
        )


def test_observation_api_requires_auth_and_rejects_paths(tmp_path):
    app = FastAPI()

    def auth(authorization: str = Header(default="")):
        if authorization != "Bearer test":
            raise HTTPException(401)

    runtime = SimpleNamespace(root=tmp_path)
    install_observation_routes(app, auth, runtime)
    client = TestClient(app)
    assert (
        client.get(
            "/v1/delivery/instances", params={"ids": "di_" + "a" * 32}
        ).status_code
        == 401
    )
    headers = {"Authorization": "Bearer test"}
    for value in ["../escape", "ctl-platform", "proxy-edge_aaa"]:
        assert (
            client.get(
                "/v1/delivery/instances", params={"ids": value}, headers=headers
            ).status_code
            == 422
        )
    result = client.get(
        "/v1/delivery/instances", params={"ids": "di_" + "a" * 32}, headers=headers
    )
    assert result.json()["instances"][0]["ports"] == []
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('publication', [True, 80, 1111, 18880, 65536, '33001'])
def test_migration_publication_rejects_invalid_port(publication):
    deployment = SimpleNamespace(ip='10.77.0.4')
    with pytest.raises(ValueError):
        delivery_ports.run_published(deployment, [], 8080, [], publication=publication)


def test_migration_publication_never_silently_selects_another_port(monkeypatch):
    calls, removed = [], []
    monkeypatch.setattr(delivery_ports, 'free_port', lambda ip: pytest.fail('must preserve port'))
    def run(argv, **kwargs):
        calls.append(argv)
        raise RuntimeError('bind')
    deployment = SimpleNamespace(ip='10.77.0.4', runtime=SimpleNamespace(run=run),
        inspect=lambda: {'State': {'Running': False, 'Error': 'port is already allocated'}},
        remove=lambda: removed.append(True))
    with pytest.raises(RuntimeError):
        delivery_ports.run_published(deployment, ['docker', 'run'], 8080, ['image'], publication=33001)
    assert len(calls) == 1
    assert calls[0] == ['docker', 'run', '-p', '10.77.0.4:33001:8080/tcp', 'image']
    assert removed == [True]


def test_migration_publication_uses_exact_port(monkeypatch):
    calls = []
    monkeypatch.setattr(delivery_ports, 'free_port', lambda ip: pytest.fail('must preserve port'))
    deployment = SimpleNamespace(ip='10.77.0.4', runtime=SimpleNamespace(run=lambda argv, **kw: calls.append(argv)))
    delivery_ports.run_published(deployment, ['docker', 'run'], 8080, ['image'], publication=33001)
    assert calls == [['docker', 'run', '-p', '10.77.0.4:33001:8080/tcp', 'image']]


@pytest.mark.parametrize('running,port', [(True, '33002'), (False, '33001')])
def test_fixed_gateway_refuses_existing_mismatched_or_stopped_container(running, port):
    deployment = SimpleNamespace(ip='10.77.0.4', inspect=lambda: {
        'State': {'Running': running},
        'HostConfig': {'PortBindings': {'8080/tcp': [{'HostIp': '10.77.0.4', 'HostPort': port}]}}
    })
    with pytest.raises(ValueError):
        DeploymentRuntime.gateway(deployment, {'publicationPort': 33001})
