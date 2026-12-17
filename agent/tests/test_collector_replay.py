import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.src.tasks.observability import collector_replay as replay

IDENTITY = "a" * 64
IMAGE = "sha256:" + "b" * 64


@pytest.fixture(autouse=True)
def source_images(monkeypatch):
    monkeypatch.setattr(
        "agent.src.tasks.observability.images.describe",
        lambda runtime, root, **kwargs: {
            "services": {
                name: IMAGE
                for name in json.loads((root / "compose.json").read_text())["services"]
            }
        },
    )


@pytest.fixture(autouse=True)
def process_validation(monkeypatch):
    monkeypatch.setattr(
        replay,
        "validate_processes",
        lambda runtime, root, state, ids, **kwargs: [
            {
                "State": {
                    "Status": "running" if runtime.running else "created",
                    "Running": runtime.running,
                }
            }
            for _ in state["selection"]
        ],
    )


class Runtime:
    def __init__(self, path):
        self.root = path
        self.running = True
        self.commands = []

    def compose(self, root, *args):
        self.instance = root
        self.commands.append(args)
        if args[0] == "stop":
            self.running = False
        if args[0] == "create":
            self.running = False
        if args[0] == "up":
            self.running = True
        return (
            IDENTITY.encode()
            if args[0] == "ps" and (self.running or "--all" in args)
            else b""
        )

    def run(self, args):
        if args[:2] == ["docker", "start"]:
            self.running = True
            return IDENTITY.encode()
        if args[0:2] == ["docker", "ps"]:
            if not self.running and "-aq" not in args:
                return b""
            return " ".join(row["Id"] for row in self.container_rows()).encode()
        if args[:2] == ["docker", "inspect"] and "--format" not in args:
            return json.dumps(
                [row for row in self.container_rows() if row["Id"] in args[2:]]
            ).encode()
        return (IDENTITY + " 2026-12-17T01:02:03Z 0\n").encode()

    def container_rows(self):
        import hashlib

        services = json.loads((self.instance / "compose.json").read_text())["services"]
        return [
            {
                "Id": IDENTITY
                if index == 0
                else hashlib.sha256(name.encode()).hexdigest(),
                "Image": IMAGE,
                "State": {
                    "Running": self.running,
                    "Restarting": False,
                    "Status": "running" if self.running else "exited",
                },
                "Config": {
                    "Labels": {
                        "com.docker.compose.project": "pd-" + self.instance.name,
                        "com.docker.compose.service": name,
                        "com.docker.compose.project.config_files": str(
                            self.instance / "compose.json"
                        ),
                    }
                },
            }
            for index, name in enumerate(sorted(services))
        ]

    def write(self, path, text):
        path.write_text(text)

    def export_info(self, path, identity):
        import hashlib

        return {
            "snapshotId": identity,
            "size": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }


def collector(path):
    root = path / "source"
    root.mkdir()
    (root / "compose.json").write_text(
        json.dumps(
            {
                "services": {
                    "metrics": {
                        "image": replay.OTEL,
                        "volumes": [
                            "./collector.json:/config:ro",
                            "./volume-metrics:/queue",
                            "/:/hostfs:ro",
                        ],
                    }
                }
            }
        )
    )
    (root / "collector.json").write_text(
        json.dumps(
            {
                "receivers": {"hostmetrics": {}},
                "processors": {"batch": {}},
                "exporters": {
                    "otlphttp": {"sending_queue": {"storage": "file_storage"}}
                },
                "service": {
                    "pipelines": {
                        "metrics": {
                            "receivers": ["hostmetrics"],
                            "processors": ["batch"],
                            "exporters": ["otlphttp"],
                        }
                    }
                },
            }
        )
    )
    (root / "volume-metrics").mkdir()
    (root / "volume-metrics" / "queue.db").write_bytes(b"accepted telemetry fixture")
    return root


