"""Submit one source-only operation and observe its pinned SSH receipt."""

import base64
import hashlib
import json
import shlex
import time
from pathlib import Path

import paramiko

import agent
from agent.src.infrastructure import software_installer as supervisor
from platform_backend.infrastructure.execution import ReceiptWaitExpired, checkpoint
from platform_backend.infrastructure.ssh import connect_ssh
from platform_backend.infrastructure.vps.enrollment import agent_archive
from platform_backend.modules.vps import service as state


def remote_call(client, program, action, operation, body=None):
    command = shlex.join(("/usr/bin/python3", "-I", "-c", program, action, operation))
    if not getattr(client, "_platform_root", False):
        command = "sudo -n " + command
    stdin, stdout, stderr = client.exec_command(command, timeout=30)
    try:
        if body is not None:
            stdin.write(supervisor.canonical(body))
        stdin.channel.shutdown_write()
        output = stdout.read(65537)
        if len(output) > 65536 or stdout.channel.recv_exit_status():
            raise OSError("Host software receipt unavailable")
        return json.loads(output)
    finally:
        stdin.close()
        stdout.close()
        stderr.close()
        stdout.channel.close()


def install_software(store, job, host, public, credentials, current, request_agent):
    payload = json.loads(job["input"])
    operation = job["id"]
    source_hash = payload["sourceSha256"]
    version = payload["version"]
    if version != state.AGENT_VERSION or not supervisor.SHA.fullmatch(source_hash):
        raise ValueError("Unsupported software release pin")
    pin = public.get("hostKeyFingerprint") or credentials.get("expected_fingerprint")
    if not pin or host["status"] != "ready":
        raise RuntimeError(
            "Software-only upgrade requires an active VPS and an explicit SSH pin"
        )
    program = Path(supervisor.__file__).read_text()
    connection_spec = {**credentials, "expected_fingerprint": pin}
    context = {
        "jobId": operation,
        "hostId": host["id"],
        "version": version,
        "sourceSha256": source_hash,
    }

    def authorize():
        checkpoint()
        state.authorize_queued_command(store, job)

    def ssh(action, body=None):
        authorize()
        client, _ = connect_ssh(connection_spec, store.state_dir)
        try:
            authorize()
            result = remote_call(client, program, action, operation, body)
            authorize()
            return result
        finally:
            client.close()

    def matches(value):
        return isinstance(value, dict) and all(
            value.get(key) == item for key, item in context.items()
        )

    stage = "software-submission"
    before = any(
        item["key"] == stage for item in state.operation_steps(store, operation)
    )
    try:
        status = ssh("status")
    except (OSError, ValueError, paramiko.SSHException):
        if before:
            raise ReceiptWaitExpired(
                "Software status unknown; inspect the original host receipt"
            ) from None
        raise
    if status is None and not before:
        # Use the agent bundled in the worker's own release. An operator cannot
        # point this path at a URL, another fixture, or a host filesystem path.
        archive = agent_archive(Path(agent.__file__).resolve().parent)
        if hashlib.sha256(archive).hexdigest() != source_hash:
            raise ValueError(
                "Requested archive does not match the worker's bundled agent"
            )
        identity = request_agent(None, "GET", "/v1/identity")
        available = request_agent(None, "GET", "/v1/data/capabilities")
        if not supervisor.has_capabilities(available, supervisor.GATE_FEATURE):
            raise RuntimeError("Installed agent has no software-upgrade writer gate")
        if (
            identity.get("status") != "ready"
            or not identity.get("bootId")
            or identity.get("identity") != current["remote_identity"]
            or identity.get("credentialGeneration") != current["credential_generation"]
            or identity.get("configGeneration") != current["applied_generation"]
            or current["applied_generation"] != current["desired_generation"]
        ):
            raise RuntimeError(
                "Authenticated agent identity or generation differs from controller"
            )
        body = {
            **context,
            **{
                name: identity[name]
                for name in (
                    "identity",
                    "bootId",
                    "credentialGeneration",
                    "configGeneration",
                )
            },
            "previousVersion": identity["version"],
            "tokenHash": hashlib.sha256(
                credentials["agent_token"].encode()
            ).hexdigest(),
            "archive": base64.b64encode(archive).decode(),
            "program": program,
        }
        authorize()
        # Persist submission intent before entering SSH. A failed or lost reply
        # can only poll this operation. It can never make a second submission.
        state.step(store, operation, stage, "running", attempt=job["fence"])
        try:
            status = ssh("submit", body)
        except (OSError, ValueError, paramiko.SSHException):
            status = None
    deadline = time.monotonic() + supervisor.OBSERVE_TIMEOUT
    while True:
        if status is not None and matches(status):
            phase = status["status"]
            if phase == "succeeded" and status.get("sourceMatches") is True:
                live = request_agent(None, "GET", "/v1/identity")
                available = request_agent(None, "GET", "/v1/data/capabilities")
                attested = status["installed"]
                if (
                    not supervisor.same_identity(live, attested)
                    or live.get("bootId") != attested.get("bootId")
                    or live.get("version") != version
                    or not supervisor.has_capabilities(
                        available, supervisor.GATE_FEATURE, supervisor.REGISTRY_FEATURE
                    )
                ):
                    raise RuntimeError(
                        "Current agent does not match the software receipt"
                    )
                state.step(store, operation, stage, "succeeded", attempt=job["fence"])
                return live, {"sourceSha256": source_hash, "softwareStatus": phase}
            if phase in ("refused", "rolled_back", "needs_attention"):
                state.step(
                    store,
                    operation,
                    stage,
                    "needs_attention",
                    attempt=job["fence"],
                    details={"hostReceiptStatus": phase, "code": status.get("error")},
                )
                raise RuntimeError("Host software promotion did not succeed")
        incomplete = (
            isinstance(status, dict) and status.get("status") == "incomplete_submission"
        )
        if status is not None and not matches(status) and not incomplete:
            raise RuntimeError("Host software receipt identity differs")
        if time.monotonic() >= deadline:
            raise ReceiptWaitExpired(
                "Software outcome unknown; inspect the original host receipt"
            )
        time.sleep(2)
        try:
            status = ssh("status")
        except (OSError, ValueError, paramiko.SSHException):
            status = None
