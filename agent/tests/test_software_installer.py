import base64
import gzip
import io
import sqlite3
import sys
import tarfile

import pytest
from fastapi.testclient import TestClient

from agent.src.app import create_app
from agent.src.infrastructure import software_installer as install
from agent.src.infrastructure.software_gate import shared_software_gate
from agent.src.infrastructure.storage import Receipts
from agent.src.modules.identity import VERSION, TokenState
from agent.src.settings import Settings
from agent.src.tasks.runtime import DataRuntime

TOKEN = "fixture-agent-token-for-software-tests"


def archive(files):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        for name, content in files:
            info = tarfile.TarInfo(name)
            if content is None:
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tar.addfile(info)
            else:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
    return stream.getvalue()


@pytest.mark.parametrize(
    "name,content",
    [
        ("agent/../escape.py", b"pass"),
        ("/agent/main.py", b"pass"),
        ("agent/helper.py", None),
        ("agent//helper.py", b"pass"),
        ("agent/helper.py", b"invalid Python"),
    ],
)
def test_archive_refuses_unsafe_members(tmp_path, name, content):
    with pytest.raises(install.Refusal):
        install.extract_agent(
            archive([("agent/main.py", b"pass"), (name, content)]), tmp_path / "source"
        )
    assert not (tmp_path / "escape.py").exists()


def test_archive_bounds_decompression(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "MAX_TREE", 1024)
    with pytest.raises(install.Refusal, match="ARCHIVE_TOO_LARGE"):
        install.extract_agent(gzip.compress(b"x" * 2048), tmp_path / "source")


def test_writer_gate_keeps_authenticated_readiness_live(tmp_path):
    with TestClient(
        create_app(tmp_path, TOKEN),
        client=("127.0.0.1", 50000),
        headers={"Authorization": "Bearer " + TOKEN},
    ) as client:
        with shared_software_gate(tmp_path) as admitted:
            assert admitted
            with pytest.raises(install.Refusal, match="HOST_WRITERS_ACTIVE"):
                with install.lock(tmp_path / install.GATE):
                    pytest.fail(
                        "The installer got the exclusive lock while a writer had a lease"
                    )
        with install.lock(tmp_path / install.GATE):
            assert client.get("/healthz").status_code == 200
            assert client.get("/v1/identity").status_code == 200
            limits = client.get("/v1/data/capabilities")
            assert install.GATE_FEATURE in limits.json()["features"]
            for method, path in (
                ("POST", "/v1/commands"),
                ("POST", "/v1/data/tasks"),
                ("POST", "/v1/lifecycle/credentials/commit"),
                ("POST", "/v1/configurations/apply"),
            ):
                assert client.request(method, path, json={}).status_code == 503
        assert client.post("/v1/commands", json={}).status_code == 422
        pending = tmp_path / install.PENDING_NAME
        install.durable_json(pending, {"operation": "fixture"})
        assert client.get("/v1/identity").status_code == 200
        assert client.post("/v1/data/tasks", json={}).status_code == 503
        pending.unlink()
        assert client.post("/v1/data/tasks", json={}).status_code == 422


