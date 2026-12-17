"""Compose bundle installation and lifecycle operations."""

import hashlib
import hmac
import json
import os
import re
import shutil


def apply_bundle(runtime, root, action, payload):
    bundle = payload["files"]
    staging = action == "stage-observability-site"
    if staging:
        config = json.loads(bundle["compose.json"])
        names = set(config.get("services", {}))
        if not names or not names.intersection({"grafana", "alertmanager", "alloy"}):
            raise ValueError("Staging requires an observability bundle")
        if (root / "compose.json").exists():
            if runtime.compose(root, "ps", "--all", "--quiet").strip():
                raise ValueError("Staging requires a new instance without containers")
        for path in root.glob("volume-*"):
            if path.is_symlink() or not path.is_dir() or any(path.iterdir()):
                raise ValueError("Staging requires empty new volumes")
    from ..observability.images import pin_apply

    payload = pin_apply(runtime, root, payload, loaded=not staging)
    bundle = payload["files"]
    from ..observability.journal import guard_journal_apply

    guard_journal_apply(root, bundle)
    directories = payload.get("directories", [])
    if (
        not isinstance(directories, list)
        or len(directories) > 16
        or any(
            not isinstance(name, str)
            or not re.fullmatch(r"volume-[a-z0-9-]{1,40}", name)
            for name in directories
        )
    ):
        raise ValueError("Invalid runtime volume directory")
    group_writable = payload.get("groupWritableDirectories", [])
    if (
        not isinstance(group_writable, list)
        or len(group_writable) > len(directories)
        or any(
            not isinstance(name, str) or name not in directories
            for name in group_writable
        )
    ):
        raise ValueError("Invalid group-writable runtime directory")
    fingerprint = (
        {"files": bundle, "directories": directories} if directories else bundle
    )
    if group_writable:
        fingerprint = {**fingerprint, "groupWritableDirectories": group_writable}
    digest = hmac.new(
        runtime.settings.token.encode(),
        json.dumps(fingerprint, sort_keys=True).encode(),
        hashlib.sha256,
    ).hexdigest()
    marker = root / "bundle.hash"
    if marker.exists() and marker.read_text() == digest:
        try:
            state = runtime.perform(root, "inspect", {})
            if state["services"] and all(
                s["state"] == "running" for s in state["services"]
            ):
                return {"applied": True, "unchanged": True}
        except Exception:
            pass
    if "registry" in payload:
        from ...infrastructure.registry import IMAGE, registry_session

        credentials = payload["registry"]
        services = json.loads(bundle["compose.json"])["services"]
        images = [
            service["image"]
            for service in services.values()
            if service.get("image", "").startswith(credentials["server"] + "/")
        ]
        if (
            not images
            or any(not IMAGE.fullmatch(image) for image in images)
            or any(
                "build" in service
                or service.get("pull_policy", "missing") not in ("missing", "never")
                for service in services.values()
                if service.get("image") in images
            )
        ):
            raise ValueError("Private bundle images require immutable cached pulls")
        with registry_session(root, images, credentials) as (docker, _):
            for image in sorted(set(images)):
                runtime.run([*docker, "pull", image], timeout=900)
    for name, content in bundle.items():
        if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,79}", name):
            raise ValueError("Unsafe filename")
        runtime.write(root / name, content.replace("@ROOT@", str(root)))
    for directory in ("data", "snapshots", "etcd", "sentinel", *directories):
        path = root / directory
        path.mkdir(exist_ok=True, mode=0o700)
        if path.is_symlink():
            raise ValueError("Unsafe data directory")
        os.chown(path, 999, 999)
        os.chmod(path, 0o770 if directory in group_writable else 0o700)
    for name in bundle:
        if name not in ("compose.json", "Dockerfile"):
            os.chown(root / name, 999, 999)
    if "users.acl" in bundle and not (root / "data" / "users.acl").exists():
        runtime.write(root / "data" / "users.acl", bundle["users.acl"])
        os.chown(root / "data" / "users.acl", 999, 999)
    if "sentinel.conf" in bundle and not (root / "sentinel" / "sentinel.conf").exists():
        runtime.write(root / "sentinel" / "sentinel.conf", bundle["sentinel.conf"])
        os.chown(root / "sentinel" / "sentinel.conf", 999, 999)
    runtime.compose(root, "config", "--quiet")
    if staging:
        runtime.write(root / "staged.hash", digest)
        return {"staged": True}
    runtime.compose(
        root,
        "up",
        "--detach",
        "--build",
        "--force-recreate",
        "--remove-orphans",
    )
    runtime.write(root / "bundle.hash", digest)
    return {"applied": True}


def inspect_bundle(runtime, root, action, payload):
    data = runtime.compose(root, "ps", "--format", "json").decode()
    # Compose versions emit either one array or JSON lines.
    rows = (
        json.loads(data)
        if data.lstrip().startswith("[")
        else [json.loads(s) for s in data.splitlines() if s.strip()]
    )
    return {
        "services": [
            {
                "service": r.get("Service"),
                "state": r.get("State"),
                "health": r.get("Health"),
            }
            for r in rows
        ]
    }


def control_bundle(runtime, root, action, payload):
    if action == "stop" and not (root / "compose.json").is_file():
        return {"changed": False, "notInstalled": True}
    if action == "start" and (
        (root / "site-restore.json").exists()
        or (root / "observability-image-pins.json").exists()
    ):
        from ..observability.images import verify_probe

        verify_probe(runtime, root)
    runtime.compose(root, action)
    return {"changed": True}


def destroy_bundle(runtime, root, action, payload):
    if (root / "compose.json").exists():
        runtime.compose(root, "down", "--remove-orphans")
    else:
        owned = (
            runtime.run(
                [
                    "docker",
                    "ps",
                    "-aq",
                    "--filter",
                    "label=platform.data.instance=" + root.name,
                ]
            )
            .decode()
            .split()
        )
        if any(not re.fullmatch(r"[a-f0-9]{12,64}", id) for id in owned):
            raise ValueError("Invalid owned container identity")
        if owned:
            runtime.run(["docker", "rm", "--force", *owned])
    if payload.get("deleteData"):
        for name in ("data", "etcd", "sentinel", "snapshots"):
            path = root / name
            if path.is_symlink():
                raise ValueError("Unsafe data volume")
            if path.exists():
                shutil.rmtree(path)
    return {"stopped": True, "dataRetained": not payload.get("deleteData")}
