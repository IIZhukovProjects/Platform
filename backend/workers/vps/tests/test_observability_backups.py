import hashlib
import json
from types import SimpleNamespace

import pytest

from platform_backend.common.errors import DomainError
from platform_vps_worker import observability_backups as worker

ZONE = "obs_" + "a" * 32
HOST = "vps_" + "b" * 32
BACKUP_HOST = "vps_" + "c" * 32
LIMITS = {"metrics": 512, "logs": 384, "traces": 128}
ARCHIVE = b"synthetic journal export"


@pytest.fixture
def worker_lane(monkeypatch, tmp_path, request):
    state = SimpleNamespace(
        calls=[],
        chunks={},
        receipts={},
        applied=LIMITS,
        native=LIMITS,
        offline=True,
        capabilities=[worker.JOURNAL_OUTBOX, worker.JOURNAL_AGE, worker.SPLIT_JOURNAL],
    )
    store = SimpleNamespace(
        config=SimpleNamespace(),
        state_dir=tmp_path,
        get_job=lambda _: {"status": "succeeded"},
    )
    from cryptography.fernet import Fernet
    from platform_backend.modules.vps.repository import Store
    database = Store("sqlite:///" + str(tmp_path / "admission.db"), Fernet.generate_key(), tmp_path)
    store.engine = database.engine
    request.addfinalizer(database.engine.dispose)
    host = {"id": HOST, "mesh_ip": "10.77.0.5"}
    record = {
        "zone_id": ZONE,
        "site": "recovery",
        "host_id": HOST,
        "mesh_ip": host["mesh_ip"],
        "generation": 2,
        "job_id": "site-job",
    }
    repo = SimpleNamespace(
        applied_result=lambda *_: {"signalLimitsMiB": state.applied}
        if state.applied is not None
        else {},
        signing_key=lambda _: "11" * 32,
    )
    monkeypatch.setattr(worker, "ZoneRepository", lambda _: repo)
    monkeypatch.setattr(
        worker,
        "JournalBackups",
        lambda _: SimpleNamespace(
            site=lambda *_: (None, record),
            backup_job=lambda _, ident: {
                "status": "succeeded",
                "result": json.dumps(state.receipts[ident]),
            },
        ),
    )
    monkeypatch.setattr(worker, "require_journal_maintenance", lambda *_: None)
    monkeypatch.setattr(
        worker,
        "active_host",
        lambda _, ident: (host if ident == HOST else {"id": ident}, None),
    )

    class Agents:
        def client(self, host_id):
            assert host_id == HOST

            def request(method, path):
                assert (method, path) == ("GET", "/v1/data/capabilities")
                state.calls.append(("capabilities",))
                return {"version": 1, "features": state.capabilities}

            return SimpleNamespace(request=request, close=lambda: None)

        def call(self, node, action, payload, context, step, *, feature=None):
            assert node.vpsId == HOST and context.job["generation"] == 2
            state.calls.append((action, payload, feature))
            if action.startswith("snapshot-"):
                return {
                    "size": len(ARCHIVE),
                    "sha256": hashlib.sha256(ARCHIVE).hexdigest(),
                    "signalLimitsMiB": state.native,
                }
            if action == "journal-status":
                return {"signalLimitsMiB": state.native, "offline": state.offline}
            return {"receiptsAdded": 2}

        def export(self, node, ident):
            state.calls.append(("export",))
            yield ARCHIVE

        def upload(self, target, ident, index, block, restore=False):
            state.calls.append(("upload", restore))
            if restore:
                assert block == ARCHIVE
            else:
                state.chunks.setdefault(ident, {})[index] = block

        def publish(self, target, ident, chunks, restore=False):
            state.calls.append(("publish", restore))

        def read(self, source, artifact, index):
            state.calls.append(("read",))
            return state.chunks[artifact][index]

    monkeypatch.setattr(worker, "AgentTasks", lambda _: Agents())

    def run(kind="backup", **params):
        body = {
            "zoneId": ZONE,
            "site": "recovery",
            "target": {"vpsId": BACKUP_HOST},
            **params,
        }
        return worker.run_journal_job(
            store,
            {
                "id": kind if params.get("scope") != "history" else kind + "-history",
                "kind": "observability.journal-" + kind,
                "host_id": HOST,
                "fence": 1,
                "input": json.dumps(body),
            },
        )

    return state, run


