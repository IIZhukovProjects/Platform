"""Contract checks for the optional, per-host collector profile. All fixtures are local."""

import json
import os

import pytest
import re2

from platform_backend.common.errors import DomainError
from platform_backend.modules.observability.otlp_gateway import (
    INFRASTRUCTURE_SCOPE,
    tenant_id,
)
from platform_vps_worker.monitoring import render_host
from platform_vps_worker.monitoring_logs import IMAGE, render_logs
from platform_vps_worker.observability_collector import (
    collector_policy,
    fanout,
    metrics_pilot,
    render_collector,
)
from platform_vps_worker.observability_profile import (
    PROFILE,
    CollectorProfile,
    log_stages,
)

ZONE = "obs_" + "1" * 32
HOST = "vps_" + "2" * 32
PROJECT = "prj_" + "3" * 32
PROTECTED = "prj_" + "4" * 32
OTHER = "prj_" + "5" * 32
NODE = {"id": HOST, "mesh_ip": "10.77.0.4"}
ENDPOINTS = ("http://10.77.0.4:30001", "http://10.77.0.5:30002")
DIRECT = ("http://10.77.0.4:45001", "http://10.77.0.5:45002")
PROFILED = CollectorProfile(ZONE, HOST, (PROJECT,))
PROJECTS = [
    {"id": PROJECT, "name": "Notes"},
    {"id": PROTECTED, "name": "VPN"},
    {"id": OTHER, "name": "Other"},
]
WORKLOADS = [
    {
        "vpsId": HOST,
        "instanceId": "di_" + p["id"],
        "labels": {
            "platform_project_id": p["id"],
            "platform_application_id": "app_" + p["id"],
            "service_name": "web",
            "application": p["name"],
            "platform_service_id": "svc_" + p["id"],
        },
    }
    for p in PROJECTS
]
ALLOY = "10.77.0.1:5443/" + IMAGE
SECRET_FIXTURE = "ab" * 32


def test_policy_is_scoped_private_and_explicit(tmp_path):
    path = tmp_path / f"observability-collector-{ZONE}-{HOST}.json"
    assert collector_policy(tmp_path, ZONE, HOST) is None
    good = dict(zoneId=ZONE, vpsId=HOST, profile=PROFILE, projectIds=[PROJECT])
    path.write_text(json.dumps(good))
    path.chmod(0o600)
    assert collector_policy(tmp_path, ZONE, HOST) == PROFILED
    assert collector_policy(tmp_path, "obs_" + "6" * 32, HOST) is None
    assert collector_policy(tmp_path, ZONE, "vps_" + "7" * 32) is None
    path.chmod(0o644)
    with pytest.raises(DomainError):
        collector_policy(tmp_path, ZONE, HOST)
    path.chmod(0o600)
    for change in (
        dict(zoneId="other"),
        dict(vpsId="other"),
        dict(profile="unknown"),
        dict(extra=1),
        dict(projectIds=[PROJECT] * 2),
        dict(projectIds=[None]),
        dict(projectIds=["*"]),
        dict(projectIds=None),
    ):
        path.write_text(json.dumps(dict(good, **change)))
        with pytest.raises(DomainError):
            collector_policy(tmp_path, ZONE, HOST)
    path.write_text('{"profile":"extra",' + json.dumps(good)[1:])
    with pytest.raises(DomainError):
        collector_policy(tmp_path, ZONE, HOST)
    other = tmp_path / "file"
    path.rename(other)
    other.write_text(json.dumps(good))
    path.symlink_to(other)
    with pytest.raises(DomainError):
        collector_policy(tmp_path, ZONE, HOST)
    path.unlink()
    os.link(other, path)
    with pytest.raises(DomainError):
        collector_policy(tmp_path, ZONE, HOST)


@pytest.mark.parametrize("direct", [False, True])
def test_host_changes_only_rate_and_batch_even_with_fanout_and_direct(direct):
    def config(profile):
        service, body = render_collector(
            SECRET_FIXTURE,
            HOST,
            NODE["mesh_ip"],
            30001,
            43190,
            collector_profile=profile,
        )
        parsed = json.loads(body)
        fanout(parsed, ENDPOINTS)
        if direct:
            metrics_pilot(parsed, SECRET_FIXTURE, HOST, 60, DIRECT)
        return service, parsed

    old_service, old = config(None)
    service, actual = config(PROFILED)
    assert service == old_service
    assert old["receivers"]["hostmetrics"]["collection_interval"] == (
        "60s" if direct else "30s"
    )
    old["receivers"]["hostmetrics"]["collection_interval"] = "60s"
    old["processors"]["batch"] = {
        "timeout": "10s",
        "send_batch_size": 128,
        "send_batch_max_size": 128,
    }
    assert actual == old
    with pytest.raises(ValueError):
        config(CollectorProfile(ZONE, "vps_" + "7" * 32, ()))