class FixtureHost(install.InstalledAgent):
    def __init__(self, path):
        self.install = path / "install"
        self.state = path / "state"
        self.config = path / "config"
        for root in (self.install, self.state, self.config):
            root.mkdir(mode=0o700)
        self.source.mkdir(mode=0o700)
        (self.source / "main.py").write_text("print('original fixture')\n")
        self.protected_file = self.config / "agent.env"
        self.protected_file.write_text("unchanged fixture settings")
        self.protected_unit = self.config / "platform-agent.service"
        self.protected_unit.write_text("unchanged fixture unit")
        Receipts(self.state)
        self.identity = TokenState(self.state, TOKEN)
        self.identity.set_config_generation(7)
        data = DataRuntime(Settings.load(self.state, TOKEN))
        data.close()
        fence = self.state / "data-runtime" / "instances" / "synthetic" / "fence"
        fence.parent.mkdir(parents=True)
        fence.write_text("970001")
        self.actions = []
        self.current = ("active", 100, "unit-old")
        self.on_preflight = lambda: None
        self.on_start = lambda: None
        self.gated = True
        self.capabilities = [
            install.GATE_FEATURE,
            install.REGISTRY_FEATURE,
        ]

    def phase(self):
        return self.current

    def process(self, phase):
        assert phase == self.current
        install.require(phase[0] == "active", "AGENT_PROCESS_NOT_READY")
        return "127.0.0.1", TOKEN, {"agentEnvironmentHash": "fixed"}

    def recovery_credential(self, evidence, expectation):
        assert evidence["address"] == "127.0.0.1"
        assert evidence["environment"] == {"agentEnvironmentHash": "fixed"}
        assert expectation["tokenHash"] == install.sha(TOKEN.encode())
        return TOKEN

    def attest(self, address, token):
        assert address == "127.0.0.1" and token == TOKEN
        report = self.identity.public()
        if self.actions:
            report["bootId"] = self.current[2]
        return report, {
            "version": 1,
            "features": self.capabilities if self.gated else [],
        }

    def bound_host(self, expectation):
        install.require(
            expectation["hostId"] == "vps_fixture", "HOST_CONFIGURATION_MISMATCH"
        )

    def snapshot(self, expectation):
        return [
            install.snapshot_files((self.protected_file, self.protected_unit)),
            install.snapshot_databases(self.state, expectation),
            "unchanged synthetic routes and firewall",
        ]

    def preflight(self, candidate, version):
        assert version == VERSION and (candidate / "main.py").exists()
        self.on_preflight()

    def no_pending_restart(self):
        return None

    def control(self, action):
        self.actions.append(action)
        assert action in ("stop", "start")
        if action == "stop":
            self.current = ("inactive", 0, "")
        else:
            self.current = (
                "active",
                100 + len(self.actions),
                f"unit-{len(self.actions)}",
            )
            self.on_start()


def simulated_exchange(left, right):
    temporary = left.with_name(left.name + ".exchange")
    left.rename(temporary)
    right.rename(left)
    temporary.rename(right)


@pytest.fixture
def promotion(tmp_path, monkeypatch):
    if sys.platform != "linux":
        monkeypatch.setattr(install, "exchange", simulated_exchange)
    host = FixtureHost(tmp_path)
    operation = tmp_path / "operation"
    operation.mkdir(mode=0o700)
    content = archive([("agent/main.py", b"print('bundled version')\n")])
    install.write_private(operation / "archive.tgz", content)
    request = {
        **host.identity.public(),
        "hostId": "vps_fixture",
        "previousVersion": VERSION,
        "sourceSha256": install.sha(content),
        "tokenHash": install.sha(TOKEN.encode()),
    }
    recorded = []

    def mark(status, **details):
        recorded.append((status, details))

    return host, operation, request, recorded, mark


def test_promote_preserves_exact_protected_state_and_owned_prior_tree(promotion):
    host, operation, request, recorded, mark = promotion
    before = host.snapshot(request)
    original = install.source_tree(host.source)
    install.promote(host, operation, request, mark)
    assert host.actions == ["stop", "start"]
    assert before == host.snapshot(request)
    assert install.source_tree(operation / "agent") == original
    assert (host.source / "main.py").read_text() == "print('bundled version')\n"
    assert [phase for phase, _ in recorded] == [
        "staged",
        "stopping",
        "promoted",
        "starting",
        "succeeded",
    ]
    assert recorded[-1][1]["installed"]["bootId"] != request["bootId"]
    assert install.same_identity(recorded[-1][1]["installed"], request)


