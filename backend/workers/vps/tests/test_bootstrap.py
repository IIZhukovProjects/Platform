import json
import os
from unittest.mock import Mock, patch

import pytest

from platform_backend.infrastructure.ssh import SSHError as BootstrapError
from platform_vps_worker.bootstrap import (
    _installer,
    _private_write,
    bootstrap_host,
    publish_project_dns,
)
from platform_vps_worker.mesh import dns_config, forwarding_script, keypair, wg_config


def test_mesh_never_overrides_default_route():
    private, public = keypair()
    with pytest.raises(ValueError):
        wg_config(
            private,
            "10.77.0.2/24",
            [{"public_key": public, "allowed_ips": ["0.0.0.0/0"]}],
        )
    assert "AllowedIPs = 10.77.0.0/24" in wg_config(
        private,
        "10.77.0.2/24",
        [
            {
                "public_key": public,
                "allowed_ips": ["10.77.0.0/24"],
                "endpoint": "example.com:51820",
            }
        ],
    )


def test_dns_is_private_zone_and_public_forwarders():
    value = dns_config(
        "10.77.0.1", "platform.internal", {"node.vps.platform.internal": "10.77.0.1"}
    )
    assert "listen-address=10.77.0.1" in value and "server=1.1.1.1" in value
    with pytest.raises(ValueError):
        dns_config("10.77.0.1", "a; bad", {})


def test_forwarding_scope():
    value = forwarding_script("10.77.0.0/24")
    assert (
        "-i wg-platform -o wg-platform -s 10.77.0.0/24 -d 10.77.0.0/24 -j ACCEPT"
        in value
    )
    assert "iptables -F" not in value and "iptables -P" not in value
    with pytest.raises(ValueError):
        forwarding_script("0.0.0.0/0")


def test_private_file_mode(tmp_path):
    path = tmp_path / "key"
    _private_write(path, "value")
    assert path.stat().st_mode & 511 == 384


def test_installer_only_installs_python_and_delegates_host_setup():
    script = _installer("/tmp/private", "a" * 64)
    assert "install -y -qq python3-venv" in script
    assert "Dpkg::Options::=--force-confold" in script
    assert "apt-get install -y -qq docker" not in script
    assert "wg syncconf" not in script and "dnsmasq --" not in script
    assert "/opt/platform-agent/agent/main.py configure" in script
    assert "websockets==17.4" in script and "websockets==16.1.1" in script
    assert "python_version < '3.11'" in script and "uvicorn==0.54.0" in script
    assert "sha256sum -c" in script
    assert script.index("-name __pycache__") < script.index("main.py configure")
    assert script.index("main.py configure") < script.index(
        "systemctl restart platform-agent"
    )
    assert script.count("--state-dir /var/lib/platform-agent") == 2


def base_inputs(tmp_path):
    source = tmp_path / "platform_agent"
    source.mkdir()
    (source / "main.py").write_text("")
    host = {
        "id": "vps_1",
        "name": "first",
        "ssh_host": "example.com",
        "agent_token": "a" * 32,
        "mesh_ip": "10.77.0.1",
    }
    return (
        host,
        {"state_dir": str(tmp_path / "state"), "agent_source_dir": str(source)},
    )


def test_hub_uses_one_ssh_exec_and_private_sftp_bundle(tmp_path):
    host, config = base_inputs(tmp_path)
    client = Mock()
    with (
        patch(
            "platform_vps_worker.bootstrap._connect",
            return_value=(client, "SHA256:test"),
        ),
        patch("platform_vps_worker.bootstrap._upload") as upload,
        patch(
            "platform_vps_worker.bootstrap._run",
            return_value='{"phase":"applied","appliedGeneration":1}',
        ) as run,
    ):
        first = bootstrap_host(host, config)
        again = bootstrap_host(host, first["network"])
    assert run.call_count == 2
    assert all(
        ("/bin/sh /tmp/platform-agent-" in c.args[1] for c in run.call_args_list)
    )
    assert client.open_sftp.return_value.mkdir.call_count == 2
    assert (
        first["network"]["controller_public_key"]
        == again["network"]["controller_public_key"]
    )
    assert (
        first["network"]["host_generations"]["vps_1"]
        == again["network"]["host_generations"]["vps_1"]
    )
    configuration = next(
        (
            json.loads(c.args[2])
            for c in upload.call_args_list
            if c.args[1].endswith("configuration.json")
        )
    )
    assert configuration["agent"]["terminalEnabled"] is True
    assert configuration["network"]["hub"] is True
    assert first["agent_url"] == "http://10.77.0.1:1111"


