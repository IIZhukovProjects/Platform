"""Docker stdout/stderr for every log driver, routed to tenant-bound Loki writes."""

import json
import re

from platform_backend.infrastructure.registry import registry_server
from platform_backend.modules.observability.otlp_gateway import (
    INFRASTRUCTURE_SCOPE,
    issue_collection_token,
    tenant_id,
)

from .observability_profile import BATCH_TIMEOUT, log_stages

IMAGE = "platform/observability-alloy@sha256:c57314c82c14c6843932fe384c3ac8802fd57750f5fd944de8d793254db20faa"
VOLUME = "volume-logs"


def configured_image(config):
    return registry_server(getattr(config, "image_registry", None)) + "/" + IMAGE


def log_memory_limit(host):
    try:
        total = json.loads(host.get("observation", "{}"))["memory"]["totalBytes"]
    except (KeyError, TypeError, ValueError, RecursionError):
        return "192m"
    return "512m" if type(total) is int and total >= 4 * 1024**3 else "192m"


def block_rule(source, regex, *, target=None, replacement=None, action="replace"):
    lines = [
        "rule {",
        "source_labels = " + json.dumps(source),
        "regex = " + json.dumps(regex),
        "action = " + json.dumps(action),
    ]
    if target:
        lines += [
            "target_label = " + json.dumps(target),
            "replacement = " + json.dumps(replacement),
        ]
    return "\n".join([*lines, "}"])


