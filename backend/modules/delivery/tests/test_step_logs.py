import os
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from platform_backend.common.errors import DomainError
from platform_backend.infrastructure.delivery.runner import run
from platform_backend.modules.delivery.step_logs import (
    StepLog,
    active_log,
    logs,
    page,
    redact,
)


@pytest.fixture
def capture(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "logs.db"))
    logs.create(engine)
    record = dict(stepId="step_one", name="tests", status="running")
    operation = dict(id="op_one", steps=[record])
    from contextlib import contextmanager

    @contextmanager
    def transaction(**kwargs):
        with engine.begin() as connection:
            yield SimpleNamespace(connection=connection)

    context = SimpleNamespace(
        operation=operation,
        repository=SimpleNamespace(engine=engine, transaction=transaction),
        check=lambda connection=None: None,
    )
    sink = StepLog(context, record)
    yield sink, operation, engine
    engine.dispose()


def contents(operation, engine):
    return "".join(
        i["text"] for i in page(engine, operation, "step_one", None, 65536)["items"]
    )


def test_redacts_known_credentials_split_across_chunks_before_storage(capture):
    sink, operation, engine = capture
    sink.write("stdout", "value=sec", ["secret-value"])
    sink.write("stdout", "ret-value\nAuthorization: Bearer abc\n")
    sink.write("stderr", "postgres://user:password@database/name\n")
    sink.write(
        "stdout",
        "-----BEGIN PRIVATE KEY-----\nsecret body\n-----END PRIVATE KEY-----\n",
    )
    sink.finish()
    text = contents(operation, engine)
    for value in ("secret-value", "Bearer abc", "user:password", "secret body"):
        assert value not in text
    assert "redacted" in text


def test_output_cap_continues_accepting_without_unbounded_storage(capture):
    sink, operation, engine = capture
    for _ in range(1500):
        sink.write("stdout", "x" * 1024 + "\n")
    sink.write("stdout", "x" * 10000)
    sink.write("stdout", "tail\n")
    sink.finish()
    assert sink.size <= 1024 * 1024
    assert sink.truncated
    assert len(sink.pending) == 0


def test_pagination_cursors_are_scoped_and_legacy_is_explicit(capture):
    sink, operation, engine = capture
    sink.write("system", "one\ntwo\nthree\n")
    sink.finish()
    first = page(engine, operation, "step_one", None, 4)
    second = page(engine, operation, "step_one", first["nextCursor"], 4)
    assert first["hasMore"] and second["items"][0]["text"] == "two\n"
    with pytest.raises(DomainError, match="cursor"):
        page(engine, dict(operation, id="other"), "step_one", first["nextCursor"], 4)
    legacy = dict(id="legacy", steps=[dict(name="old", status="failed")])
    assert page(engine, legacy, "0", None, 1024)["unavailableReason"] == "not_captured"


def test_runner_captures_success_failure_and_timeout_without_secret_values(
    capture, tmp_path
):
    sink, operation, engine = capture
    token = active_log.set(sink)
    try:
        env = dict(os.environ, API_TOKEN="private-value")
        assert (
            run([sys.executable, "-c", "print('hello')"], tmp_path, env, "test")
            == "hello"
        )
        with pytest.raises(DomainError, match="Build step failed"):
            run(
                [
                    sys.executable,
                    "-c",
                    "import sys; print('private-value', file=sys.stderr); sys.exit(7)",
                ],
                tmp_path,
                env,
                "failing test",
            )
        assert sink.record["exitCode"] == 7
        with pytest.raises(DomainError, match="Build step failed"):
            run(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                tmp_path,
                env,
                "timeout test",
                timeout=0.1,
            )
    finally:
        active_log.reset(token)
    sink.finish()
    text = contents(operation, engine)
    assert "hello" in text and "private-value" not in text
    assert "Command failed" in text


@pytest.mark.parametrize("cursor", ["!not_base64", "e30", "W10", "bnVsbA"])
def test_malformed_cursor_never_becomes_server_error(capture, cursor):
    _sink, operation, engine = capture
    with pytest.raises(DomainError, match="cursor"):
        page(engine, operation, "step_one", cursor, 1024)


def test_small_pages_never_exceed_requested_bytes(capture):
    sink, operation, engine = capture
    sink.write("stdout", "abcdefghij\n")
    sink.finish()
    cursor, parts = None, []
    while True:
        response = page(engine, operation, "step_one", cursor, 3)
        parts.extend(item["text"] for item in response["items"])
        assert sum(len(item["text"].encode()) for item in response["items"]) <= 3
        cursor = response["nextCursor"]
        if not response["hasMore"]:
            break
    assert "".join(parts) == "abcdefghij\n"


def test_multiline_base64_and_url_encoded_known_values_are_redacted():
    import base64
    from urllib.parse import quote

    secret = "first-secret-line\nsecond-secret-line"
    text = (
        "first-secret-line and "
        + base64.b64encode(secret.encode()).decode()
        + " "
        + quote(secret, safe="")
    )
    result = redact(text, [secret])
    assert "first-secret-line" not in result
    assert base64.b64encode(secret.encode()).decode() not in result
    assert quote(secret, safe="") not in result


from .test_delivery import api as api


