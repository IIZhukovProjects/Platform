"""Pinned collector replay with no sampling inputs and verifiable queue progress.

Original queue state is snapshotted before configuration changes. Source remains
stopped until the controller retains that archive on the destination. No queued
record values or authentication material enter task results.
"""

import hashlib
import json
import re
import struct
import time
import urllib.request
import zlib

from ..validation import safe
from .site_transfer import transfer

ALLOY = "platform/observability-alloy@sha256:c57314c82c14c6843932fe384c3ac8802fd57750f5fd944de8d793254db20faa"
OTEL = "otel/opentelemetry-collector-contrib:0.142.0"
STATE = "collector-retirement.json"
SAFE_SERVICES = {"host-collector", "collector", "metrics", "logs", "alloy", "readiness"}


def read_file(root, name):
    path = root / name
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 8 * 1024**2:
        raise ValueError("Unsafe collector retirement configuration")
    return path.read_text()


def top_blocks(text):
    position = 0
    while position < len(text):
        if not text[position:].strip():
            return
        opening = text.find("{", position)
        if opening < 0:
            raise ValueError("Unknown Alloy component syntax")
        header = text[position:opening].strip()
        if not re.fullmatch(r'[a-z_.]+(?:\s+"[a-zA-Z0-9_]+")?', header):
            raise ValueError("Unknown Alloy component header")
        quoted = escaped = False
        depth, end = 0, opening
        for end in range(opening, len(text)):
            char = text[end]
            if quoted:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    break
        if depth or quoted:
            raise ValueError("Unterminated Alloy component")
        yield header, text[position : end + 1].strip()
        position = end + 1


def configs(root, embedded=False):
    compose = json.loads(read_file(root, "compose.json"))
    services = compose.get("services", {})
    if embedded:
        site_names = {
            "grafana",
            "prometheus",
            "loki",
            "tempo",
            "mimir",
            "otlp",
            "readiness",
            "host-collector",
        }
        if (
            "grafana" not in services
            or "host-collector" not in services
            or not set(services) <= site_names
        ):
            raise ValueError("Not a known embedded site collector")
        for name, service in services.items():
            if name != "host-collector" and any(
                isinstance(v, str) and v.startswith("./volume-host-collector:")
                for v in service.get("volumes", [])
            ):
                raise ValueError("Embedded collector queue has another writer")
        services = {"host-collector": services["host-collector"]}
    if not services or not set(services) <= SAFE_SERVICES:
        raise ValueError("Not a known standalone collector profile")
    result, queues, writers = {}, set(), []
    has_otel = has_alloy = False
    for service_name, service in services.items():
        image = service.get("image", "")
        if re.fullmatch(r"sha256:[a-f0-9]{64}", image):
            from .images import PINS

            pins = json.loads(read_file(root, PINS))
            if pins["services"].get(service_name) != image:
                raise ValueError("Collector preserved engine proof differs")
            image = pins["allowedRefs"].get(service_name, "")
        if service_name == "readiness":
            if (
                image != "busybox:1.37.0"
                or service.get("command") != ["sleep", "infinity"]
                or service.get("volumes")
            ):
                raise ValueError("Unknown collector readiness profile")
            continue
        if image == OTEL:
            has_otel = True
        elif image == ALLOY or image.endswith("/" + ALLOY):
            has_alloy = True
        else:
            raise ValueError("Collector replay requires the verified collector images")
    if has_otel:
        config = json.loads(read_file(root, "collector.json"))
        pipelines = config["service"]["pipelines"]
        config["receivers"] = {"nop/drain": {}}
        config["processors"] = {}
        for name, pipeline in pipelines.items():
            signal = name.split("/", 1)[0]
            if signal not in ("metrics", "logs", "traces"):
                raise ValueError("Unknown collector signal")
            exporters = pipeline["exporters"]
            for name in exporters:
                value = config["exporters"][name]
                queue = value.get("sending_queue", {})
                if queue:
                    if (
                        queue.get("storage") != "file_storage"
                        or queue.get("enabled") is False
                    ):
                        raise ValueError("Collector replay requires persistent queues")
                    queues.add((name, signal))
            pipeline.clear()
            pipeline.update(receivers=["nop/drain"], exporters=exporters)
        config["service"]["telemetry"] = {
            "metrics": {
                "readers": [
                    {
                        "pull": {
                            "exporter": {
                                "prometheus": {"host": "127.0.0.1", "port": 19467}
                            }
                        }
                    }
                ]
            }
        }
        result["collector.json"] = json.dumps(config)
    if has_alloy:
        blocks = []
        for header, body in top_blocks(read_file(root, "logs.alloy")):
            if header.startswith("loki.write "):
                label = header.split('"')[1]
                if not re.search(r"wal\s*\{\s*enabled\s*=\s*true", body):
                    raise ValueError("Alloy replay requires persistent WAL")
                body, count = re.subn(
                    r'max_segment_age\s*=\s*"[^"]+"',
                    'max_segment_age = "876000h"',
                    body,
                )
                if count != 1 or not re.search(r"max_backoff_retries\s*=\s*0", body):
                    raise ValueError("Unknown Alloy retry or retention profile")
                writers.append("loki.write." + label)
                blocks.append(body)
            elif header == "logging":
                blocks.append('logging { level = "debug" }')
        if not writers:
            raise ValueError("No persistent Alloy writers")
        result["logs.alloy"] = "\n\n".join(blocks)
    # Keep fresh-process diagnostics complete and inspectable. Any rotation
    # invalidates retirement proof instead of hiding an earlier WAL warning.
    for service in services.values():
        service.pop("depends_on", None)
        service["logging"] = {
            "driver": "json-file",
            "options": {"max-size": "8m", "max-file": "2"},
        }
        service["volumes"] = [
            v
            for v in service.get("volumes", [])
            if isinstance(v, str) and not v.startswith("/")
        ]
    compose["services"] = services
    result["compose.json"] = json.dumps(compose)
    return result, sorted(queues), sorted(writers)