def test_source_upgrade_refuses_legacy_projects_before_stopping_agent(promotion):
    host, operation, request, recorded, mark = promotion
    path = host.state / "commands.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE projects(id TEXT PRIMARY KEY, manifest TEXT, digest TEXT)"
        )
        db.execute("INSERT INTO projects VALUES('old','owned.yaml','digest')")
    with pytest.raises(install.Refusal, match="LEGACY_PROJECTS_REQUIRE_MIGRATION"):
        install.promote(host, operation, request, mark)
    assert host.actions == []
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT id FROM projects").fetchall() == [("old",)]


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("hostId", "HOST_CONFIGURATION_MISMATCH"),
        ("identity", "OLD_AGENT_WRITER_GATE_UNAVAILABLE"),
        ("credentialGeneration", "OLD_AGENT_WRITER_GATE_UNAVAILABLE"),
        ("configGeneration", "OLD_AGENT_WRITER_GATE_UNAVAILABLE"),
        ("tokenHash", "ACTIVE_ENV_CREDENTIAL_MISMATCH"),
        ("sourceSha256", "ARCHIVE_HASH_MISMATCH"),
        ("source-drift", "PRE_SWITCH_COMPARE_FAILED"),
        ("config-drift", "PRE_SWITCH_COMPARE_FAILED"),
        ("unit-drift", "PRE_SWITCH_COMPARE_FAILED"),
        ("import-failed", "CANDIDATE_IMPORT_FAILED"),
        ("legacy", "OLD_AGENT_WRITER_GATE_UNAVAILABLE"),
        ("task", "NATIVE_WORK_ACTIVE"),
        ("command", "NATIVE_WORK_ACTIVE"),
    ],
)
def test_refusals_happen_before_service_stop(promotion, fault, reason):
    host, operation, request, recorded, mark = promotion
    if fault in request:
        request[fault] = "different"
    elif fault == "source-drift":
        host.on_preflight = lambda: (host.source / "main.py").write_text("other source")
    elif fault == "config-drift":
        host.on_preflight = lambda: host.protected_file.write_text("other environment")
    elif fault == "unit-drift":
        host.on_preflight = lambda: host.protected_unit.write_text("other unit")
    elif fault == "import-failed":

        def missing():
            raise install.Refusal("CANDIDATE_IMPORT_FAILED")

        host.on_preflight = missing
    elif fault == "legacy":
        host.gated = False
    elif fault == "task":
        with sqlite3.connect(host.state / "data-runtime/tasks.sqlite") as db:
            db.execute("INSERT INTO tasks VALUES ('fixture','test','running','{}')")
    elif fault == "command":
        with sqlite3.connect(host.state / "commands.sqlite3") as db:
            db.execute(
                "INSERT INTO commands(id,digest,status,created) VALUES('fixture','test','queued',1)"
            )
    with pytest.raises(install.Refusal, match=reason):
        install.promote(host, operation, request, mark)
    assert host.actions == []


def test_broken_candidate_rolls_back_only_its_source(promotion, monkeypatch):
    host, operation, request, recorded, mark = promotion
    native_wait = install.wait_ready
    before = host.snapshot(request)
    old = install.source_tree(host.source)

    def verify(*args, candidate, **kwargs):
        if candidate:
            raise install.Refusal("CANDIDATE_ATTESTATION_FAILED")
        return native_wait(*args, candidate=candidate, **kwargs)

    monkeypatch.setattr(install, "wait_ready", verify)
    install.promote(host, operation, request, mark)
    assert recorded[-1][0] == "rolled_back"
    assert host.actions == ["stop", "start", "stop", "start"]
    assert install.source_tree(host.source) == old
    assert before == host.snapshot(request)


@pytest.mark.parametrize("foreign", ["source", "runtime", "protected"])
def test_foreign_drift_refuses_autonomous_rollback(promotion, monkeypatch, foreign):
    host, operation, request, recorded, mark = promotion

    def verify(*args, **kwargs):
        if foreign == "source":
            (host.source / "main.py").write_text("foreign source")
        elif foreign == "runtime":
            host.current = ("active", 451, "foreign boot")
        else:
            host.protected_file.write_text("foreign protected state")
        raise install.Refusal("CANDIDATE_ATTESTATION_FAILED")

    monkeypatch.setattr(install, "wait_ready", verify)
    with pytest.raises(install.Refusal, match="ROLLBACK_.*DRIFT"):
        install.promote(host, operation, request, mark)
    assert host.actions == ["stop", "start"]
    assert recorded[-1][0] == "starting"


