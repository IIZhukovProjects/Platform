import socket

import pytest
from platform_cli.client import ClientError
from platform_cli.instance import wizard


def test_wizard_uses_selected_vps_for_both_ingress_domains(monkeypatch):
    addresses = ["198.51.100.1", "198.51.100.2", "198.51.100.3"]
    answers = iter(
        [
            *addresses,
            "",
            "3",
            "1,3",
            "2",
            "198.51.100.2,1,198.51.100.3",
            "3",
            "",
            "platform.example.org",
            "grafana.example.org",
            "admin@example.org",
        ]
    )
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr("getpass.getpass", lambda _: "entered password")
    topology, passwords = wizard("production")
    assert topology.ingress == [addresses[1], addresses[0], addresses[2]]
    assert topology.edge == addresses[1]
    assert topology.database == [addresses[2]]
    assert topology.replicas == [addresses[0], addresses[2]]
    assert topology.acme_email == "admin@example.org"
    assert set(passwords) == set(addresses)

    checked = []

    def resolve(domain, port, family):
        assert family == socket.AF_INET
        checked.append(domain)
        return [(family, 0, 0, "", (address, 0)) for address in addresses]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    topology.validate_dns()
    assert checked == ["platform.example.org", "grafana.example.org"]

    addresses.pop()
    with pytest.raises(ClientError, match="every selected ingress VPS"):
        topology.validate_dns()


def test_worker_hosts_keep_the_api_and_vpn_on_the_replica():
    from platform_cli.installation import Installation
    from platform_cli.instance import Topology, WORKERS

    replica, worker = "198.51.100.1", "198.51.100.2"
    topology = Topology(
        "production", [replica, worker], [replica], [replica], [], replica, replica
    )
    hosts = {replica: {"mesh": "10.77.0.1"}, worker: {"mesh": "10.77.0.2"}}
    connections = {replica: object(), worker: object()}
    default = Installation(topology, connections, "test")
    assert set(default.bundle(replica, hosts, {})["services"]) == {
        "api", "ui", "vpn", *WORKERS
    }

    topology.worker_hosts = [worker]
    topology.__post_init__()
    separate = Installation(topology, connections, "test")
    assert topology.service_hosts == [worker, replica]
    assert set(separate.bundle(replica, hosts, {})["services"]) == {"api", "ui", "vpn"}
    workers = separate.bundle(worker, hosts, {})["services"]
    assert set(workers) == set(WORKERS)
    assert workers["delivery"]["environment"]["PLATFORM_DELIVERY_DOCKER_HOST"] == (
        "unix:///builder/docker.sock"
    )


def test_release_verification_rejects_worker_running_the_old_image(monkeypatch):
    from platform_cli.installation import Installation
    from platform_cli.instance import Topology, WORKERS

    replica, worker = "198.51.100.1", "198.51.100.2"
    topology = Topology(
        "production", [replica, worker], [replica], [replica], [], replica, replica,
        worker_hosts=[worker],
    )

    class WorkerHost:
        def command(self, *argv):
            assert argv[:2] == ("docker", "ps")
            return "\n".join(
                f"{role} platform-install-control:{'old' if role == 'delivery' else 'new'}"
                for role in WORKERS
            )

    install = Installation(topology, {replica: object(), worker: WorkerHost()}, "new")
    hosts = {worker: {"mesh": "10.77.0.2"}}

    def check(label, fetch, success, **kwargs):
        assert "delivery" in label
        assert not success(fetch())
        raise ClientError("Timed out waiting for " + label)

    monkeypatch.setattr("platform_cli.installation.poll", check)
    with pytest.raises(ClientError, match="delivery"):
        install.verify_release(worker, install.bundle(worker, hosts, {}))