def tail(root, writer):
    path = root / "volume-logs" / writer / "wal"
    if not path.exists():
        return -1
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Unsafe Alloy WAL path")
    segments = []
    for child in path.iterdir():
        if child.is_symlink():
            raise ValueError("Unsafe Alloy WAL entry")
        if re.fullmatch(r"[0-9]{8}", child.name) and child.is_file():
            if child.stat().st_size:
                segments.append(int(child.name))
        elif child.name != "remote":
            raise ValueError("Unknown Alloy WAL format")
    if len(segments) > 100000:
        raise ValueError("Alloy WAL exceeds retirement bounds")
    return max(segments, default=-1)


def marker(root, writer):
    path = root / "volume-logs" / writer / "wal" / "remote" / "segment_marker"
    if not path.exists():
        return -1
    if path.is_symlink() or path.stat().st_size != 14:
        raise ValueError("Invalid pinned Alloy segment marker")
    data = path.read_bytes()
    if data[:2] != b"01" or struct.unpack(">I", data[10:])[0] != zlib.crc32(data[:10]):
        raise ValueError("Corrupt pinned Alloy segment marker")
    return struct.unpack(">Q", data[2:10])[0]


def identities(runtime, root, selection=(), ids=None):
    ids = (
        ids
        if ids is not None
        else runtime.compose(root, "ps", "--quiet", *selection).decode().split()
    )
    if not ids or any(not re.fullmatch(r"[a-f0-9]{12,64}", item) for item in ids):
        raise ValueError("Collector replay process identity unavailable")
    value = runtime.run(
        [
            "docker",
            "inspect",
            "--format",
            "{{.Id}} {{.State.StartedAt}} {{.RestartCount}}",
            *ids,
        ]
    ).decode()
    rows = value.splitlines()
    if len(rows) != len(ids) or any(
        not re.fullmatch(r"[a-f0-9]{64} [0-9T:.Z+-]+ 0", row) for row in rows
    ):
        raise ValueError("Collector replay process restarted or is unknown")
    return hashlib.sha256("\n".join(sorted(rows)).encode()).hexdigest()


