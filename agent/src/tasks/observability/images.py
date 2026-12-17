"""Immutable observability engines: inspect source containers, save/load, pin.

No container may open restored storage using a mutable tag. Config-only applies
retain the recorded engines; changing an engine ref requires a separate upgrade.
"""

import hashlib
import json
import os
import re
import shutil
import tarfile
from pathlib import Path, PurePosixPath

from ..validation import safe

PINS = "observability-image-pins.json"
IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
AUXILIARY = "otel/opentelemetry-collector-contrib:0.142.0"


def describe(runtime, root, *, stopped=False):
    if root.is_symlink() or not (root / "compose.json").is_file():
        raise ValueError("Observability engine configuration is missing")
    config = json.loads((root / "compose.json").read_text())
    expected = set(config.get("services", {}))
    if not expected or len(expected) > 16:
        raise ValueError("Invalid observability engine service set")
    info = json.loads(
        runtime.run(["docker", "info", "--format", "{{json .DriverStatus}}"])
    )
    if info is not None and (
        not isinstance(info, list) or "containerd" in json.dumps(info).lower()
    ):
        raise ValueError(
            "Observability engine transfer requires verified classic Docker archive format"
        )
    ids = (
        runtime.run(
            [
                "docker",
                "ps",
                "-aq",
                "--filter",
                "label=com.docker.compose.project=pd-" + root.name,
            ]
        )
        .decode()
        .split()
    )
    if not ids or any(not re.fullmatch(r"[a-f0-9]{12,64}", item) for item in ids):
        raise ValueError("Installed observability container proof is missing")
    containers = json.loads(runtime.run(["docker", "inspect", *ids]))
    services, refs = {}, {}
    for value in containers:
        labels = value.get("Config", {}).get("Labels", {})
        service = labels.get("com.docker.compose.service")
        files = labels.get("com.docker.compose.project.config_files", "")
        if (
            labels.get("com.docker.compose.project") != "pd-" + root.name
            or service not in expected
            or service in services
            or files != str(root / "compose.json")
        ):
            raise ValueError("Observability container ownership is ambiguous")
        if stopped and (
            value.get("State", {}).get("Running") is not False
            or value.get("State", {}).get("Restarting") is not False
        ):
            raise ValueError("Engine export requires every source container stopped")
        image = value.get("Image", "")
        if not IMAGE.fullmatch(image):
            raise ValueError("Immutable source engine ID is unavailable")
        services[service] = image
        refs[service] = value["Config"]["Image"]
    if set(services) != expected or len(containers) != len(ids):
        raise ValueError("Incomplete observability engine proof")
    # A newly introduced embedded host collector may use only a verified-empty
    # queue volume. Resolve its configured source-cache image without pulling.
    if "grafana" in services and "host-collector" not in services:
        queue = root / "volume-host-collector"
        if not queue.is_dir() or queue.is_symlink() or any(queue.iterdir()):
            raise ValueError("Undeclared embedded collector storage is not empty")
        extra = json.loads(runtime.run(["docker", "image", "inspect", AUXILIARY]))
        if len(extra) != 1 or not IMAGE.fullmatch(extra[0].get("Id", "")):
            raise ValueError("Source ancillary collector image is unavailable")
        services["host-collector"] = extra[0]["Id"]
        refs["host-collector"] = AUXILIARY
    images = sorted(set(services.values()))
    measured = json.loads(runtime.run(["docker", "image", "inspect", *images]))
    if sorted(row.get("Id") for row in measured) != images or any(
        type(row.get("Size")) is not int or row["Size"] <= 0 for row in measured
    ):
        raise ValueError("Source engine footprint is unavailable")
    size = sum(row["Size"] for row in measured)
    return {
        "services": services,
        "refs": refs,
        "imageBytes": size,
        "archiveMaxBytes": size + 64 * 1024**2,
    }


def checked_images(value):
    if (
        not isinstance(value, dict)
        or not value
        or len(value) > 16
        or any(
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", name) or not IMAGE.fullmatch(image)
            for name, image in value.items()
        )
    ):
        raise ValueError("Invalid immutable observability image proof")
    return value


def pin_files(files, images):
    images = checked_images(images)
    result = dict(files)
    compose = json.loads(result["compose.json"])
    for name, service in compose["services"].items():
        if "build" in service:
            raise ValueError(
                "Preserved observability engines cannot use build directives"
            )
        if name not in images:
            raise ValueError("New observability service needs an explicit engine proof")
        service.update(image=images[name], pull_policy="never")
    result["compose.json"] = json.dumps(compose)
    return result


def pin_apply(runtime, root, payload, *, loaded):
    if PINS in payload["files"]:
        raise ValueError("Engine pin metadata is reserved")
    expected = payload.get("migrationImageProof")
    path = root / PINS
    if path.is_symlink():
        raise ValueError("Unsafe observability engine pin metadata")
    old = json.loads(path.read_text()) if path.exists() else None
    compose = json.loads(payload["files"]["compose.json"])
    if expected is not None:
        images = checked_images(expected["services"])
        if old is not None and old["services"] != images:
            raise ValueError(
                "Changing preserved engine IDs requires an explicit upgrade"
            )
        refs = expected.get("renderedRefs") or {
            name: service["image"] for name, service in compose["services"].items()
        }
        record = {"services": images, "allowedRefs": refs}
    elif old is not None:
        images, record = checked_images(old["services"]), old
        for name, service in compose["services"].items():
            if service["image"] not in (images.get(name), old["allowedRefs"].get(name)):
                raise ValueError(
                    "Changing preserved engine refs requires an explicit upgrade"
                )
    else:
        if (root / "site-restore.json").exists():
            raise ValueError(
                "Restored observability data requires immutable engine pins"
            )
        return payload
    if loaded:
        verify_loaded(runtime, images)
        if old is None and (root / "compose.json").is_file():
            actual = describe(runtime, root)
            if actual["services"] != images:
                raise ValueError(
                    "Existing observability storage engine identities differ"
                )
    result = {**payload, "files": pin_files(payload["files"], images)}
    # Exact preserved IDs are already local, never pull a registry tag.
    result.pop("registry", None)
    runtime.write(path, json.dumps(record, sort_keys=True))
    return result