def test_prepare_retains_original_before_replay_and_zero_queue_proof_stops_source(
    tmp_path, monkeypatch
):
    root, runtime = collector(tmp_path), Runtime(tmp_path)
    original = (root / "collector.json").read_text()
    receipt = replay.prepare(
        runtime,
        root,
        "prepare-observability-retirement",
        {
            "snapshotId": "original",
            "expectedImages": {
                name: IMAGE
                for name in json.loads((root / "compose.json").read_text())["services"]
            },
        },
    )
    assert receipt["prepared"] and (tmp_path / "exports" / "original.tar.gz").exists()
    assert not runtime.running and not any(args[0] == "up" for args in runtime.commands)
    config = json.loads((root / "collector.json").read_text())
    assert config["receivers"] == {"nop/drain": {}}
    assert (
        json.loads((root / "collector-retirement-original.json").read_text())[
            "collector.json"
        ]
        == original
    )
    assert replay.start(runtime, root, "start-observability-retirement", {})[
        "replaying"
    ]
    monkeypatch.setattr(
        replay,
        "scrape",
        lambda _: [
            (
                "otelcol_exporter_queue_size",
                {"exporter": "otlphttp", "data_type": "metrics"},
                0.0,
            )
        ],
    )
    monkeypatch.setattr(replay, "diagnostics", lambda *args: None)
    assert replay.proof(runtime, root, "prove-observability-retirement", {})["drained"]
    assert not runtime.running
    assert (
        root / "volume-metrics" / "queue.db"
    ).read_bytes() == b"accepted telemetry fixture"


def test_nonzero_queue_and_failed_export_cannot_certify_retirement(
    tmp_path, monkeypatch
):
    root, runtime = collector(tmp_path), Runtime(tmp_path)
    replay.prepare(
        runtime,
        root,
        "prepare-observability-retirement",
        {
            "snapshotId": "original",
            "expectedImages": {
                name: IMAGE
                for name in json.loads((root / "compose.json").read_text())["services"]
            },
        },
    )
    replay.start(runtime, root, "start-observability-retirement", {})
    queue = (
        "otelcol_exporter_queue_size",
        {"exporter": "otlphttp", "data_type": "metrics"},
        1.0,
    )
    monkeypatch.setattr(replay, "scrape", lambda _: [queue])
    assert (
        replay.proof(runtime, root, "prove-observability-retirement", {})["drained"]
        is False
    )
    monkeypatch.setattr(
        replay,
        "scrape",
        lambda _: [
            (queue[0], queue[1], 0.0),
            ("otelcol_exporter_send_failed_metric_points_total", {}, 1.0),
        ],
    )
    with pytest.raises(ValueError, match="failed exports"):
        replay.proof(runtime, root, "prove-observability-retirement", {})
    assert runtime.running and (tmp_path / "exports" / "original.tar.gz").exists()


def test_replay_diagnostics_refuse_rotated_or_warning_history(tmp_path):
    folder = tmp_path / IDENTITY
    folder.mkdir()
    path = folder / (IDENTITY + "-json.log")
    path.write_text(
        json.dumps({"log": 'level=warn msg="may have dropped data"'}) + "\n"
    )
    runtime = SimpleNamespace(
        run=lambda args: b"json-file\n"
        if "LogConfig" in args[3]
        else str(path).encode()
    )
    with pytest.raises(ValueError, match="unresolved WAL"):
        replay.diagnostics(runtime, [IDENTITY])
    path.write_text(json.dumps({"log": "healthy"}) + "\n")
    replay.diagnostics(runtime, [IDENTITY])
    Path(str(path) + ".1").touch()
    with pytest.raises(ValueError, match="rotation"):
        replay.diagnostics(runtime, [IDENTITY])


def test_alloy_parser_retains_writer_component_ids_and_no_sources():
    text = 'logging { level = "warn" }\nloki.source.docker "x" { forward_to = [] }\nloki.write "p_x" { wal { enabled = true max_segment_age = "24h" } endpoint { url = "http://gateway/" max_backoff_retries = 0 } }'
    assert [name for name, _ in replay.top_blocks(text)] == [
        "logging",
        'loki.source.docker "x"',
        'loki.write "p_x"',
    ]


