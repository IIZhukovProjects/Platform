import base64
from collections import namedtuple
from types import SimpleNamespace
import pytest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from agent.src.modules.host_metrics import HostMetrics


def sampler(monkeypatch, now=1000):
    monkeypatch.setattr('agent.src.modules.host_metrics.os.getloadavg', lambda: (0.1, 0.2, 0.3))
    cpu = namedtuple('CPU', 'user nice system idle guest guest_nice iowait irq softirq steal')
    system = SimpleNamespace(boot_time=lambda: 10, cpu_times=lambda **_: [cpu(20., 2., 4., 80., 3., 1., 1., 0., 0., 0.)],
        virtual_memory=lambda: SimpleNamespace(total=1000, free=200, buffers=100, cached=300, available=600),
        disk_usage=lambda _: SimpleNamespace(total=2000, used=700, free=1200), net_io_counters=lambda **_: {})
    return HostMetrics(SimpleNamespace(public=lambda: {'identity': 'agent_'+'a'*32}), system=system, clock=lambda: now)


def test_cumulative_host_counters_and_partitioned_gauges(monkeypatch):
    value = sampler(monkeypatch)
    sample = value.snapshot()
    assert value.snapshot() == sample
    request = ExportMetricsServiceRequest.FromString(base64.b64decode(sample['payload']))
    metrics = {m.name: m for m in request.resource_metrics[0].scope_metrics[0].metrics}
    cpu = metrics['system.cpu.time'].sum
    assert cpu.is_monotonic and cpu.aggregation_temporality == 2
    assert cpu.data_points[0].as_double == 17  # guest time is already counted in user time
    assert cpu.data_points[0].start_time_unix_nano == 10_000_000_000
    assert sum(p.as_int for p in metrics['system.memory.usage'].gauge.data_points) == 1000
    assert sum(p.as_int for p in metrics['system.filesystem.usage'].gauge.data_points) == 2000
    assert len(base64.b64decode(sample['payload'])) < 16384


def test_private_read_endpoint_requires_authentication(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from agent.src.app import create_app
    from agent.tests.support import TOKEN, HEADERS
    value = sampler(monkeypatch)
    monkeypatch.setattr('agent.src.modules.host_metrics.HostMetrics', lambda *_: value)
    with TestClient(create_app(tmp_path, TOKEN), client=('127.0.0.1', 50000)) as http:
        assert http.get('/v1/telemetry/host').status_code == 401
        r = http.get('/v1/telemetry/host', headers=HEADERS)
        assert r.status_code == 200 and r.json()['protocol'] == 'host-metrics-v1'
        assert 'token' not in r.text and 'password' not in r.text