def test_readiness_rejects_missing_registry_capability_with_same_version(
    promotion, monkeypatch
):
    host, operation, request, recorded, mark = promotion
    host.capabilities.remove(install.REGISTRY_FEATURE)
    clock = iter(range(0, 100, 8))
    monkeypatch.setattr(install.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(install.time, "sleep", lambda _: None)
    install.promote(host, operation, request, mark)
    assert recorded[-1][0] == "rolled_back"


@pytest.mark.parametrize(
    "reply", ["identity-list", "version-missing", "features-null", "proc-race"]
)
def test_malformed_readiness_or_process_race_triggers_guarded_rollback(
    promotion, monkeypatch, reply
):
    host, operation, request, recorded, mark = promotion
    before = host.snapshot(request)
    original = install.source_tree(host.source)
    attest = host.attest
    process = host.process

    def check(address, token):
        identity, capabilities = attest(address, token)
        if host.actions == ["stop", "start"]:
            if reply == "identity-list":
                identity = []
            if reply == "version-missing":
                identity.pop("version")
            if reply == "features-null":
                capabilities["features"] = None
        return identity, capabilities

    def read_process(phase):
        if host.actions == ["stop", "start"] and reply == "proc-race" and waiting:
            raise KeyError("process exited while reading environ")
        return process(phase)

    waiting = False

    original_wait = install.wait_ready

    def wait(*args, **kwargs):
        nonlocal waiting
        waiting = True
        try:
            return original_wait(*args, **kwargs)
        finally:
            waiting = False

    clock = iter(range(0, 1000, 8))
    monkeypatch.setattr(install.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(install.time, "sleep", lambda _: None)
    monkeypatch.setattr(install, "wait_ready", wait)
    monkeypatch.setattr(host, "attest", check)
    monkeypatch.setattr(host, "process", read_process)
    install.promote(host, operation, request, mark)
    assert host.actions == ["stop", "start", "stop", "start"]
    assert recorded[-1][0] == "rolled_back"
    assert install.source_tree(host.source) == original
    assert host.snapshot(request) == before
    assert not install.has_pending_intent(host)


class SupervisorKilled(BaseException):
    """Unwind the fixture without running the ordinary recovery exception handler."""


def durable_fixture_operation(promotion):
    host, staged, request, _, _ = promotion
    directory = install.work_directory(host, "recovery-fixture", create=True)
    staged.rename(directory)
    install.durable_json(directory / "request.json", request)
    install.durable_json(
        directory / "receipt.json", {"status": "submitted", "jobId": directory.name}
    )
    return host, directory, request


@pytest.mark.parametrize(
    "cut", ["after-stop", "after-exchange", "after-candidate-start"]
)
def test_separate_recovery_restores_exact_original_after_interruption(
    promotion, monkeypatch, cut
):
    host, directory, request = durable_fixture_operation(promotion)
    original = install.source_tree(host.source)
    protected = host.snapshot(request)
    with monkeypatch.context() as patch:
        if cut == "after-stop":
            control = host.control

            def stop_then_kill(action):
                control(action)
                raise SupervisorKilled()

            patch.setattr(host, "control", stop_then_kill)
        elif cut == "after-exchange":
            exchange = install.exchange

            def exchange_then_kill(left, right):
                exchange(left, right)
                if left == host.source:
                    raise SupervisorKilled()

            patch.setattr(install, "exchange", exchange_then_kill)
        else:

            def kill_before_readiness(*args, **kwargs):
                raise SupervisorKilled()

            patch.setattr(install, "wait_ready", kill_before_readiness)

        with pytest.raises(SupervisorKilled):
            install.apply(host, directory.name)
    assert install.receipt(directory)["status"] in install.RECOVERY_PHASES
    assert install.has_pending_intent(host)
    assert TOKEN not in (directory / "recovery.json").read_text()
    with shared_software_gate(host.state) as admitted:
        assert not admitted
    result = install.recover(host, directory.name)
    assert result["status"] == "rolled_back"
    assert result["installed"]["bootId"] != request["bootId"]
    assert install.source_tree(host.source) == original
    assert host.snapshot(request) == protected
    assert host.actions == (
        ["stop", "start", "stop", "start"]
        if cut == "after-candidate-start"
        else ["stop", "start"]
    )
    with shared_software_gate(host.state) as admitted:
        assert admitted
    assert install.recover(host, directory.name) == result


@pytest.mark.parametrize(
    "drift,reason",
    [
        ("source", "ROLLBACK_SOURCE_DRIFT"),
        ("runtime", "ROLLBACK_RUNTIME_DRIFT"),
        ("protected", "ROLLBACK_PROTECTED_STATE_DRIFT"),
        ("intent", "RECOVERY_INTENT_DRIFT"),
    ],
)
def test_separate_recovery_refuses_foreign_drift_without_mutation(
    promotion, monkeypatch, drift, reason
):
    host, directory, _ = durable_fixture_operation(promotion)
    exchange = install.exchange

    def interrupt(left, right):
        exchange(left, right)
        if left == host.source:
            raise SupervisorKilled()

    with monkeypatch.context() as patch:
        patch.setattr(install, "exchange", interrupt)
        with pytest.raises(SupervisorKilled):
            install.apply(host, directory.name)
    if drift == "source":
        (host.source / "main.py").write_text("foreign source")
    elif drift == "runtime":
        host.current = ("active", 451, "foreign boot")
    elif drift == "protected":
        host.protected_file.write_text("foreign setting")
    elif drift == "intent":
        install.durable_json(
            host.state / install.PENDING_NAME, {"operation": "another"}
        )
    assert install.recover(host, directory.name)["error"] == reason
    assert host.actions == ["stop"]
    assert (
        install.has_pending_intent(host)
        and install.receipt(directory)["status"] == "needs_attention"
    )


def test_recovery_rechecks_owned_source_before_retry_after_unit_start_limit(
    promotion, monkeypatch
):
    host, directory, _ = durable_fixture_operation(promotion)
    control = host.control

    def interrupt(action):
        control(action)
        raise SupervisorKilled()

    with monkeypatch.context() as patch:
        patch.setattr(host, "control", interrupt)
        with pytest.raises(SupervisorKilled):
            install.apply(host, directory.name)
    attempts = []

    def start(action):
        attempts.append(action)
        if len(attempts) == 1:
            raise install.Refusal("LOCAL_SUPERVISOR_COMMAND_FAILED")
        control(action)

    monkeypatch.setattr(host, "control", start)
    monkeypatch.setattr(host, "start_limit_hit", lambda: True)
    monkeypatch.setattr(install.time, "sleep", lambda _: None)
    assert install.recover(host, directory.name)["status"] == "rolled_back"
    assert attempts == ["start", "start"]
    assert host.actions == ["stop", "start"]


@pytest.mark.parametrize(
    ("terminal", "drift", "error"),
    [
        ("succeeded", None, None),
        ("rolled_back", None, None),
        ("refused", None, None),
        ("succeeded", "phase", "RECOVERY_FINAL_RUNTIME_DRIFT"),
        ("rolled_back", "phase", "RECOVERY_FINAL_RUNTIME_DRIFT"),
        ("refused", "phase", "RECOVERY_FINAL_RUNTIME_DRIFT"),
        ("succeeded", "boot", "RECOVERY_FINAL_ATTESTATION_DRIFT"),
        ("refused", "boot", "RECOVERY_FINAL_ATTESTATION_DRIFT"),
        ("succeeded", "environment", "RECOVERY_FINAL_ENV_DRIFT"),
        ("succeeded", "capability", "RECOVERY_FINAL_ATTESTATION_DRIFT"),
    ],
)
def test_terminal_recovery_checks_exact_runtime_before_disarming(
    promotion, monkeypatch, terminal, drift, error
):
    host, directory, _ = durable_fixture_operation(promotion)
    with monkeypatch.context() as patch:
        if terminal == "refused":

            def refuse_stop(*args, **kwargs):
                raise install.Refusal("SYNTHETIC_STOP_REFUSAL")

            patch.setattr(host, "control", refuse_stop)
        if terminal == "rolled_back":
            wait_ready = install.wait_ready

            def refuse_candidate(*args, candidate, **kwargs):
                if candidate:
                    raise install.Refusal("SYNTHETIC_ATTESTATION_REFUSAL")
                return wait_ready(*args, candidate=False, **kwargs)

            patch.setattr(install, "wait_ready", refuse_candidate)

        def terminate_before_gate_clear(*args):
            raise SupervisorKilled()

        patch.setattr(install, "finalize_terminal", terminate_before_gate_clear)
        with pytest.raises(SupervisorKilled):
            install.apply(host, directory.name)
    assert install.receipt(directory)["status"] == terminal
    assert install.has_pending_intent(host)

    if drift == "phase":
        state, pid, _ = host.current
        host.current = (state, pid + 1, "foreign-invocation")
    if drift == "environment":
        monkeypatch.setattr(
            host, "process", lambda _: ("127.0.0.1", TOKEN, {"changed": True})
        )
    if drift in ("boot", "capability"):
        attest = host.attest

        def drifted_attest(*args):
            identity, capabilities = attest(*args)
            if drift == "boot":
                identity["bootId"] = "foreign-boot"
            else:
                capabilities["features"] = []
            return identity, capabilities

        monkeypatch.setattr(host, "attest", drifted_attest)
    actions = host.actions.copy()
    result = install.recover(host, directory.name)
    assert host.actions == actions
    if error is None:
        assert result["status"] == terminal and not install.has_pending_intent(host)
    else:
        assert result["status"] == "needs_attention" and result["error"] == error
        assert install.has_pending_intent(host)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("OnFailure", "unrelated.service"),
        ("OnSuccess", "unrelated.service"),
        ("FailureAction", "reboot"),
        ("SuccessAction", "exit"),
        ("StartLimitAction", "poweroff"),
        ("JobTimeoutAction", "reboot-force"),
        ("StateDirectory", "fixture-directory"),
        ("CacheDirectory", "fixture-directory"),
        ("LogsDirectory", "fixture-directory"),
        ("ConfigurationDirectory", "fixture-directory"),
    ],
)
def test_unit_rejects_lifecycle_propagation_and_manager_actions(
    promotion, monkeypatch, field, value
):
    host, _, _, _, _ = promotion
    fields = dict.fromkeys(install.SERVICE_FIELDS, "")
    fields.update(
        Id=install.UNIT,
        FragmentPath=str(host.unit_path),
        KillMode="control-group",
        DynamicUser="no",
        NeedDaemonReload="no",
        Type="simple",
        FailureAction="none",
        SuccessAction="none",
        StartLimitAction="none",
        JobTimeoutAction="none",
        EnvironmentFiles=f"{host.config / 'agent.env'} (ignore_errors=no)",
        ExecStart=f"path={host.python} ; argv[]={host.python} {host.source / 'main.py'} ; ",
    )
    monkeypatch.setattr(install, "properties", lambda *_: fields.copy())
    assert host.unit()["Id"] == install.UNIT
    fields[field] = value
    with pytest.raises(install.Refusal, match="UNSUPPORTED_AGENT_UNIT"):
        host.unit()


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (b'{"type":"a(sasbttttuii)","data":[]}\n', None),
        (
            b'{"type":"a(sasbttttuii)","data":[["/bin/true"]]}\n',
            "UNSUPPORTED_AGENT_UNIT",
        ),
        (b'{"type":"as","data":[]}\n', "SYSTEMD_PROPERTIES_UNAVAILABLE"),
        (b'{"type":"a(sasbttttuii)","data":null}\n', "SYSTEMD_PROPERTIES_UNAVAILABLE"),
        (
            b'{"type":"a(sasbttttuii)","data":[]}\nnull\n',
            "SYSTEMD_PROPERTIES_UNAVAILABLE",
        ),
        (b"not JSON", "SYSTEMD_PROPERTIES_UNAVAILABLE"),
        (None, "SYSTEMD_PROPERTIES_UNAVAILABLE"),
    ],
)
def test_omitted_exec_hook_requires_exact_empty_dbus_array(monkeypatch, reply, error):
    probes = []

    def run(arguments, **kwargs):
        probes.append(arguments)
        if arguments[0] == "systemctl":
            return b"Id=platform-agent.service\n"
        if reply is None:
            raise install.Refusal("LOCAL_SUPERVISOR_COMMAND_FAILED")
        return reply

    monkeypatch.setattr(install, "run", run)
    if error is None:
        assert install.properties(install.UNIT, ("Id", "ExecStartPre")) == {
            "Id": install.UNIT,
            "ExecStartPre": "",
        }
    else:
        with pytest.raises(install.Refusal, match=error):
            install.properties(install.UNIT, ("Id", "ExecStartPre"))
    assert probes[1] == [
        "busctl",
        "--system",
        "--json=short",
        "get-property",
        "org.freedesktop.systemd1",
        "/org/freedesktop/systemd1/unit/platform_2dagent_2eservice",
        "org.freedesktop.systemd1.Service",
        "ExecStartPre",
    ]