def encoded_marker(segment):
    import struct
    import zlib

    value = b"01" + struct.pack(">Q", segment)
    return value + struct.pack(">I", zlib.crc32(value))


def test_alloy_marker_requires_crossed_frozen_tail_not_only_checkpoint(
    tmp_path, monkeypatch
):
    root = tmp_path / "source"
    root.mkdir()
    writer = "loki.write.p_x"
    wal = root / "volume-logs" / writer / "wal"
    (wal / "remote").mkdir(parents=True)
    (wal / "00000000").write_bytes(b"accepted WAL fixture")
    (wal / "remote" / "segment_marker").write_bytes(encoded_marker(0))
    (root / "compose.json").write_text(
        json.dumps({"services": {"logs": {"image": replay.ALLOY}}})
    )
    (root / "logs.alloy").write_text(
        'logging { level = "warn" }\nloki.source.docker "x" { forward_to = [] }\nloki.write "p_x" { wal { enabled = true max_segment_age = "24h" } endpoint { url = "http://gateway/" max_backoff_retries = 0 } }'
    )
    runtime = Runtime(tmp_path)
    replay.prepare(
        runtime,
        root,
        "prepare-observability-retirement",
        {
            "snapshotId": "original",
            "expectedImages": {
                name: IMAGE
                for name in json.loads((root / "compose.json").read_text())["services"]
            },
        },
    )
    body = (root / "logs.alloy").read_text()
    assert "loki.source" not in body and "876000h" in body and 'level = "debug"' in body
    assert not (wal / "remote" / "segment_marker").exists()
    replay.start(runtime, root, "start-observability-retirement", {})
    (wal / "remote" / "segment_marker").write_bytes(encoded_marker(0))
    monkeypatch.setattr(
        replay,
        "scrape",
        lambda _: [
            ("loki_write_wal_watcher_current_segment", {"component_id": writer}, 0.0)
        ],
    )
    assert (
        replay.proof(runtime, root, "prove-observability-retirement", {})["drained"]
        is False
    )
    monkeypatch.setattr(
        replay,
        "scrape",
        lambda _: [
            ("loki_write_wal_watcher_current_segment", {"component_id": writer}, 1.0)
        ],
    )
    monkeypatch.setattr(replay, "diagnostics", lambda *args: None)
    assert replay.proof(runtime, root, "prove-observability-retirement", {})["drained"]
    assert (tmp_path / "exports" / "original.tar.gz").exists()


def test_corrupt_marker_or_changed_replay_configuration_is_not_a_proof(
    tmp_path, monkeypatch
):
    root, runtime = collector(tmp_path), Runtime(tmp_path)
    replay.prepare(
        runtime,
        root,
        "prepare-observability-retirement",
        {
            "snapshotId": "original",
            "expectedImages": {
                name: IMAGE
                for name in json.loads((root / "compose.json").read_text())["services"]
            },
        },
    )
    replay.start(runtime, root, "start-observability-retirement", {})
    (root / "collector.json").write_text("{}")
    with pytest.raises(ValueError, match="configuration changed"):
        replay.proof(runtime, root, "prove-observability-retirement", {})
    wal = root / "volume-logs" / "loki.write.x" / "wal" / "remote"
    wal.mkdir(parents=True)
    (wal / "segment_marker").write_bytes(b"01" + b"\x00" * 12)
    with pytest.raises(ValueError, match="Corrupt"):
        replay.marker(root, "loki.write.x")


