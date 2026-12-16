"""Cleanup of persisted routes remains necessary when detaching a VPS."""

import json

import pytest

from agent.src.modules import ingress


@pytest.fixture
def manager(tmp_path):
    commands = []
    value = ingress.IngressManager(
        tmp_path,
        "10.77.0.3",
        config_path=tmp_path / "nginx.conf",
        runner=commands.append,
        network_resolver=lambda: [],
    )
    value.commands = commands
    with value.connect() as db:
        for project, port in [("alpha", 20000), ("beta", 20001)]:
            route = {
                "id": project,
                "projectId": project,
                "service": "web",
                "hostname": project + ".apps.platform.internal",
                "listenPort": 80,
                "targetPort": 8080,
                "upstreamPort": port,
                "visibility": "private",
            }
            db.execute(
                "INSERT INTO routes VALUES(?,?,?,?,?)",
                (project, project, route["hostname"], 80, json.dumps(route)),
            )
    value.config_path.write_text(value.render(value.state()["routes"]))
    return value


def test_removing_project_routes_preserves_siblings_and_reloads_nginx(manager):
    manager.remove_project_routes("alpha")
    assert [r["projectId"] for r in manager.state()["routes"]] == ["beta"]
    assert manager.state()["generation"] == 1
    assert "alpha.apps.platform.internal" not in manager.config_path.read_text()
    assert "beta.apps.platform.internal" in manager.config_path.read_text()
    assert manager.commands[0][:3] == ["nginx", "-t", "-c"]
    assert manager.commands[1] == ["systemctl", "reload", "platform-ingress"]


@pytest.mark.parametrize("failure", ["validation", "reload"])
def test_cleanup_failure_preserves_previous_config_and_database(manager, failure):
    previous = manager.config_path.read_bytes()
    reloads = []

    def run(argv):
        if argv[0] == "nginx" and failure == "validation":
            raise ingress.IngressError("invalid candidate")
        if argv[0] == "systemctl":
            reloads.append(argv)
            if failure == "reload" and len(reloads) == 1:
                raise ingress.IngressError("reload failed")

    manager.runner = run
    with pytest.raises(ingress.IngressError):
        manager.remove_project_routes("alpha")
    assert manager.config_path.read_bytes() == previous
    assert len(manager.state()["routes"]) == 2
    assert manager.state()["generation"] == 0
    if failure == "reload":
        assert len(reloads) == 2


def test_cleanup_preserves_private_acl_and_validates_project(manager):
    text = manager.render(manager.state()["routes"], ["172.18.0.0/16"])
    assert "allow 172.18.0.0/16;" in text and "deny all;" in text
    with pytest.raises(ingress.IngressError):
        manager.render([], ["0.0.0.0/0"])
    with pytest.raises(ingress.IngressError):
        manager.remove_project_routes("bad;name")


def test_network_discovery_excludes_unmanaged_docker_and_host_networks(monkeypatch):
    import json
    from types import SimpleNamespace

    values = iter(
        [
            SimpleNamespace(stdout="a" * 64 + "\n"),
            SimpleNamespace(
                stdout=json.dumps(
                    [
                        {
                            "Driver": "bridge",
                            "Labels": {"com.docker.compose.project": "platform-alpha"},
                            "IPAM": {"Config": [{"Subnet": "172.18.0.0/16"}]},
                        },
                        {
                            "Driver": "bridge",
                            "Labels": {"com.docker.compose.project": "foreign"},
                            "IPAM": {"Config": [{"Subnet": "172.19.0.0/16"}]},
                        },
                        {
                            "Driver": "host",
                            "Labels": {"com.docker.compose.project": "platform-alpha"},
                            "IPAM": {"Config": [{"Subnet": "10.0.0.0/8"}]},
                        },
                    ]
                )
            ),
        ]
    )
    monkeypatch.setattr(ingress.subprocess, "run", lambda *a, **k: next(values))
    import importlib.util

    spec = importlib.util.spec_from_file_location("ingress_discovery", ingress.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.managed_container_subnets() == ["172.18.0.0/16"]
