import base64
import json
from copy import deepcopy

import pytest
from pydantic import ValidationError

from agent.src.modules.configuration import (
    ConfigurationError,
    HostConfiguration,
    HostConfigurator,
    System,
)


class FakeSystem(System):
    def __init__(self, root):
        super().__init__(root)
        self.commands = []
        self.units = set()
        self.fail = None
        self.write("/etc/os-release", "ID=ubuntu\n")

    def run(self, argv, *, input=None):
        self.commands.append(argv)
        if self.fail and self.fail in argv:
            raise ConfigurationError("injected")
        if argv[:3] == ["ip", "-j", "-4"]:
            return "[]"
        if argv[:2] == ["ss", "-H"]:
            return ""
        if argv[:2] == ["systemctl", "start"]:
            self.units.add(argv[2])
        if argv[:3] == ["systemctl", "enable", "--now"]:
            self.units.add(argv[3])
        if argv[:2] == ["wg-quick", "strip"]:
            return "[Interface]\n"
        return ""

    def active(self, unit):
        return unit in self.units


@pytest.fixture
def configuration():
    key = base64.b64encode(b"a" * 32).decode()
    return {
        "hostId": "vps_1",
        "generation": 1,
        "network": {"address": "10.77.0.1/24", "privateKey": key, "hub": True},
        "dns": {"serve": True},
        "agent": {"bind": "10.77.0.1", "token": "secret-test-token-123456789"},
    }


def test_apply_is_journaled_private_and_repeatable(tmp_path, configuration):
    system = FakeSystem(tmp_path / "os")
    manager = HostConfigurator(tmp_path / "state", system)
    result = manager.apply(configuration)
    assert result["phase"] == "applied" and result["appliedGeneration"] == 1
    assert set(result["stages"]) == set(manager.stages)
    assert configuration["agent"]["token"] not in json.dumps(result)
    assert configuration["network"]["privateKey"] not in json.dumps(result)
    assert manager.apply(configuration)["phase"] == "applied"
    assert (manager.state / "desired.json").stat().st_mode & 511 == 384
    assert system.path("/etc/wireguard/wg-platform.conf").stat().st_mode & 511 == 384
    assert not any(("flush" in word for command in system.commands for word in command))


def test_generation_fencing(tmp_path, configuration):
    manager = HostConfigurator(tmp_path / "state", FakeSystem(tmp_path / "os"))
    manager.apply(configuration)
    other = deepcopy(configuration)
    other["dns"]["records"] = {"app.platform.internal": "10.77.0.1"}
    with pytest.raises(ConfigurationError, match="payload conflict"):
        manager.apply(other)
    configuration["generation"] = 2
    manager.apply(configuration)
    configuration["generation"] = 1
    with pytest.raises(ConfigurationError, match="Stale"):
        manager.apply(configuration)


def test_resume_after_failed_stage_without_secret_error(tmp_path, configuration):
    system = FakeSystem(tmp_path / "os")
    system.fail = "apt-get"
    manager = HostConfigurator(tmp_path / "state", system)
    with pytest.raises(ConfigurationError, match="HOST_CONFIG_PACKAGES"):
        manager.apply(configuration)
    assert system.read("/usr/sbin/policy-rc.d") is None
    assert manager.status()["stages"]["packages"]["status"] == "failed"
    system.fail = None
    assert manager.apply(configuration)["phase"] == "applied"


def test_preflight_routes_and_arbitrary_shell_rejected(configuration):
    configuration["network"]["peers"] = [
        {
            "publicKey": configuration["network"]["privateKey"],
            "allowedIps": ["0.0.0.0/0"],
        }
    ]
    with pytest.raises(ValidationError):
        HostConfiguration.model_validate(configuration)
    configuration["network"]["peers"] = []
    configuration["shell"] = "rm -rf /"
    with pytest.raises(ValidationError):
        HostConfiguration.model_validate(configuration)


def test_drift_is_measured(tmp_path, configuration):
    system = FakeSystem(tmp_path / "os")
    manager = HostConfigurator(tmp_path / "state", system)
    manager.apply(configuration)
    system.write("/etc/wireguard/wg-platform.conf", "changed")
    assert manager.status()["drift"] == "detected"
    assert manager.apply(configuration)["drift"] == "in_sync"


def test_active_agent_is_not_restarted_before_receipt(tmp_path, configuration):
    system = FakeSystem(tmp_path / "os")
    system.units.add("platform-agent")
    result = HostConfigurator(tmp_path / "state", system).apply(configuration)
    assert result["phase"] == "restart_required" and result["appliedGeneration"] is None
    assert ["systemctl", "restart", "platform-agent"] not in system.commands


def test_nginx_package_never_autostarts_public_default(tmp_path, configuration):
    system = FakeSystem(tmp_path / "os")
    configuration["packages"] = {"nginx": True}
    configuration["ingress"] = {"enabled": True}
    HostConfigurator(tmp_path / "state", system).apply(configuration)
    assert ["systemctl", "mask", "nginx"] in system.commands
    assert system.read("/usr/sbin/policy-rc.d") is None
    assert "listen 10.77.0.1:80" in system.read(
        "/etc/platform-agent/ingress/nginx.conf"
    )
    assert ["systemctl", "start", "nginx"] not in system.commands