def render_logs(
    key,
    host,
    gateway,
    projects,
    workloads,
    platform_project,
    core_labels=None,
    *,
    image,
    endpoints=(),
    collector_profile=None,
):
    if (
        not isinstance(image, str)
        or image != registry_server(image.split("/", 1)[0]) + "/" + IMAGE
    ):
        raise ValueError(
            "Log collection requires the verified private-registry Alloy artifact"
        )
    if endpoints and (len(endpoints) != 2 or len(set(endpoints)) != 2):
        raise ValueError("Fanout requires two distinct sites")
    if collector_profile:
        collector_profile.require_host(host["id"])
        collector_profile.require_projects(projects)
    groups = {p["id"]: [] for p in projects}
    for item in workloads:
        groups.setdefault(item["labels"]["platform_project_id"], []).append(item)
    files = {}
    config = [
        'logging { level = "warn" }',
        'discovery.docker "containers" { host = "unix:///var/run/docker.sock" }',
    ]
    # Apply identity after discovery so adding it never invalidates saved cursors.
    config.append(
        'loki.relabel "container_identity" {\n forward_to = []\n'
        + block_rule(
            ["__meta_docker_container_id"],
            "(.+)",
            target="container_id",
            replacement="$1",
        )
        + "\n}"
    )
    assigned = [re.escape("platform-" + w["instanceId"]) for w in workloads]
    if platform_project:
        assigned.append("(pd-)?ctl-.*")
    assigned_pattern = "/?(" + "|".join(assigned) + ")" if assigned else "a^"
    for project in [*groups, INFRASTRUCTURE_SCOPE]:
        label = "p_" + tenant_id(project)[:16]
        rules = []
        # Never ingest the log forwarder's own retry errors (a feedback loop).
        rules.append(
            block_rule(
                ["__meta_docker_container_name"],
                ".*(obs-mon-|obs-mon-host-|host-collector).*",
                action="drop",
            )
        )
        if project == INFRASTRUCTURE_SCOPE:
            rules.append(
                block_rule(
                    ["__meta_docker_container_name"], assigned_pattern, action="drop"
                )
            )
            rules.append(
                block_rule(
                    ["__meta_docker_container_name"],
                    "/?(.*)",
                    target="service_name",
                    replacement="$1",
                )
            )
        else:
            items = groups[project]
            names = [re.escape("platform-" + item["instanceId"]) for item in items]
            if project == platform_project:
                names.append("(pd-)?ctl-.*")
            if not names:
                continue
            rules.append(
                block_rule(
                    ["__meta_docker_container_name"],
                    "/?(" + "|".join(names) + ")",
                    action="keep",
                )
            )
            rules.append(
                block_rule(
                    ["__meta_docker_container_name"],
                    "/?(.*)",
                    target="service_name",
                    replacement="$1",
                )
            )
            for item in items:
                for name, value in item["labels"].items():
                    rules.append(
                        block_rule(
                            ["__meta_docker_container_name"],
                            "/?" + re.escape("platform-" + item["instanceId"]),
                            target=name,
                            replacement=value.replace("$", "$$"),
                        )
                    )
            if project == platform_project:
                for name, value in (core_labels or {}).items():
                    rules.append(
                        block_rule(
                            ["__meta_docker_container_name"],
                            "/?(pd-)?ctl-.*",
                            target=name,
                            replacement=value.replace("$", "$$"),
                        )
                    )
                rules.append(
                    block_rule(
                        [
                            "__meta_docker_container_label_com_docker_compose_project",
                            "__meta_docker_container_label_com_docker_compose_service",
                        ],
                        "(?:pd-)?ctl-.*;(.+)",
                        target="service_name",
                        replacement="platform-$1",
                    )
                )
            rules.append(
                block_rule([], ".*", target="platform_project_id", replacement=project)
            )
        rules.append(
            block_rule([], ".*", target="platform_vps_id", replacement=host["id"])
        )
        filename = "log-token-" + label
        files[filename] = issue_collection_token(
            bytes.fromhex(key), host["id"], project
        )
        config.append(
            f'discovery.relabel "{label}" {{\n targets = discovery.docker.containers.targets\n'
            + "\n".join(rules)
            + "\n}"
        )
        config.append(
            f'loki.source.docker "{label}" {{\n host = "unix:///var/run/docker.sock"\n targets = discovery.relabel.{label}.output\n relabel_rules = loki.relabel.container_identity.rules\n labels = {{log_source = "docker"}}\n forward_to = [loki.process.{label}.receiver]\n}}'
        )
        patterns = [
            r'(?i)(?:authorization|token|password|api[_-]?key|client[_-]?secret)[" ]*[:=][" ]*(?:Bearer )?([^"\s&,}}]+)',
            r'(?i)[?&](?:code|access_token|refresh_token|id_token)=([^&\s"]+)',
        ]
        stages = "\n".join(
            "stage.replace {\n expression = "
            + json.dumps(pattern)
            + '\n replace = "[REDACTED]"\n}'
            for pattern in patterns
        )
        # Initial Docker discovery must not fill the live WAL with days of history.
        # Already accepted WAL records bypass this stage on retries/restarts.
        stages = (
            'stage.drop { older_than = "1h"\n drop_counter_reason = "bootstrap_history" }\n'
            + 'stage.json {\n expressions = {trace_id = "trace_id || traceId || otelTraceID"}\n}\nstage.structured_metadata {\n values = {trace_id = "trace_id"}\n}\n'
            + stages
        )
        scoped = bool(collector_profile and project in collector_profile.project_ids)
        if scoped:
            stages = log_stages(project) + "\n" + stages
        destinations = (
            f"loki.write.{label}_ha_primary.receiver, loki.write.{label}_ha_recovery.receiver"
            if endpoints
            else f"loki.write.{label}_live.receiver"
        )
        config.append(
            f'loki.process "{label}" {{\n'
            + stages
            + f"\n forward_to = [{destinations}]\n}}"
        )
        writer = (
            f'loki.write "{label}" {{\n wal {{\n enabled = true\n max_segment_age = "24h"\n }}\n endpoint {{\n url = '
            + json.dumps(gateway + "/loki/write")
            + "\n authorization { credentials_file = "
            + json.dumps("/etc/monitoring/" + filename)
            + ' }\n batch_wait = "1s"\n batch_size = "256KiB"\n min_backoff_period = "1s"\n max_backoff_period = "30s"\n max_backoff_retries = 0\n }\n}'
        )
        # Keep the existing writer to drain its old WAL; new events use an
        # independent live queue and cannot wait behind historical rejections.
        config.append(writer)
        # Historical writers retain their exact WAL and retry settings.
        # Infrastructure is a shared tenant. Change its live flush cadence
        # only; never filter anonymous or protected infrastructure records.
        batch_live = scoped or (
            collector_profile is not None and project == INFRASTRUCTURE_SCOPE
        )
        active = (
            writer.replace('batch_wait = "1s"', f'batch_wait = "{BATCH_TIMEOUT}"')
            if batch_live
            else writer
        )
        live = writer if endpoints else active
        config.append(
            live.replace(
                'loki.write "' + label + '"', 'loki.write "' + label + '_live"', 1
            )
        )
        for site, endpoint in zip(("primary", "recovery"), endpoints):
            config.append(
                active.replace(
                    'loki.write "' + label + '"',
                    'loki.write "' + label + "_ha_" + site + '"',
                    1,
                )
                .replace(
                    json.dumps(gateway + "/loki/write"),
                    json.dumps(endpoint + "/loki/write"),
                )
                .replace(
                    "endpoint {",
                    'endpoint {\n headers = {"X-Platform-Collection-Fanout" = "independent-sites-v1"}',
                    1,
                )
            )
    files["logs.alloy"] = "\n\n".join(config)
    service = {
        "image": image,
        "command": [
            "run",
            "--stability.level=experimental",
            "--server.http.listen-addr=0.0.0.0:19466",
            "--storage.path=/data",
            "/etc/monitoring/logs.alloy",
        ],
        "ports": [{"target": 19466, "published": "19466", "host_ip": "127.0.0.1"}],
        "restart": "unless-stopped",
        "user": "0:999",
        "cap_drop": ["ALL"],
        "cap_add": ["DAC_READ_SEARCH"],
        "security_opt": ["no-new-privileges:true"],
        "mem_limit": log_memory_limit(host),
        "environment": {"GOMEMLIMIT": "128MiB"},
        "pids_limit": 64,
        "logging": {"driver": "local", "options": {"max-size": "10m", "max-file": "3"}},
        "volumes": [
            "./logs.alloy:/etc/monitoring/logs.alloy:ro",
            "/var/run/docker.sock:/var/run/docker.sock:ro",
            "./volume-logs:/data",
            *(
                "./" + name + ":/etc/monitoring/" + name + ":ro"
                for name in files
                if name.startswith("log-token-")
            ),
        ],
    }
    return files, service