def test_split_backup_and_offline_restore_round_trip(worker_lane):
    state, run = worker_lane
    result = state.receipts["split"] = run()
    assert result["journalFormat"] == 4 and result["signalLimitsMiB"] == LIMITS
    snapshot = state.calls[1]
    assert snapshot[0] == "snapshot-journal" and worker.SPLIT_JOURNAL in snapshot[-1]
    state.calls.clear()
    assert run("restore", backupId="split") == {"receiptsAdded": 2}
    assert state.calls[:4] == [
        ("capabilities",),
        ("journal-status", {}, worker.SPLIT_JOURNAL),
        ("read",),
        ("upload", True),
    ]
    restore = next(call for call in state.calls if call[0] == "restore-journal")
    assert (
        restore[1] == {"snapshotId": "oj_restore_1"}
        and worker.SPLIT_JOURNAL in restore[-1]
    )


@pytest.mark.parametrize(
    "failure",
    [
        "live",
        "wrong-native",
        "legacy-target",
        "wrong-archive",
        "old-agent",
        "legacy-archive",
    ],
)
def test_split_restore_rejects_before_copying_or_uploading(worker_lane, failure):
    state, run = worker_lane
    state.receipts["split"] = run()
    state.calls.clear()
    if failure == "live":
        state.offline = False
    elif failure == "wrong-native":
        state.native = {**LIMITS, "logs": 256}
    elif failure == "legacy-target":
        state.applied = None
    elif failure == "wrong-archive":
        state.receipts["split"]["signalLimitsMiB"] = {**LIMITS, "metrics": 1024}
    elif failure == "old-agent":
        state.capabilities.remove(worker.SPLIT_JOURNAL)
    else:
        state.receipts["split"].pop("signalLimitsMiB")
        state.receipts["split"]["journalFormat"] = 3
    with pytest.raises(DomainError):
        run("restore", backupId="split")
    assert {call[0] for call in state.calls} <= {"capabilities", "journal-status"}


def test_split_backup_rejects_old_agent_and_profile_drift_before_export(worker_lane):
    state, run = worker_lane
    state.capabilities.remove(worker.SPLIT_JOURNAL)
    with pytest.raises(DomainError, match="preserve the signal journal"):
        run()
    assert state.calls == [("capabilities",)]
    state.capabilities.append(worker.SPLIT_JOURNAL)
    state.native = None
    with pytest.raises(DomainError, match="differs from the applied deployment"):
        run()
    assert not any(call[0] in ("export", "upload") for call in state.calls)


def test_desired_split_policy_cannot_replace_applied_evidence(worker_lane, tmp_path):
    state, run = worker_lane
    state.applied = None
    path = tmp_path / f"observability-journal-{ZONE}-recovery-{HOST}.json"
    path.write_text(
        json.dumps(
            {"zoneId": ZONE, "site": "recovery", "vpsId": HOST, "limitsMiB": LIMITS}
        )
    )
    path.chmod(0o600)
    with pytest.raises(DomainError, match="does not match the applied deployment"):
        run()
    assert not state.calls


def test_legacy_and_history_keep_old_archive_contract(worker_lane):
    state, run = worker_lane
    state.applied = state.native = None
    state.capabilities.remove(worker.SPLIT_JOURNAL)
    legacy = state.receipts["legacy"] = run()
    assert legacy["journalFormat"] == 3 and "signalLimitsMiB" not in legacy
    state.calls.clear()
    run("restore", backupId="legacy")
    assert not any(call[0] == "journal-status" for call in state.calls)
    assert next(call for call in state.calls if call[0] == "restore-journal")[1] == {
        "snapshotId": "oj_restore_1"
    }
    state.applied = state.native = LIMITS
    state.capabilities.append(worker.SPLIT_JOURNAL)
    history = state.receipts["history"] = run(scope="history")
    assert "journalFormat" not in history and "signalLimitsMiB" not in history
    state.calls.clear()
    run("restore", backupId="history", replaceHistory=True)
    restore = next(call for call in state.calls if call[0] == "restore-history")
    assert (
        worker.SPLIT_JOURNAL in restore[-1]
        and restore[1]["capturedAt"] == history["snapshotStartedAt"]
    )


def test_split_archive_bound_includes_legacy_and_all_three_lanes():
    legacy = worker.archive_limit("journal", None)
    assert (
        worker.archive_limit("journal", LIMITS) - legacy
        == (sum(LIMITS.values()) + 32) * worker.MIB
    )
    assert worker.archive_limit("history", LIMITS) == worker.archive_limit(
        "history", None
    )