@pytest.mark.parametrize(
    ("unit", "field"),
    [
        ("other.service", "ExecStartPre"),
        (install.UNIT, "OnFailure"),
    ],
)
def test_other_missing_properties_are_never_inferred(monkeypatch, unit, field):
    def run(arguments, **kwargs):
        assert arguments[0] == "systemctl"
        return b""

    monkeypatch.setattr(install, "run", run)
    with pytest.raises(install.Refusal, match="SYSTEMD_PROPERTIES_UNAVAILABLE"):
        install.properties(unit, (field,))


def test_only_agent_unit_is_stopped_and_started(monkeypatch, tmp_path):
    calls = []

    def spy(command, **kwargs):
        calls.append(command)
        return b""

    monkeypatch.setattr(install, "run", spy)
    host = FixtureHost(tmp_path)
    install.InstalledAgent.control(host, "stop")
    install.InstalledAgent.control(host, "start")
    assert calls == [
        [
            "systemctl",
            "--job-mode=ignore-dependencies",
            "stop",
            "platform-agent.service",
        ],
        [
            "systemctl",
            "--job-mode=ignore-dependencies",
            "start",
            "platform-agent.service",
        ],
    ]


def test_ambiguous_submission_cannot_start_another_supervisor(tmp_path, monkeypatch):
    host = FixtureHost(tmp_path)
    program = "print('trusted synthetic supervisor')"
    content = archive([("agent/main.py", b"pass")])
    expectation = {
        **host.identity.public(),
        "hostId": "vps_fixture",
        "previousVersion": VERSION,
        "sourceSha256": install.sha(content),
        "tokenHash": install.sha(TOKEN.encode()),
        "archive": base64.b64encode(content).decode(),
        "program": program,
    }
    started = []

    def lost_reply(arguments, **kwargs):
        started.append(arguments)
        raise install.Refusal("LOCAL_SUPERVISOR_COMMAND_FAILED")

    monkeypatch.setattr(install, "run", lost_reply)
    initial = install.submit(host, "original-operation", expectation)
    assert initial["status"] == "submitted"
    assert install.submit(host, "original-operation", expectation) == initial
    with pytest.raises(install.Refusal, match="PRIOR_SOFTWARE_OUTCOME_UNKNOWN"):
        install.submit(host, "different-operation", expectation)
    assert len(started) == 1
    assert started[0][0] == "systemd-run"
    assert any(
        value.startswith("--property=ExecStopPost=")
        and value.endswith(" recover original-operation")
        for value in started[0]
    )
    assert TOKEN not in str(
        install.read_private(
            install.work_directory(host, "original-operation") / "request.json"
        )
    )