def test_stable_applied_configuration_does_no_second_apt(tmp_path, configuration):
    system = FakeSystem(tmp_path / "os")
    manager = HostConfigurator(tmp_path / "state", system)
    manager.apply(configuration)
    before = len(system.commands)
    assert manager.apply(configuration)["phase"] == "applied"
    assert len(system.commands) == before


def test_dns_only_generation_uses_local_dpkg_without_apt(tmp_path, configuration):
    system = FakeSystem(tmp_path / "os")
    manager = HostConfigurator(tmp_path / "state", system)
    manager.apply(configuration)
    before = len(system.commands)
    run = system.run

    def local(argv, **kwargs):
        if argv[0] == "dpkg-query" and "Status-Abbrev" in argv[2]:
            system.commands.append(argv)
            return "".join((name + "\tii \t1.0\n" for name in argv[3:]))
        return run(argv, **kwargs)

    system.run = local
    configuration["generation"] = 2
    configuration["dns"]["records"] = {"app.platform.internal": "10.77.0.1"}
    result = manager.apply(configuration)
    assert result["stages"]["packages"]["action"] == "skipped_installed"
    assert not any((c[0] == "apt-get" for c in system.commands[before:]))


def test_reapplying_stable_config_does_not_revive_revoked_agent(
    tmp_path, configuration
):
    from agent.src.modules.identity import TokenState

    manager = HostConfigurator(tmp_path / "state", FakeSystem(tmp_path / "os"))
    manager.apply(configuration)
    lifecycle = TokenState(tmp_path / "state", configuration["agent"]["token"])
    lifecycle.revoke()
    manager.apply(configuration)
    assert not lifecycle.verify(configuration["agent"]["token"])


def test_configuration_api_subprocess_can_import_agent_without_inheriting_secrets(
    tmp_path, configuration
):
    """Exercises the actual CLI subprocess, which safely refuses the non-Linux test OS."""
    import platform
    import time

    from fastapi.testclient import TestClient

    from agent.src.app import create_app

    if platform.system() == "Linux":
        pytest.skip(
            "CLI would configure the real Linux host; run on an isolated system instead"
        )
    token = configuration["agent"]["token"]
    with TestClient(
        client=("127.0.0.1", 50000),
        app=create_app(tmp_path / "agent", token),
        headers={"Authorization": "Bearer " + token},
    ) as client:
        result = client.post(
            "/v1/configurations/apply",
            json={"commandId": "config-import", "configuration": configuration},
        )
        assert result.status_code == 202
        deadline = time.time() + 15
        while time.time() < deadline:
            receipt = client.get("/v1/commands/config-import").json()
            if receipt["status"] not in ("queued", "running"):
                break
            time.sleep(0.05)
        output = client.get("/v1/commands/config-import/logs").json()["data"]
        assert json.loads(output)["phase"] == "failed"
        assert "ModuleNotFoundError" not in output and token not in output


def test_regular_resolv_conf_is_connected_to_split_dns_with_original_upstreams(
    tmp_path, configuration
):
    system = FakeSystem(tmp_path / "os")
    system.units.add("systemd-resolved")
    system.write("/etc/resolv.conf", "nameserver 77.88.8.8\nnameserver 8.8.8.8\n")
    manager = HostConfigurator(tmp_path / "state", system)
    result = manager.apply(configuration)
    assert result["dnsResolver"] == "systemd-resolved"
    assert (
        system.link_target("/etc/resolv.conf")
        == "/run/systemd/resolve/stub-resolv.conf"
    )
    assert (
        system.read("/etc/platform-agent/resolv.conf.original")
        == "nameserver 77.88.8.8\nnameserver 8.8.8.8\n"
    )
    assert "DNS=77.88.8.8 8.8.8.8" in system.read(
        "/etc/systemd/resolved.conf.d/90-platform-upstream.conf"
    )
    assert [
        "resolvectl",
        "domain",
        "wg-platform",
        "~platform.internal",
    ] in system.commands
    system.path("/etc/resolv.conf").unlink()
    system.write("/etc/resolv.conf", "nameserver 8.8.8.8\n")
    assert manager.status()["drift"] == "detected"
    manager.apply(configuration)
    assert (
        system.link_target("/etc/resolv.conf")
        == "/run/systemd/resolve/stub-resolv.conf"
    )


def test_changed_configurator_implementation_reconciles_same_desired_generation(
    tmp_path, configuration
):
    system = FakeSystem(tmp_path / "os")
    manager = HostConfigurator(tmp_path / "state", system)
    manager.apply(configuration)
    old = json.loads(manager.journal.read_text())
    old.pop("implementationVersion")
    manager.journal.write_text(json.dumps(old))
    before = len(system.commands)
    assert manager.apply(configuration)["phase"] == "applied"
    assert len(system.commands) > before


def test_package_commands_keep_host_configuration_without_stdin(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    from agent.src.infrastructure.system import System

    calls = []

    def execute(argv, **options):
        calls.append((argv, options))
        return SimpleNamespace(returncode=0, stdout="installed")

    monkeypatch.setattr(subprocess, "run", execute)
    system = System(tmp_path)
    assert system.run(["apt-get", "install", "-y", "systemd-resolved"]) == "installed"
    argv, options = calls[0]
    assert "Dpkg::Options::=--force-confold" in argv
    assert "Dpkg::Options::=--force-confdef" in argv
    assert options["env"]["DEBIAN_FRONTEND"] == "noninteractive"
    assert options["stdin"] == subprocess.DEVNULL
