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