def test_local_probe_stdout_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "MAX_TREE", 1024)
    program = "import sys; sys.stdout.buffer.write(b'x' * 2048)"
    with pytest.raises(install.Refusal, match="LOCAL_PROBE_OUTPUT_TOO_LARGE"):
        install.run([sys.executable, "-c", program])


def test_firewall_proof_without_nft_compares_both_families(monkeypatch, tmp_path):
    monkeypatch.setattr(install, "COMMAND_PATH", str(tmp_path))
    output = dict.fromkeys(
        ("iptables-save", "ip6tables-save"),
        b"# Generated by iptables-save on Monday\n*filter\n:INPUT ACCEPT [1:2]\n"
        b"-A INPUT -j DROP\nCOMMIT\n# Completed on Monday\n",
    )
    monkeypatch.setattr(install, "run", lambda argv: output[argv[0]])
    baseline = install.firewall_snapshot()
    assert baseline["nftAbsent"] is True
    for name in output:
        line = output[name].replace(b"Monday", b"Tuesday").replace(b"1:2", b"4:60")
        output[name] = line
        assert install.firewall_snapshot() == baseline
        output[name] = line.replace(b"DROP", b"ACCEPT")
        assert install.firewall_snapshot() != baseline
        output[name] = line
    (tmp_path / "nft").touch()
    output["nft"] = b'{"nftables":[]}'
    assert install.firewall_snapshot() == {"nftables": []}


@pytest.mark.parametrize("broken", ["nft", "iptables-save", "ip6tables-save"])
def test_firewall_proof_never_downgrades_on_probe_error(monkeypatch, tmp_path, broken):
    monkeypatch.setattr(install, "COMMAND_PATH", str(tmp_path))
    if broken == "nft":
        (tmp_path / "nft").symlink_to(tmp_path / "missing")
    calls = []

    def fail(argv):
        calls.append(argv[0])
        if argv[0] == broken:
            raise install.Refusal("LOCAL_SUPERVISOR_COMMAND_FAILED")
        return b""

    monkeypatch.setattr(install, "run", fail)
    with pytest.raises(install.Refusal, match="LOCAL_SUPERVISOR_COMMAND_FAILED"):
        install.firewall_snapshot()
    assert calls[-1] == broken