def test_prepare_crash_reconciles_exact_saved_files_and_keeps_archive(tmp_path):
    root, runtime = collector(tmp_path), Runtime(tmp_path)
    request = {"snapshotId": "original", "expectedImages": {"metrics": IMAGE}}
    write = runtime.write
    injected = [False]

    def fail_once(path, text):
        if path.name == "collector.json" and not injected[0]:
            injected[0] = True
            raise OSError("fixture crash")
        write(path, text)

    runtime.write = fail_once
    with pytest.raises(OSError):
        replay.prepare(runtime, root, "prepare-observability-retirement", request)
    assert json.loads((root / replay.STATE).read_text())["phase"] == "preparing"
    assert replay.prepare(runtime, root, "prepare-observability-retirement", request)[
        "prepared"
    ]
    assert (tmp_path / "exports" / "original.tar.gz").exists()
    with pytest.raises(ValueError, match="request changed"):
        replay.prepare(
            runtime,
            root,
            "prepare-observability-retirement",
            {**request, "embedded": True},
        )


def test_crash_after_start_never_recreates_consumer(tmp_path):
    root, runtime = collector(tmp_path), Runtime(tmp_path)
    replay.prepare(
        runtime,
        root,
        "prepare-observability-retirement",
        {"snapshotId": "original", "expectedImages": {"metrics": IMAGE}},
    )
    write = runtime.write

    def fail_after_start(path, text):
        if path.name == replay.STATE and json.loads(text)["phase"] == "replaying":
            raise OSError("fixture crash after start")
        write(path, text)

    runtime.write = fail_after_start
    with pytest.raises(OSError):
        replay.start(runtime, root, "start-observability-retirement", {})
    state = json.loads((root / replay.STATE).read_text())
    assert state["phase"] == "starting" and state["containerIds"] == [IDENTITY]
    runtime.write = write
    assert replay.start(runtime, root, "start-observability-retirement", {})[
        "replaying"
    ]
    assert sum(command[0] == "create" for command in runtime.commands) == 1
    assert not any(command[0] == "up" for command in runtime.commands)


def test_embedded_replay_creates_only_selected_services_and_restores_original_after_drain(
    tmp_path, monkeypatch
):
    root, runtime = collector(tmp_path), Runtime(tmp_path)
    config = json.loads((root / "compose.json").read_text())
    config["services"]["host-collector"] = config["services"].pop("metrics")
    config["services"]["host-collector"]["depends_on"] = {
        "otlp": {"condition": "service_started"}
    }
    config["services"]["grafana"] = {"image": "grafana:fixture"}
    config["services"]["otlp"] = {"image": "gateway:fixture"}
    config["services"]["host-collector"]["volumes"] = [
        "./collector.json:/config:ro",
        "./volume-host-collector:/queue",
    ]
    (root / "volume-metrics").rename(root / "volume-host-collector")
    original = json.dumps(config)
    (root / "compose.json").write_text(original)
    replay.prepare(
        runtime,
        root,
        "prepare-observability-retirement",
        {
            "snapshotId": "original",
            "embedded": True,
            "expectedImages": {name: IMAGE for name in config["services"]},
        },
    )
    narrowed = json.loads((root / "compose.json").read_text())["services"]
    assert (
        set(narrowed) == {"host-collector"}
        and "depends_on" not in narrowed["host-collector"]
    )
    replay.start(runtime, root, "start-observability-retirement", {})
    assert any(
        command[:2] == ("create", "--force-recreate") for command in runtime.commands
    )
    assert all(
        "--no-deps" not in command
        for command in runtime.commands
        if command[0] == "create"
    )
    monkeypatch.setattr(
        replay,
        "scrape",
        lambda _: [
            (
                "otelcol_exporter_queue_size",
                {"exporter": "otlphttp", "data_type": "metrics"},
                0.0,
            )
        ],
    )
    monkeypatch.setattr(replay, "diagnostics", lambda *args: None)
    assert replay.proof(runtime, root, "prove-observability-retirement", {})["drained"]
    assert (root / "compose.json").read_text() == original