@pytest.mark.parametrize("icmp", [True, False])
def test_shared_pull_does_not_change_other_projects_or_reintroduce_hostmetrics(icmp):
    def config(profile):
        catalog = {
            "projects": PROJECTS,
            "workloads": WORKLOADS,
            "fanoutEndpoints": ENDPOINTS,
            "hosts": [{"id": HOST, "metricsTransport": "icmp" if icmp else "otlp"}],
        }
        files, dirs = render_host(
            NODE,
            catalog,
            SECRET_FIXTURE,
            ENDPOINTS[0],
            None,
            30001,
            "test",
            image=ALLOY,
            collector_profile=profile,
        )
        return json.loads(files.pop("collector.json")), files, dirs

    old, files, dirs = config(None)
    current, updated, volumes = config(CollectorProfile(ZONE, HOST, ()))
    alloy = updated.pop("logs.alloy")
    original = files.pop("logs.alloy")
    assert updated == files and dirs == volumes
    assert "stage.match" not in alloy
    assert alloy.count('batch_wait = "10s"') == 2
    assert alloy.replace('batch_wait = "10s"', 'batch_wait = "1s"') == original
    if not icmp:
        old["receivers"]["hostmetrics"]["collection_interval"] = "60s"
        old["processors"]["batch/host"] = {
            "timeout": "10s",
            "send_batch_size": 128,
            "send_batch_max_size": 128,
        }
        old["service"]["pipelines"]["metrics"]["processors"][-1] = "batch/host"
    assert old == current


def logs(profile, endpoints):
    return render_logs(
        SECRET_FIXTURE,
        NODE,
        ENDPOINTS[0],
        PROJECTS,
        WORKLOADS,
        None,
        image=ALLOY,
        endpoints=endpoints,
        collector_profile=profile,
    )


@pytest.mark.parametrize("endpoints", [(), ENDPOINTS])
def test_alloy_preserves_mixed_host_and_historical_wal(endpoints):
    before, old = logs(None, endpoints)
    after, new = logs(PROFILED, endpoints)
    assert old == new
    original = before.pop("logs.alloy")
    actual = after.pop("logs.alloy")
    assert before == after
    label = "p_" + tenant_id(PROJECT)[:16]
    assert "stage.match" not in original and actual.count("stage.match") == 3
    assert actual.count('batch_wait = "10s"') == (4 if endpoints else 2)
    assert actual.count('batch_size = "256KiB"') == original.count(
        'batch_size = "256KiB"'
    )
    # Only the selected project is filtered. Its live writer(s) and the
    # infrastructure live writer(s) also use the longer batch wait.
    expected = original.replace(
        f'loki.process "{label}" {{\n',
        f'loki.process "{label}" {{\n' + log_stages(PROJECT) + "\n",
    )
    for tenant_label in (label, "p_" + tenant_id(INFRASTRUCTURE_SCOPE)[:16]):
        for suffix in ("_ha_primary", "_ha_recovery") if endpoints else ("_live",):
            marker = f'loki.write "{tenant_label}{suffix}"'
            start, tail = expected.split(marker)
            expected = (
                start
                + marker
                + tail.replace('batch_wait = "1s"', 'batch_wait = "10s"', 1)
            )
    assert actual == expected


@pytest.mark.parametrize(
    "project", [PROTECTED, INFRASTRUCTURE_SCOPE, "prj_" + "6" * 32]
)
def test_explicit_selection_cannot_target_vpn_unknown_or_shared_infrastructure(project):
    with pytest.raises((ValueError, DomainError)):
        logs(CollectorProfile(ZONE, HOST, (project,)), ENDPOINTS)
    with pytest.raises(DomainError):
        PROFILED.require_projects([dict(id=PROJECT, name="Renamed", slug="vpn")])