def prepare(runtime, root, action, payload):
    snapshot_id = safe(payload["snapshotId"])
    state_path = root / STATE
    request_hash = hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode()
    ).hexdigest()
    if state_path.exists():
        state = json.loads(read_file(root, STATE))
        if state.get("requestHash") != request_hash:
            raise ValueError("Collector retirement request changed")
        if state["phase"] == "preparing":
            finish_prepare(runtime, root, state)
        if state["snapshot"]["snapshotId"] != snapshot_id or state["phase"] not in (
            "prepared",
            "replaying",
            "drained",
        ):
            raise ValueError("Collector retirement needs recovery")
        return {"prepared": True, "snapshot": state["snapshot"]}
    embedded = payload.get("embedded") is True
    files, queues, writers = configs(root, embedded=embedded)
    files = retarget(files, payload.get("endpointMap", {}))
    from . import images

    before = images.describe(runtime, root)
    if before["services"] != payload["expectedImages"]:
        raise ValueError("Collector source engines changed before replay")
    files = images.pin_files(files, before["services"])
    config = json.loads(files["compose.json"])
    for name, service in config["services"].items():
        if not embedded or name == "host-collector":
            service.setdefault("labels", {})["platform.observability.retirement"] = (
                request_hash
            )
    files["compose.json"] = json.dumps(config)
    selection = (
        ["host-collector"]
        if embedded
        else sorted(json.loads(files["compose.json"])["services"])
    )
    runtime.compose(root, "stop", *selection)
    if images.describe(runtime, root)["services"] != before["services"]:
        raise ValueError("Collector source engine identity changed while stopping")
    if embedded:
        stopped_selection(runtime, root, selection)
        snapshot = snapshot_selected(
            runtime, root, snapshot_id, ["volume-host-collector"]
        )
    else:
        snapshot = transfer(
            runtime, root, "snapshot-observability-site", {"snapshotId": snapshot_id}
        )
    frozen = {name: tail(root, name) for name in writers}
    original = {name: read_file(root, name) for name in files}
    runtime.write(root / "collector-retirement-original.json", json.dumps(original))
    state = {
        "phase": "preparing",
        "embedded": embedded,
        "requestHash": request_hash,
        "replayFiles": files,
        "snapshot": snapshot,
        "queues": queues,
        "writers": frozen,
        "files": sorted(files),
        "selection": selection,
        "configHash": hashlib.sha256(
            json.dumps(files, sort_keys=True).encode()
        ).hexdigest(),
    }
    runtime.write(state_path, json.dumps(state))
    finish_prepare(runtime, root, state)
    return {"prepared": True, "snapshot": snapshot}


def finish_prepare(runtime, root, state):
    from .images import sync_directory

    stopped_selection(runtime, root, state["selection"])
    for name, content in state["replayFiles"].items():
        runtime.write(root / name, content)
    for writer in state["writers"]:
        old = root / "volume-logs" / writer / "wal" / "remote" / "segment_marker"
        backup = root / (
            "retirement-marker-" + hashlib.sha256(writer.encode()).hexdigest()
        )
        if old.exists():
            marker(root, writer)
            if backup.exists():
                if backup.read_bytes() != old.read_bytes():
                    raise ValueError("Collector checkpoint changed during preparation")
                old.unlink()
            else:
                old.rename(backup)
            sync_directory(old.parent)
            sync_directory(root)
    state["phase"] = "prepared"
    runtime.write(root / STATE, json.dumps(state))