def test_desired_persisted_before_remote_execution(tmp_path):
    host, config = base_inputs(tmp_path)
    events = []

    def persist(identity, spec):
        events.append("persist")
        return {**spec, "generation": 7}

    config["_persist_spec"] = persist
    with (
        patch(
            "platform_vps_worker.bootstrap._connect",
            return_value=(Mock(), "SHA256:test"),
        ),
        patch("platform_vps_worker.bootstrap._upload"),
        patch(
            "platform_vps_worker.bootstrap._run",
            side_effect=lambda *a: events.append("exec") or '{"phase":"applied"}',
        ),
    ):
        result = bootstrap_host(host, config)
    assert events == ["persist", "exec"]
    assert result["network"]["host_generations"]["vps_1"] == 7
    assert "_persist_spec" not in result["network"]


def test_invalid_secret_rejected_before_ssh(tmp_path):
    host, config = base_inputs(tmp_path)
    host["agent_token"] = "bad"
    with patch("platform_vps_worker.bootstrap._connect") as connect:
        with pytest.raises(ValueError):
            bootstrap_host(host, config)
        connect.assert_not_called()


def test_dns_updates_agent_without_ssh(tmp_path):
    host, config = base_inputs(tmp_path)
    with (
        patch(
            "platform_vps_worker.bootstrap._connect",
            return_value=(Mock(), "SHA256:test"),
        ),
        patch("platform_vps_worker.bootstrap._upload"),
        patch("platform_vps_worker.bootstrap._run", return_value='{"phase":"applied"}'),
    ):
        config = bootstrap_host(host, config)["network"]
    client = Mock()
    seen = {}

    def request(method, path, data=None):
        if method == "POST":
            seen.update(data["configuration"])
            return {"status": "succeeded"}
        import hashlib
        import json

        return {
            "phase": "applied",
            "hostId": seen["hostId"],
            "desiredGeneration": seen["generation"],
            "appliedGeneration": seen["generation"],
            "digest": hashlib.sha256(
                json.dumps(seen, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "drift": "in_sync",
        }

    client.request.side_effect = request
    with (
        patch("platform_vps_worker.bootstrap.AgentClient", return_value=client),
        patch("platform_vps_worker.bootstrap._connect") as ssh,
    ):
        result = publish_project_dns(config, {"app.platform.internal": "10.77.0.1"})
        ssh.assert_not_called()
    assert (
        result["host_specs"]["vps_1"]["dns"]["records"]["app.platform.internal"]
        == "10.77.0.1"
    )


def test_first_hub_address_must_match_reserved_ip(tmp_path):
    host, config = base_inputs(tmp_path)
    host["mesh_ip"] = "10.77.0.3"
    with patch("platform_vps_worker.bootstrap._connect") as ssh:
        with pytest.raises(BootstrapError, match="reserved"):
            bootstrap_host(host, config)
        ssh.assert_not_called()


def test_agent_archive_is_content_deterministic(tmp_path):
    from platform_vps_worker.bootstrap import _agent_archive

    source = tmp_path / "platform_agent"
    source.mkdir()
    file = source / "main.py"
    file.write_text("print(1)")
    first = _agent_archive(source)
    os.utime(file, (123456, 123456))
    assert _agent_archive(source) == first
    file.write_text("print(2)")
    assert _agent_archive(source) != first


def test_upgrade_preserves_host_settings_and_stable_dns(tmp_path):
    host, config = base_inputs(tmp_path)
    with (
        patch(
            "platform_vps_worker.bootstrap._connect",
            return_value=(Mock(), "SHA256:test"),
        ),
        patch("platform_vps_worker.bootstrap._upload"),
        patch("platform_vps_worker.bootstrap._run", return_value='{"phase":"applied"}'),
    ):
        config = bootstrap_host(host, config)["network"]
        old = config["host_specs"][host["id"]]
        old["agent"]["terminalEnabled"] = False
        old["ingress"]["enabled"] = False
        host.update(name="renamed", dns_name="first.vps.platform.internal")
        config = bootstrap_host(host, config)["network"]
    spec = config["host_specs"][host["id"]]
    assert spec["agent"]["terminalEnabled"] is False
    assert spec["ingress"]["enabled"] is False
    assert "renamed.vps.platform.internal" not in config["dns_records"]
    assert config["dns_records"]["first.vps.platform.internal"] == host["mesh_ip"]
