import base64
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent.src.modules.configuration import HostConfiguration, HostConfigurator
from agent.src.modules.identity import TokenState
from agent.src.tasks.observability import dns_patch as patch
from agent.src.tasks.runtime import DataRuntime
from agent.tests.test_host_config import FakeSystem


@pytest.fixture
def fixture(tmp_path):
    system = FakeSystem(tmp_path / "os")
    manager = HostConfigurator(tmp_path / "state", system)
    name = "primary.obs-fixture.obs.platform.internal"
    spec = {
        "hostId": "vps_fixture",
        "generation": 3,
        "network": {
            "address": "10.77.0.1/24",
            "privateKey": base64.b64encode(b"a" * 32).decode(),
            "hub": True,
        },
        "dns": {
            "serve": True,
            "records": {name: "10.77.0.2", "unrelated.platform.internal": "10.77.0.8"},
        },
        "agent": {"bind": "10.77.0.1", "token": "fixture-agent-token-long-enough"},
    }
    manager.apply(spec)
    system.units.add("platform-dns")
    system.commands.clear()
    properties = dict.fromkeys(patch.EMPTY_UNIT_PROPERTIES, "")
    properties.update(
        LoadState="loaded",
        ActiveState="active",
        NeedDaemonReload="no",
        FragmentPath=patch.DNS_UNIT,
        Type="simple",
        Restart="on-failure",
        ExecStart="{ path=/usr/sbin/dnsmasq ; argv[]="
        + patch.DNS_ARGV
        + " ; ignore_errors=no ; pid=12 ; code=(null) ; status=0/0 }",
        Requires="sysinit.target wg-quick@wg-platform.service",
        After="basic.target sysinit.target wg-quick@wg-platform.service",
        Before="shutdown.target multi-user.target",
        Conflicts="shutdown.target",
    )
    system.loaded_dns_properties = properties
    original_run = system.run

    def run(argv, **kwargs):
        if argv[:3] == ["systemctl", "show", "platform-dns.service"]:
            return "\n".join(
                key + "=" + value for key, value in system.loaded_dns_properties.items()
            )
        return original_run(argv, **kwargs)

    system.run = run
    runtime = SimpleNamespace(
        write=lambda path, value: DataRuntime.write(None, path, value)
    )
    before = HostConfiguration.model_validate(spec).model_dump(mode="json")
    desired = deepcopy(before)
    desired["generation"] += 1
    desired["dns"]["records"][name] = "10.77.0.3"
    request = {
        "expectedProof": patch.inspect(manager),
        "zoneId": "obs_fixture",
        "changes": [{"name": name, "old": "10.77.0.2", "new": "10.77.0.3"}],
        "desiredGeneration": 4,
        "desiredConfigurationHash": patch.sha(patch.canonical(desired)),
    }
    return runtime, manager, system, request, before, desired


def test_dns_patch_preserves_all_other_spec_files_credentials_and_lifecycle(fixture):
    runtime, manager, system, request, before, desired = fixture
    files = {
        str(path): path.read_bytes()
        for path in system.root.rglob("*")
        if path.is_file()
    }
    lifecycle = TokenState(manager.state.parent, before["agent"]["token"]).read()
    result = patch.perform(
        runtime, None, "patch-observability-dns", request, manager=manager
    )
    assert result["generation"] == 4 and result["applied"]
    assert json.loads((manager.state / "desired.json").read_text()) == desired
    assert manager.status()["drift"] == "in_sync"
    assert TokenState(manager.state.parent, before["agent"]["token"]).read() == {
        **lifecycle,
        "configGeneration": 4,
    }
    assert all(
        path == str(system.path(patch.DNS_FILE)) or open(path, "rb").read() == content
        for path, content in files.items()
    )
    assert system.commands[0][0:2] == ["dnsmasq", "--test"]
    assert system.commands[1:] == [["systemctl", "restart", "platform-dns"]]
    assert before["agent"]["token"] not in json.dumps(result)
    assert before["network"]["privateKey"] not in json.dumps(result)
    system.commands.clear()
    assert (
        patch.perform(
            runtime, None, "patch-observability-dns", request, manager=manager
        )
        == result
    )
    assert system.commands == []


@pytest.mark.parametrize(
    "drift",
    [
        "record",
        "central-hash",
        "generation",
        "foreign-name",
        "network-file",
        "dns-file",
    ],
)
def test_drift_refuses_before_dns_effect(fixture, drift):
    runtime, manager, system, request, before, desired = fixture
    if drift == "record":
        request["changes"][0]["old"] = "10.77.0.9"
    elif drift == "central-hash":
        request["desiredConfigurationHash"] = "0" * 64
    elif drift == "generation":
        request["desiredGeneration"] = 5
    elif drift == "foreign-name":
        request["changes"][0]["name"] = "unrelated.platform.internal"
    elif drift == "network-file":
        system.write("/etc/wireguard/wg-platform.conf", "foreign")
    else:
        system.write(patch.DNS_FILE, "foreign")
    previous = system.read(patch.DNS_FILE)
    with pytest.raises(ValueError):
        patch.perform(
            runtime, None, "patch-observability-dns", request, manager=manager
        )
    assert system.read(patch.DNS_FILE) == previous
    assert system.commands == []
    assert json.loads((manager.state / "desired.json").read_text()) == before


def test_process_loss_after_dns_publication_resumes_without_network_apply(fixture):
    runtime, manager, system, request, before, desired = fixture
    write = runtime.write

    class ProcessLost(BaseException):
        pass

    def interrupted(path, content):
        write(path, content)
        if path == system.path(patch.DNS_FILE):
            raise ProcessLost()

    runtime.write = interrupted
    with pytest.raises(ProcessLost):
        patch.perform(
            runtime, None, "patch-observability-dns", request, manager=manager
        )
    assert (
        TokenState(manager.state.parent, before["agent"]["token"]).config_generation
        == 3
    )
    runtime.write = write
    result = patch.perform(
        runtime, None, "patch-observability-dns", request, manager=manager
    )
    assert result["generation"] == 4
    assert not any(
        command[0] in ("wg", "ip", "iptables", "apt-get", "resolvectl")
        for command in system.commands
    )


@pytest.mark.parametrize(
    "drift",
    [
        "unit-file",
        "ExecStartPre",
        "ExecStop",
        "ExecStopPost",
        "ExecStart",
        "Requires",
        "After",
        "PartOf",
        "DropInPaths",
        "NeedDaemonReload",
        "EnvironmentFiles",
        "ConsistsOf",
        "RequiredBy",
        "FailureAction",
    ],
)
def test_changed_dns_unit_or_loaded_hook_refuses_before_dns_write(fixture, drift):
    runtime, manager, system, request, before, desired = fixture
    if drift == "unit-file":
        system.write(
            patch.DNS_UNIT, patch.DNS_UNIT_TEXT + "ExecStartPre=/bin/sh /foreign-hook\n"
        )
    elif drift == "NeedDaemonReload":
        system.loaded_dns_properties[drift] = "yes"
    else:
        system.loaded_dns_properties[drift] = "foreign-network-hook.service"
    previous_dns = system.read(patch.DNS_FILE)
    previous_spec = (manager.state / "desired.json").read_bytes()
    with pytest.raises(ValueError):
        patch.perform(
            runtime, None, "patch-observability-dns", request, manager=manager
        )
    assert system.read(patch.DNS_FILE) == previous_dns
    assert (manager.state / "desired.json").read_bytes() == previous_spec
    assert system.commands == []