def start(runtime, root, action, payload):
    if payload:
        raise ValueError("Collector replay start takes no input")
    state = json.loads(read_file(root, STATE))
    if state["phase"] == "replaying":
        if identities(runtime, root, state["selection"]) != state["processIdentity"]:
            raise ValueError("Collector replay process changed")
        return {"replaying": True}
    if state["phase"] == "prepared":
        state.update(phase="creating")
        runtime.write(root / STATE, json.dumps(state))
    if state["phase"] == "creating":
        # No consumer may run until exact replacement identities are durable.
        stopped_selection(runtime, root, state["selection"])
        runtime.compose(root, "create", "--force-recreate", *state["selection"])
        ids = (
            runtime.compose(root, "ps", "--all", "--quiet", *state["selection"])
            .decode()
            .split()
        )
        validate_processes(runtime, root, state, ids, creating=True)
        state.update(phase="starting", containerIds=ids, startedAt=time.time())
        runtime.write(root / STATE, json.dumps(state))
    if state["phase"] != "starting":
        raise ValueError("Collector replay is not prepared")
    values = validate_processes(runtime, root, state, state["containerIds"])
    if all(value["State"]["Status"] == "created" for value in values):
        runtime.run(["docker", "start", *state["containerIds"]])
    elif not all(value["State"]["Running"] for value in values):
        raise ValueError(
            "Interrupted collector replay requires recovery; consumers are never recreated"
        )
    validate_processes(runtime, root, state, state["containerIds"])
    state.update(
        phase="replaying", processIdentity=identities(runtime, root, state["selection"])
    )
    runtime.write(root / STATE, json.dumps(state))
    return {"replaying": True}


def validate_processes(runtime, root, state, ids, *, creating=False):
    if len(ids) != len(state["selection"]) or any(
        not re.fullmatch(r"[a-f0-9]{12,64}", item) for item in ids
    ):
        raise ValueError("Incomplete collector replay identities")
    values = json.loads(runtime.run(["docker", "inspect", *ids]))
    compose = json.loads(read_file(root, "compose.json"))
    seen = set()
    for value in values:
        labels = value.get("Config", {}).get("Labels", {})
        service = labels.get("com.docker.compose.service")
        if (
            service not in state["selection"]
            or service in seen
            or labels.get("com.docker.compose.project") != "pd-" + root.name
            or labels.get("com.docker.compose.project.config_files")
            != str(root / "compose.json")
            or labels.get("platform.observability.retirement") != state["requestHash"]
            or value.get("Image") != compose["services"][service]["image"]
            or value.get("RestartCount") != 0
            or value["State"]["Status"]
            not in (("created",) if creating else ("created", "running"))
        ):
            raise ValueError("Collector replay start identity is not proven")
        seen.add(service)
    if seen != set(state["selection"]) or len(values) != len(ids):
        raise ValueError("Incomplete collector replay service proof")
    return values


def scrape(port):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(
        "http://127.0.0.1:" + str(port) + "/metrics", timeout=5
    ) as response:
        value = response.read(8 * 1024**2 + 1)
    if len(value) > 8 * 1024**2:
        raise ValueError("Collector metrics exceed retirement bound")
    rows = []
    for line in value.decode().splitlines():
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(
            r"([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})? ([0-9.eE+-]+)(?: [0-9]+)?", line
        )
        if not match:
            continue
        labels = {
            key: json.loads(quoted)
            for key, quoted in re.findall(
                r'([a-zA-Z_][a-zA-Z0-9_]*)=("(?:[^"\\]|\\.)*")', match[2] or ""
            )
        }
        rows.append((match[1], labels, float(match[3])))
    return rows