def test_core_labels_cannot_select_a_shared_control_plane_stream():
    # Core labels provide application metadata but no service ID, even when
    # the project also owns regular workloads on the same host.
    core = {
        "platform_application_id": "app_demo",
        "application": "Platform",
        "platform_project_id": PROJECT,
    }
    files, _ = render_logs(
        SECRET_FIXTURE,
        NODE,
        ENDPOINTS[0],
        PROJECTS,
        [],
        PROJECT,
        core,
        image=ALLOY,
        collector_profile=PROFILED,
    )
    config = files["logs.alloy"]
    assert 'target_label = "platform_service_id"' not in config
    selectors = [
        json.loads(line.split(" = ", 1)[1])
        for line in config.splitlines()
        if line.startswith(" selector = ")
    ]
    assert len(selectors) == 3
    for selector in selectors:
        assert ',application=~".+",platform_service_id=~".+"' in selector


def dropped(line):
    # Decode both the Alloy string and the LogQL operands. Execute the exact
    # positive filters with RE2, not Python-only lookarounds.
    for entry in log_stages(PROJECT).splitlines():
        if not entry.startswith(" selector = "):
            continue
        selector, tail = json.loads(entry.split(" = ", 1)[1]).split("}", 1)
        assert f'platform_project_id="{PROJECT}"' in selector
        assert "service_name!~" in selector
        for key in (
            "platform_application_id",
            "platform_service_id",
            "application",
            "service_name",
        ):
            assert f',{key}=~".+"' in selector
        checks = []
        while tail:
            token, expression = tail.lstrip().split(" ", 1)
            assert token == "|~"
            pattern, end = json.JSONDecoder().raw_decode(expression)
            checks.append(bool(re2.search(pattern, line)))
            tail = expression[end:]
        if all(checks):
            return True
    return False


@pytest.mark.parametrize(
    "line",
    [
        "DEBUG: heartbeat",
        "[DEBUG] heartbeat",
        '{"level":"debug","message":"heartbeat"}',
        '{ "message": "heartbeat", "level": "DEBUG" }',
        'INFO:     10.77.0.1:41456 - "GET /readyz HTTP/1.1" 200 OK',
        '127.0.0.1 - - [14/Dec/2026:00:00:00 +0000] "GET /health HTTP/1.1" 200 10',
        "HEAD /readiness HTTP/2 204 No Content",
        '{"status_code":200,"method":"GET","path":"/healthz"}',
    ],
)
def test_drops_only_recognized_low_priority_formats(line):
    assert dropped(line)


@pytest.mark.parametrize(
    "line",
    [
        "DEBUG: warm cache",
        "[DEBUG] tick",
        '{"level":"debug","message":"poll"}',
        r'{"level":"debug","category":"\u0061udit"}',
        '{"level":"debug","event":"permission.granted","actor_id":"demo"}',
        "DEBUG: role granted",
        '{"path":"/health","path":"/billing","status":200,"method":"GET"}',
        '{"path":"/health","status":200,"method":"GET","severity":"ERR"}',
        '{"path":"/health","status":200,"method":"GET","status_code":200}',
        '{"level":"debug","message":"heartbeat","category":"audit"}',
        '{"level":"debug","level":"info","message":"heartbeat"}',
        "DEBUG heartbeat\nDEBUG heartbeat",
        "DEBUG: heartbeat granted",
        '127.0.0.1 - - [audit] "GET /health HTTP/1.1" 200 10',
        "DEBUG: audit login",
        "DEBUG: failed",
        "DEBUG: GET /readyz HTTP/1.1 503",
        "[DEBUG] Предупреждение",
        "DEBUG: exception",
        "DEBUG: notice\nprivate",
        '{"level":"debug","type":"AUDIT"}',
        '{"level":"debug","status":401}',
        '{"level":"debug","message":"Ошибка"}',
        '{"level":"debug","severity_number":17}',
        '{"level":"ERROR","method":"GET","path":"/healthz","status_code":200}',
        '{"method":"GET","path":"/healthz","status_code":500}',
        '{"method":"POST","path":"/readyz","status":200}',
        "GET /readyz HTTP/1.1 503",
        "GET /readyz/login HTTP/1.1 200 OK",
        "GET /health?record=audit HTTP/1.1 200 OK",
        "POST /readiness HTTP/1.1 200 OK",
        "GET /readyz HTTP/1.1 302",
        "GET /readyz",
        "INFO enabled debug logging",
        "audit: GET /healthz HTTP/1.1 200 OK",
    ],
)
def test_keeps_ambiguous_failed_and_audit_records(line):
    assert not dropped(line)