def test_only_new_post_stop_missing_segment_beyond_frozen_tail_is_benign(tmp_path):
    folder = tmp_path / IDENTITY
    folder.mkdir()
    path = folder / (IDENTITY + "-json.log")
    runtime = SimpleNamespace(
        run=lambda args: b"json-file\n"
        if "LogConfig" in args[3]
        else str(path).encode()
    )
    healthy = (
        json.dumps({"log": 'level=info component_id=loki.write.fixture msg="healthy"'})
        + "\n"
    )
    error = 'level=error component_id=loki.write.fixture msg="error tailing WAL" err="open /data/loki.write.fixture/wal/00000002: no such file or directory"'
    finish = 'level=info component_id=loki.write.fixture msg="reached non existing segment while draining, assuming end of WAL"'
    path.write_text(healthy)
    before = replay.diagnostics(runtime, [IDENTITY])
    after = "".join(json.dumps({"log": line}) + "\n" for line in (error, finish))
    path.write_text(healthy + after)
    replay.diagnostics(runtime, [IDENTITY], before, {"loki.write.fixture": 0})
    path.write_text(
        healthy
        + "".join(
            json.dumps({"log": line}) + "\n"
            for line in (
                error,
                'level=debug msg="Alloy controller exiting" controller_id=remotecfg',
                finish,
            )
        )
    )
    replay.diagnostics(runtime, [IDENTITY], before, {"loki.write.fixture": 0})
    path.write_text(
        healthy
        + "".join(
            json.dumps({"log": line}) + "\n"
            for line in (
                error,
                'level=debug component_id=loki.write.fixture msg="unexpected state"',
                finish,
            )
        )
    )
    with pytest.raises(ValueError, match="unresolved WAL"):
        replay.diagnostics(runtime, [IDENTITY], before, {"loki.write.fixture": 0})
    path.write_text(healthy + after)
    for checkpoint, frozen in (
        (None, {"loki.write.fixture": 0}),
        (before, {"loki.write.fixture": 2}),
        (before, {"loki.write.foreign": 0}),
    ):
        with pytest.raises(ValueError, match="unresolved WAL"):
            replay.diagnostics(runtime, [IDENTITY], checkpoint, frozen)
    path.write_text(healthy + json.dumps({"log": error}) + "\n")
    with pytest.raises(ValueError, match="unresolved WAL"):
        replay.diagnostics(runtime, [IDENTITY], before, {"loki.write.fixture": 0})
    path.write_text(healthy.replace("healthy", "altered") + after)
    with pytest.raises(ValueError, match="prefix changed"):
        replay.diagnostics(runtime, [IDENTITY], before, {"loki.write.fixture": 0})


def test_crash_after_stop_reuses_saved_id_and_drain_ack_without_replay(
    tmp_path, monkeypatch
):
    root, runtime = collector(tmp_path), Runtime(tmp_path)
    replay.prepare(
        runtime,
        root,
        "prepare-observability-retirement",
        {"snapshotId": "original", "expectedImages": {"metrics": IMAGE}},
    )
    replay.start(runtime, root, "start-observability-retirement", {})
    scans = []
    monkeypatch.setattr(
        replay,
        "scrape",
        lambda _: [
            (
                "otelcol_exporter_queue_size",
                {"exporter": "otlphttp", "data_type": "metrics"},
                0.0,
            )
        ],
    )

    def diagnostics(*args):
        scans.append(1)
        if len(scans) == 2:
            raise OSError("fixture crash after stop")
        return {}

    monkeypatch.setattr(replay, "diagnostics", diagnostics)
    with pytest.raises(OSError):
        replay.proof(runtime, root, "prove-observability-retirement", {})
    state = json.loads((root / replay.STATE).read_text())
    assert state["phase"] == "stopping" and state["stoppingIds"] == [IDENTITY]
    assert not runtime.running
    monkeypatch.setattr(
        replay,
        "scrape",
        lambda _: pytest.fail("A stopped process must not be scraped or restarted"),
    )
    assert replay.proof(runtime, root, "prove-observability-retirement", {})["drained"]
    assert sum(command[0] == "create" for command in runtime.commands) == 1
    assert (tmp_path / "exports" / "original.tar.gz").exists()