def proof(runtime, root, action, payload):
    if payload:
        raise ValueError("Collector retirement proof takes no input")
    state = json.loads(read_file(root, STATE))
    if state["phase"] == "stopping":
        return finish_stop(runtime, root, state)
    if state["phase"] == "drained":
        stopped_selection(runtime, root, state["selection"])
        restore_original(runtime, root)
        return {
            "drained": True,
            "stopped": True,
            "otelQueueEmpty": True,
            "alloyWalEmpty": True,
            "proof": "pinned-replay-v1",
            **source_receipt(runtime, root, state),
        }
    if any(
        name not in ("collector.json", "logs.alloy", "compose.json")
        for name in state["files"]
    ):
        raise ValueError("Unknown replay configuration set")
    actual = {name: read_file(root, name) for name in state["files"]}
    if (
        hashlib.sha256(json.dumps(actual, sort_keys=True).encode()).hexdigest()
        != state["configHash"]
    ):
        raise ValueError("Collector replay configuration changed")
    if (
        state["phase"] != "replaying"
        or identities(runtime, root, state["selection"]) != state["processIdentity"]
    ):
        raise ValueError("Collector replay identity changed")
    if not 0 <= time.time() - state["startedAt"] < 3600:
        raise ValueError("Collector replay proof expired")
    if state["queues"]:
        metrics = scrape(19467)
        for exporter, signal in state["queues"]:
            found = [
                n
                for name, labels, n in metrics
                if name == "otelcol_exporter_queue_size"
                and labels.get("exporter") == exporter
                and labels.get("data_type") == signal
            ]
            if found != [0.0]:
                return {"drained": False, "stopped": False}
        if any(
            n != 0
            for name, _, n in metrics
            if name.startswith(
                ("otelcol_exporter_send_failed_", "otelcol_exporter_enqueue_failed_")
            )
        ):
            raise ValueError(
                "Collector replay reported failed exports; archive retained"
            )
    if state["writers"]:
        metrics = scrape(19466)
        failures = (
            "loki_write_dropped_",
            "loki_write_wal_entries_stream_not_found",
            "loki_write_wal_watcher_record_decode_failures",
            "loki_write_wal_writer_failures",
        )
        if any(n != 0 for name, _, n in metrics if name.startswith(failures)):
            raise ValueError(
                "Alloy replay reported dropped or corrupt records; archive retained"
            )
        for writer, frozen in state["writers"].items():
            if frozen < 0:
                continue
            progress = [
                n
                for name, labels, n in metrics
                if name == "loki_write_wal_watcher_current_segment"
                and labels.get("component_id") == writer
            ]
            if (
                len(progress) != 1
                or progress[0] <= frozen
                or marker(root, writer) < frozen
            ):
                return {"drained": False, "stopped": False}
    # No receivers can enqueue data into these roots. Queue size includes
    # dispatched requests in OTel0.142; Alloy watcher has crossed the frozen tail
    # and its fresh-process marker cannot be a time-expired acknowledgement.
    if identities(runtime, root, state["selection"]) != state["processIdentity"]:
        raise ValueError("Collector replay process changed before stopping")
    ids = runtime.compose(root, "ps", "--quiet", *state["selection"]).decode().split()
    before_stop = diagnostics(runtime, ids)
    state.update(phase="stopping", stoppingIds=ids, stoppingDiagnostics=before_stop)
    runtime.write(root / STATE, json.dumps(state))
    return finish_stop(runtime, root, state)


def finish_stop(runtime, root, state):
    ids = state["stoppingIds"]
    if (
        identities(runtime, root, state["selection"], ids=ids)
        != state["processIdentity"]
    ):
        raise ValueError(
            "Collector replay identity changed after drain acknowledgement"
        )
    runtime.compose(root, "stop", *state["selection"])
    stopped_selection(runtime, root, state["selection"])
    diagnostics(runtime, ids, state["stoppingDiagnostics"], state["writers"])
    state["phase"] = "drained"
    runtime.write(root / STATE, json.dumps(state))
    restore_original(runtime, root)
    return {
        "drained": True,
        "stopped": True,
        "otelQueueEmpty": True,
        "alloyWalEmpty": True,
        "proof": "pinned-replay-v1",
        **source_receipt(runtime, root, state),
    }