def test_api_logs_auth_scoping_pagination_and_legacy(api):
    from platform_backend.api.common.security import authenticated
    from platform_backend.modules.identity.permissions import Principal
    from platform_backend.modules.delivery.repository import jobs

    client, delivery, worker, _runner, app, _env = api
    response = client.post(app + "/builds", headers={"Idempotency-Key": "logs-build"})
    operation_id = response.json()["id"]
    assert worker.tick()
    operation = client.get(app + "/delivery/operations/" + operation_id).json()
    step = operation["steps"][0]
    assert step["stepId"] and step["log"]["available"]
    path = (
        app
        + "/delivery/operations/"
        + operation_id
        + "/steps/"
        + step["stepId"]
        + "/logs"
    )
    first = client.get(path, params=dict(limit=4))
    assert first.status_code == 200 and first.json()["hasMore"]
    cursor = first.json()["nextCursor"]
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from fastapi.responses import JSONResponse
    from platform_backend.api.deployments.routers import create_router

    scoped = FastAPI()
    scoped.include_router(create_router(delivery))
    scoped.dependency_overrides[authenticated] = lambda: Principal(
        "unprivileged", False
    )
    scoped.add_exception_handler(
        DomainError,
        lambda request, exc: JSONResponse(status_code=403, content={"error": "denied"}),
    )
    with TestClient(scoped) as denied:
        for params in ({}, dict(cursor=cursor)):
            assert denied.get(path, params=params).status_code == 403
    assert (
        client.get(
            path.replace(app, "/api/v1/applications/other"), params=dict(cursor=cursor)
        ).status_code
        == 404
    )
    with delivery.repository.transaction(write=True) as records:
        record = records.one(jobs, operation_id)
        record["steps"] = [dict(name="old", status="failed")]
        records.save(jobs, operation_id, record)
    legacy = client.get(path.replace(step["stepId"], "0"))
    assert (
        legacy.status_code == 200
        and legacy.json()["unavailableReason"] == "not_captured"
    )


def test_noisy_success_is_not_failed_by_diagnostics_cap(capture, tmp_path):
    sink, operation, engine = capture
    token = active_log.set(sink)
    try:
        output = run(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 2200000)"],
            tmp_path,
            dict(os.environ),
            "noisy tests",
        )
        assert len(output) == 2 * 1024 * 1024
        with pytest.raises(DomainError, match="result exceeds"):
            run(
                [sys.executable, "-c", "import sys; sys.stdout.write('x' * 2200000)"],
                tmp_path,
                dict(os.environ),
                "manifest",
                require_complete_output=True,
            )
    finally:
        active_log.reset(token)
    sink.finish()
    assert sink.truncated


def test_lease_loss_refuses_log_insert_atomically(capture):
    from platform_backend.infrastructure.execution import LeaseLost
    from sqlalchemy import select, func

    sink, operation, engine = capture
    sink.write("stdout", "pending log\n")

    def lost(connection=None):
        assert connection is not None
        raise LeaseLost("lost")

    sink.context.check = lost
    with pytest.raises(LeaseLost):
        sink.finish()
    with engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(logs)) == 0


def test_diagnostic_storage_failure_does_not_fail_workload(capture):
    from contextlib import contextmanager
    from sqlalchemy.exc import SQLAlchemyError

    sink, operation, engine = capture

    @contextmanager
    def unavailable(**kwargs):
        raise SQLAlchemyError("diagnostic store unavailable")
        yield

    sink.context.repository.transaction = unavailable
    sink.write("stdout", "output\n")
    sink.finish()
    assert sink.record["log"]["available"] is False
    assert sink.record["log"]["truncated"] is True


def test_timeout_kills_descendant_when_process_leader_already_exited(capture, tmp_path):
    import psutil
    import time

    sink, operation, engine = capture
    pid_file = tmp_path / "child.pid"
    script = (
        "import subprocess,sys; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)']); "
        + "open("
        + repr(str(pid_file))
        + ",'w').write(str(p.pid))"
    )
    with pytest.raises(DomainError, match="Build step failed"):
        run(
            [sys.executable, "-c", script],
            tmp_path,
            dict(os.environ),
            "orphan pipe",
            timeout=0.5,
        )
    child = int(pid_file.read_text())

    def gone():
        try:
            return psutil.Process(child).status() == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return True

    for _ in range(20):
        if gone():
            break
        time.sleep(0.05)
    assert gone()


def test_redaction_does_not_rewrite_its_own_markers():
    assert (
        redact("abc def", ["a", "b", "c", "d", "e", "f"])
        == "[redacted]" * 3 + " " + "[redacted]" * 3
    )


def test_ansi_cannot_hide_known_secret_or_private_key_markers(capture):
    sink, operation, engine = capture
    sink.write("stdout", "se\x1b[31mcret-value\x1b[0m\n", ["secret-value"])
    sink.write(
        "stdout",
        "-----BEGIN PRI\x1b[31mVATE KEY-----\nbody-private\n-----END PRIVATE KEY-----\n",
    )
    sink.finish()
    text = contents(operation, engine)
    assert "secret-value" not in text and "body-private" not in text


def test_paginated_fragments_have_unique_increasing_sequences(capture):
    sink, operation, engine = capture
    sink.write("stdout", "abcdefghij\nnext\n")
    sink.finish()
    cursor, parts, sequences = None, [], []
    while True:
        response = page(engine, operation, "step_one", cursor, 4)
        parts.extend(item["text"] for item in response["items"])
        sequences.extend(item["sequence"] for item in response["items"])
        if not response["hasMore"]:
            break
        cursor = response["nextCursor"]
    assert "".join(parts) == "abcdefghij\nnext\n"
    assert sequences == sorted(set(sequences))