def verify_loaded(runtime, images):
    ids = sorted(set(checked_images(images).values()))
    actual = json.loads(runtime.run(["docker", "image", "inspect", *ids]))
    if sorted(row.get("Id") for row in actual) != ids:
        raise ValueError("Preserved observability engines are not loaded")


def verify_probe(runtime, root):
    path = root / PINS
    if path.is_symlink() or not path.is_file():
        raise ValueError(
            "Immutable observability engines must be pinned before probing restored data"
        )
    proof = json.loads(path.read_text())
    images = checked_images(proof["services"])
    compose = json.loads((root / "compose.json").read_text())
    if any(
        service.get("image") != images.get(name)
        or service.get("pull_policy") != "never"
        for name, service in compose["services"].items()
    ):
        raise ValueError(
            "Restored observability data may not start with mutable or changed engines"
        )
    verify_loaded(runtime, images)


def perform(runtime, root, action, payload):
    snapshot = safe(payload["snapshotId"])
    expected = checked_images(payload["expectedImages"])
    limit = payload["maxBytes"]
    if type(limit) is not int or not 0 < limit < 2**63:
        raise ValueError("Explicit observability engine archive bound required")
    archive = runtime.root / "exports" / (snapshot + ".tar.gz")
    archive.parent.mkdir(mode=0o700, exist_ok=True)
    if archive.is_symlink():
        raise ValueError("Unsafe observability engine archive")
    if action == "export-observability-images":
        actual = describe(runtime, root, stopped=True)
        if actual["services"] != expected:
            raise ValueError("Source observability engines changed after planning")
        if archive.exists():
            intent = archive.with_suffix(".intent.json")
            if not intent.is_file() or json.loads(
                intent.read_text()
            ) != runtime.export_info(archive, snapshot):
                raise ValueError("Unreconciled observability engine archive")
            return runtime.export_info(archive, snapshot)
        if (
            actual["archiveMaxBytes"] > limit
            or shutil.disk_usage(archive.parent).free < limit
        ):
            raise ValueError("Insufficient reserved source engine archive space")
        temporary = archive.with_suffix(".partial")
        if temporary.exists():
            raise ValueError("Partial observability engine export requires recovery")
        runtime.run(
            [
                "docker",
                "image",
                "save",
                "--output",
                str(temporary),
                *sorted(set(expected.values())),
            ],
            timeout=7200,
        )
        temporary.chmod(0o600)
        if temporary.stat().st_size > limit:
            raise ValueError("Observability engine archive exceeds its reservation")
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        runtime.write(
            archive.with_suffix(".intent.json"),
            json.dumps(runtime.export_info(temporary, snapshot)),
        )
        os.replace(temporary, archive)
        sync_directory(archive.parent)
        return runtime.export_info(archive, snapshot)
    if action != "import-observability-images":
        raise ValueError("Unknown observability engine action")
    actual = runtime.export_info(archive, snapshot)
    if actual["sha256"] != payload["sha256"] or actual["size"] > limit:
        raise ValueError("Observability engine archive checksum or bound differs")
    # Docker save by image ID must not reassign any tag belonging to another app.
    # Refuse unknown Docker/OCI layouts rather than changing shared tag aliases.
    config_ids = []
    with tarfile.open(archive, "r:") as source:
        entries = source.getmembers()
        if len(entries) > 100000:
            raise ValueError("Observability engine archive member bound exceeded")
        for entry in entries:
            name = PurePosixPath(entry.name)
            if (
                name.is_absolute()
                or ".." in name.parts
                or not (entry.isfile() or entry.isdir())
            ):
                raise ValueError("Unsafe observability engine archive member")
        manifest = source.extractfile("manifest.json")
        if manifest is None:
            raise ValueError("Unknown untagged Docker engine archive")
        records = json.loads(manifest.read(1024**2 + 1))
        for record in records:
            if record.get("RepoTags"):
                raise ValueError("Engine import may not change shared Docker tags")
            item = source.getmember(record["Config"])
            if not item.isfile() or item.size > 8 * 1024**2:
                raise ValueError("Invalid engine configuration")
            config_ids.append(
                "sha256:" + hashlib.sha256(source.extractfile(item).read()).hexdigest()
            )
        if sorted(config_ids) != sorted(set(expected.values())):
            raise ValueError("Engine archive config identities differ")
        # OCI ref annotations could retag even when the compatibility manifest
        # does not. This migration supports only the unambiguous save-by-ID form.
        if any(entry.name in ("index.json", "oci-layout") for entry in entries):
            raise ValueError("Tagged or ambiguous OCI engine layout is unsupported")
    docker_root = Path(
        runtime.run(["docker", "info", "--format", "{{.DockerRootDir}}"])
        .decode()
        .strip()
    )
    if not docker_root.is_absolute() or shutil.disk_usage(docker_root).free < limit * 2:
        raise ValueError("Insufficient reserved Docker image import space")
    runtime.run(["docker", "image", "load", "--input", str(archive)], timeout=7200)
    verify_loaded(runtime, expected)
    return {"loaded": True, "images": expected}


def sync_directory(path):
    descriptor = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