def diagnostics(runtime, ids, baseline=None, frozen=None):
    """Validate complete fresh-process diagnostics; return no raw lines.

    This is required by the pinned Alloy watcher: some closed-segment read
    errors are WARN-only, and missing stream references are DEBUG-only.
    """
    from pathlib import Path

    receipts = {}
    for identity in ids:
        driver = (
            runtime.run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{.HostConfig.LogConfig.Type}}",
                    identity,
                ]
            )
            .decode()
            .strip()
        )
        if driver != "json-file":
            raise ValueError("Replay diagnostics are not complete JSON logs")
        value = (
            runtime.run(["docker", "inspect", "--format", "{{.LogPath}}", identity])
            .decode()
            .strip()
        )
        path = Path(value)
        if (
            not path.is_absolute()
            or path.name != identity + "-json.log"
            or path.parent.name != identity
            or path.is_symlink()
        ):
            raise ValueError("Unknown replay diagnostic storage")
        if list(path.parent.glob(path.name + ".*")):
            raise ValueError("Replay diagnostic rotation prevents lossless proof")
        with path.open("rb") as stream:
            content = stream.read(8 * 1024**2 + 1)
        if len(content) > 8 * 1024**2:
            raise ValueError("Replay diagnostic history exceeds proof bound")
        previous = baseline.get(identity) if baseline is not None else None
        if baseline is not None and (
            not previous
            or previous["bytes"] > len(content)
            or hashlib.sha256(content[: previous["bytes"]]).hexdigest()
            != previous["sha256"]
        ):
            raise ValueError("Replay clean diagnostic prefix changed during stop")
        messages = [
            (json.loads(line).get("log", "").lower(), offset)
            for offset, line in positioned_lines(content)
        ]
        for index, (message, offset) in enumerate(messages):
            if (
                previous is not None
                and offset >= previous["bytes"]
                and shutdown_tail(messages, index, frozen or {})
            ):
                continue
            if any(
                issue in message
                for issue in (
                    "may have dropped data",
                    "series for entries not found",
                    "error tailing wal",
                    "corrupted",
                    "error deleting item from queue",
                    "failed updating currently dispatched",
                )
            ):
                raise ValueError(
                    "Replay diagnostics reported unresolved WAL data; archive retained"
                )
        receipts[identity] = {
            "bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
    return receipts


def positioned_lines(content):
    offset = 0
    for line in content.splitlines(keepends=True):
        yield offset, line
        offset += len(line)


def shutdown_tail(messages, index, frozen):
    message, _ = messages[index]
    if (
        index + 1 >= len(messages)
        or 'msg="error tailing wal"' not in message
        or "no such file or directory" not in message
    ):
        return False
    component = re.search(
        r"(?:^| )component_id=(loki\.write\.[a-z0-9_]+)(?: |$)", message
    )
    segment = re.search(r"/wal/([0-9]{8}): no such file or directory", message)
    if (
        not component
        or not segment
        or component[1] not in frozen
        or int(segment[1]) <= frozen[component[1]]
    ):
        return False
    same = re.compile(r"(?:^| )component_id=" + re.escape(component[1]) + r"(?: |$)")
    for following, _ in messages[index + 1 : index + 9]:
        if same.search(following):
            return (
                'msg="reached non existing segment while draining, assuming end of wal"'
                in following
                and "level=info " in following
            )
        if not any(level in following for level in ("level=debug ", "level=info ")):
            return False
    return False


def stopped_selection(runtime, root, selection):
    if not selection or not set(selection) <= SAFE_SERVICES:
        raise ValueError("Unknown collector process selection")
    for service in selection:
        if runtime.compose(
            root, "ps", "--status", "running", "--quiet", service
        ).strip():
            raise ValueError("Collector process is not stopped")
        if runtime.run(
            [
                "docker",
                "ps",
                "--quiet",
                "--filter",
                "label=com.docker.compose.project=pd-" + root.name,
                "--filter",
                "label=com.docker.compose.service=" + service,
            ]
        ).strip():
            raise ValueError("Collector process has an active orphan")


def snapshot_selected(runtime, root, snapshot, names):
    """Immutable stopped component archive; other site volumes keep serving."""
    import os
    import tarfile
    import tempfile

    from .site_transfer import DIRECTORIES, MANIFEST, MAX_BYTES, MAX_MEMBERS

    if not names or not set(names) <= DIRECTORIES:
        raise ValueError("Unknown collector snapshot volumes")
    for name in names:
        path = root / name
        if path.is_symlink() or not path.is_dir():
            raise ValueError("Unsafe collector snapshot volume")
    archive = runtime.root / "exports" / (safe(snapshot) + ".tar.gz")
    archive.parent.mkdir(mode=0o700, exist_ok=True)
    if archive.is_symlink():
        raise ValueError("Unsafe collector snapshot archive")
    expected = {"format": 1, "instanceId": root.name, "volumes": sorted(names)}
    if archive.exists():
        with tarfile.open(archive, "r:gz") as old:
            if json.load(old.extractfile(MANIFEST)) != expected:
                raise ValueError("Collector snapshot identity changed")
        return runtime.export_info(archive, snapshot)
    count = size = 0

    def bounded(entry):
        nonlocal count, size
        count += 1
        size += entry.size
        if (
            not (entry.isfile() or entry.isdir())
            or entry.mode & 0o7000
            or count > MAX_MEMBERS
            or size > MAX_BYTES
        ):
            raise ValueError("Unsafe collector snapshot entry")
        return entry

    with tempfile.TemporaryDirectory(dir=archive.parent) as folder:
        from pathlib import Path

        path = Path(folder)
        (path / MANIFEST).write_text(json.dumps(expected))
        output = path / "snapshot.tar.gz"
        with tarfile.open(output, "w:gz", compresslevel=1) as stream:
            stream.add(path / MANIFEST, arcname=MANIFEST)
            for name in sorted(names):
                stream.add(root / name, arcname=name, filter=bounded)
        output.chmod(0o600)
        with output.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(output, archive)
        from .images import sync_directory

        sync_directory(archive.parent)
    return runtime.export_info(archive, snapshot)


def retarget(files, mappings):
    """Change exact known mesh destinations, preserving queue IDs and auth."""
    from ipaddress import IPv4Address
    from urllib.parse import urlsplit

    if not isinstance(mappings, dict) or len(mappings) > 8:
        raise ValueError("Invalid collector endpoint map")
    for old, new in mappings.items():
        pair = [urlsplit(value) for value in (old, new)]
        for value in pair:
            address = IPv4Address(value.hostname)
            if (
                value.scheme != "http"
                or value.username
                or value.password
                or value.query
                or value.fragment
                or not address.is_private
                or address.is_loopback
                or address.is_link_local
            ):
                raise ValueError(
                    "Collector replay endpoints must be exact private mesh URLs"
                )
            if (
                value.path not in ("", "/v1/metrics", "/loki/write")
                or not value.port
                or value.port in (22, 53, 1111)
            ):
                raise ValueError("Unknown collector replay endpoint")
        if pair[0].port != pair[1].port or pair[0].path != pair[1].path:
            raise ValueError("Collector replay endpoint identity changed")
    result = dict(files)
    if "collector.json" in result:
        config = json.loads(result["collector.json"])
        for exporter in config["exporters"].values():
            for field in (
                "endpoint",
                "metrics_endpoint",
                "logs_endpoint",
                "traces_endpoint",
            ):
                if exporter.get(field) in mappings:
                    exporter[field] = mappings[exporter[field]]
        result["collector.json"] = json.dumps(config)
    if "logs.alloy" in result:
        for old, new in mappings.items():
            result["logs.alloy"] = result["logs.alloy"].replace(
                json.dumps(old), json.dumps(new)
            )
            if not urlsplit(old).path:
                result["logs.alloy"] = result["logs.alloy"].replace(
                    json.dumps(old + "/loki/write"), json.dumps(new + "/loki/write")
                )
    return result


def restore_original(runtime, root):
    original = json.loads(read_file(root, "collector-retirement-original.json"))
    if set(original) - {"compose.json", "collector.json", "logs.alloy"}:
        raise ValueError("Unknown original collector configuration")
    for name, value in original.items():
        runtime.write(root / name, value)


def source_receipt(runtime, root, state):
    if state.get("embedded") is True:
        return {}
    from .site_transfer import source_containers

    return source_containers(runtime, root)
