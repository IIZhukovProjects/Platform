"""One-shot diagnostics must leave the host only after bounded redaction."""

import io
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent.src.tasks.delivery import logs
from agent.src.tasks.delivery.runtime import DeploymentRuntime


class Process:
    returncode = 0

    def __init__(self, output):
        self.stdout = io.BytesIO(output)

    def wait(self, timeout=None):
        return 0


@pytest.mark.parametrize(
    "output",
    [
        b"prefix hidden-value suffix\n",
        b"a" * 8190 + b"hidden-value\n",
        b"password=unknown-value\nAuthorization: Bearer unknown-value\n",
        b"postgres://user:password@database/db\n",
        b"\x1b[31mhidden-value\x1b[0m\n",
        b"-----BEGIN PRIVATE KEY-----\nprivate key bytes\n-----END PRIVATE KEY-----\n",
    ],
)
def test_capture_redacts_before_receipt(monkeypatch, output):
    monkeypatch.setattr(logs.subprocess, "Popen", lambda *a, **k: Process(output))
    result = logs.capture("owned", ("hidden-value",))
    assert result["available"] and result["redacted"]
    for forbidden in (
        "hidden-value",
        "unknown-value",
        "user:password",
        "\x1b",
        "private key bytes",
    ):
        assert forbidden not in result["text"]


def test_capture_drops_oversized_and_unterminated_lines_and_bounds_total(monkeypatch):
    output = (
        b"x" * (logs.LIMIT + 10) + b"\n" + b"safe line\n" * 20000 + b"hidden-prefix"
    )
    monkeypatch.setattr(logs.subprocess, "Popen", lambda *a, **k: Process(output))
    result = logs.capture("owned", ())
    assert result["truncated"] and len(result["text"].encode()) <= logs.LIMIT
    assert "hidden-prefix" not in result["text"]


@pytest.mark.parametrize("code", [0, 7])
def test_command_captures_before_removal_and_preserves_nonzero(
    code, monkeypatch, tmp_path
):
    events = []

    @contextmanager
    def registry(*args):
        yield ["docker"], tmp_path

    monkeypatch.setattr("agent.src.tasks.delivery.runtime.registry_session", registry)
    monkeypatch.setattr(
        logs,
        "capture",
        lambda *a: events.append("capture")
        or dict(available=True, text="safe\n", truncated=False, redacted=True),
    )
    runtime = SimpleNamespace(
        settings=SimpleNamespace(private_ip="10.77.0.4"),
        run=lambda argv, **kw: str(code).encode() if argv[1] == "wait" else b"",
        write=lambda *a: None,
    )
    deployment = DeploymentRuntime(
        runtime, tmp_path / "di_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    )
    monkeypatch.setattr(deployment, "inspect", lambda: None)
    monkeypatch.setattr(deployment, "remove", lambda: events.append("remove"))
    payload = dict(
        image="registry/app@sha256:" + "a" * 64,
        env={"TOKEN": "secret"},
        cpu=1,
        memory=1024**3,
        captureLogs=True,
    )
    result = deployment.start(payload, one_shot=True)
    assert result["exitCode"] == code
    assert events == ["capture", "remove"]


def test_capture_redacts_multiline_fragments_and_encoded_values(monkeypatch):
    from base64 import b64encode
    from urllib.parse import quote

    secret = "abc/def+ghi"
    encoded = b64encode(secret.encode()).decode()
    quoted = quote(secret, safe="")
    output = ("abc\ndef\n" + secret + "\n" + encoded + "\n" + quoted + "\n").encode()
    monkeypatch.setattr(logs.subprocess, "Popen", lambda *a, **k: Process(output))
    result = logs.capture("owned", ("abc\ndef", secret))
    assert result["available"]
    for forbidden in ("abc", "def", secret, encoded, quoted):
        assert forbidden not in result["text"]


def test_reader_failure_does_not_report_successful_capture(monkeypatch):
    class BrokenStream(io.BytesIO):
        def read(self, *args):
            raise OSError("fixture failure")

    process = Process(b"")
    process.stdout = BrokenStream()
    monkeypatch.setattr(logs.subprocess, "Popen", lambda *a, **k: process)
    result = logs.capture("owned", ())
    assert not result["available"]
    assert result["text"] == ""
    assert result["unavailableReason"] == "capture_failed"


def test_short_values_do_not_rewrite_inserted_redaction_markers():
    result = logs.sanitize("A D E token-value", ("A", "D", "E", "token-value"))
    assert result == "[REDACTED] [REDACTED] [REDACTED] [REDACTED]"
    assert len(result) <= 64
