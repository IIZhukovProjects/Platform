import base64
from collections import namedtuple
from types import SimpleNamespace

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
)

from agent.src.modules.host_metrics import MAX_FILESYSTEMS, HostMetrics


def sampler(monkeypatch, now=1000):
    monkeypatch.setattr(
        "agent.src.modules.host_metrics.os.getloadavg", lambda: (0.1, 0.2, 0.3)
    )
    cpu = namedtuple(
        "CPU", "user nice system idle guest guest_nice iowait irq softirq steal"
    )
    system = SimpleNamespace(
        boot_time=lambda: 10,
        cpu_times=lambda **_: [cpu(20.0, 2.0, 4.0, 80.0, 3.0, 1.0, 1.0, 0.0, 0.0, 0.0)],
        virtual_memory=lambda: SimpleNamespace(
            total=1000, free=200, buffers=100, cached=300, available=600
        ),
        disk_usage=lambda _: SimpleNamespace(total=2000, used=700, free=1200),
        net_io_counters=lambda **_: {},
    )
    return HostMetrics(
        SimpleNamespace(public=lambda: {"identity": "agent_" + "a" * 32}),
        system=system,
        clock=lambda: now,
    )


def test_cumulative_host_counters_and_partitioned_gauges(monkeypatch):
    value = sampler(monkeypatch)
    sample = value.snapshot()
    assert value.snapshot() == sample
    request = ExportMetricsServiceRequest.FromString(
        base64.b64decode(sample["payload"])
    )
    metrics = {m.name: m for m in request.resource_metrics[0].scope_metrics[0].metrics}
    cpu = metrics["system.cpu.time"].sum
    assert cpu.is_monotonic and cpu.aggregation_temporality == 2
    assert (
        cpu.data_points[0].as_double == 17
    )  # guest time is already counted in user time
    assert cpu.data_points[0].start_time_unix_nano == 10_000_000_000
    assert (
        sum(p.as_int for p in metrics["system.memory.usage"].gauge.data_points) == 1000
    )
    assert (
        sum(p.as_int for p in metrics["system.filesystem.usage"].gauge.data_points)
        == 2000
    )
    assert len(base64.b64decode(sample["payload"])) < 16384


def test_persistent_filesystems_skip_virtual_mounts_and_aliases_and_bound_rows(
    monkeypatch,
):
    value = sampler(monkeypatch)
    mounts = [
        ("/", "ext4", "/dev/root"),
        ("/root-alias", "ext4", "/dev/root-alt"),
        ("/dev/shm", "tmpfs", "tmpfs"),
        ("/containers", "overlay", "overlay"),
        ("/mnt/network", "nfs", "server:/disk"),
        ("/mnt/gone", "xfs", "/dev/gone"),
    ]
    mounts.extend(
        (f"/volumes/{index:02d}", "xfs", f"/dev/data{index:02d}")
        for index in range(MAX_FILESYSTEMS + 2)
    )
    value.system.disk_partitions = lambda **_: [
        SimpleNamespace(mountpoint=path, fstype=fs, device=device)
        for path, fs, device in mounts
    ]
    touches = []

    def stat(path):
        touches.append(path)
        if path == "/mnt/gone":
            raise FileNotFoundError(path)
        return SimpleNamespace(
            st_dev=1
            if path in ("/", "/root-alias")
            else int(path.rsplit("/", 1)[1]) + 2
        )

    value.files_stat = stat
    extended = value.snapshot(persistent_filesystems=True)
    legacy = value.snapshot()
    assert (
        extended == value.snapshot(persistent_filesystems=True) and legacy != extended
    )

    def disk_rows(snapshot):
        request = ExportMetricsServiceRequest.FromString(
            base64.b64decode(snapshot["payload"])
        )
        metric = next(
            m
            for m in request.resource_metrics[0].scope_metrics[0].metrics
            if m.name == "system.filesystem.usage"
        )
        return [
            {a.key: a.value.string_value for a in p.attributes}
            for p in metric.gauge.data_points
        ]

    rows = disk_rows(extended)
    assert len(rows) == MAX_FILESYSTEMS * 3 and {row["type"] for row in rows} == {
        "ext4",
        "xfs",
    }
    assert {row["mountpoint"] for row in rows} == {
        "/",
        *(f"/volumes/{index:02d}" for index in range(MAX_FILESYSTEMS - 1)),
    }
    assert not {"/dev/shm", "/containers", "/mnt/network"} & set(touches)
    assert disk_rows(legacy) == [
        {"mountpoint": "/", "state": state} for state in ("used", "free", "reserved")
    ]


def test_private_read_endpoint_requires_authentication(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from agent.src.app import create_app
    from agent.tests.support import HEADERS, TOKEN

    value = sampler(monkeypatch)
    monkeypatch.setattr("agent.src.modules.host_metrics.HostMetrics", lambda *_: value)
    with TestClient(create_app(tmp_path, TOKEN), client=("127.0.0.1", 50000)) as http:
        assert http.get("/v1/telemetry/host").status_code == 401
        r = http.get("/v1/telemetry/host", headers=HEADERS)
        assert r.status_code == 200 and r.json()["protocol"] == "host-metrics-v1"
        assert "token" not in r.text and "password" not in r.text
