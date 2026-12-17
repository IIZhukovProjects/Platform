"""Offline delivery transfer. No action in this module starts a container.

Private Docker image archives may contain frozen environment values. They stay
in the existing root-only export channel and never enter task result metadata.
"""
import hashlib
import json
import os
import re
import tarfile
import tempfile
from pathlib import Path
from ipaddress import IPv4Address
from ..validation import safe

FEATURE = "delivery-paused-transfer-v1"
MAX_BYTES = 16 * 1024**3


def stopped(deployment, proof):
    info = deployment.inspect()
    if not info or (info["Id"], info["Image"]) != (proof["expectedContainerId"], proof["expectedImageId"]):
        raise ValueError("Paused runtime identity changed")
    if info["State"].get("Running") is not False or info["State"].get("Restarting"):
        raise ValueError("Paused transfer requires a stopped container")
    host = info["HostConfig"]
    if host.get("Privileged") or host.get("CapAdd") or host.get("Devices") or host.get("DeviceRequests") or host.get("VolumesFrom") or host.get("Tmpfs"):
        raise ValueError("Unsupported paused runtime privilege or mounts")
    if host.get("NetworkMode") not in ("default", "bridge") or host.get("PidMode") or host.get("UsernsMode") or host.get("UTSMode") or host.get("IpcMode") not in (None, "", "private"):
        raise ValueError("Unsupported paused namespace")
    mounts = info.get("Mounts", [])
    gateway = deployment.root / "nginx.conf"
    if mounts and not (len(mounts) == 1 and mounts[0].get("Type") == "bind" and (mounts[0].get("Source"), mounts[0].get("Destination")) in ((str(gateway), "/platform/nginx.conf"), (str(deployment.root), "/platform")) and mounts[0].get("RW") is False and gateway.is_file() and not gateway.is_symlink() and gateway.stat().st_size <= 1024**2):
        raise ValueError("Unsupported paused volume; source retained")
    return info


def perform(deployment, action, payload):
    runtime, root = deployment.runtime, deployment.root
    snapshot = safe(payload["snapshotId"])
    archive = runtime.root / "exports" / (snapshot + ".tar.gz")
    archive.parent.mkdir(mode=0o700, exist_ok=True)
    if archive.is_symlink():
        raise ValueError("Unsafe paused archive")
    if action == "delivery-paused-retire":
        if deployment.inspect() is None:
            return {"containerRemoved": True, "archiveRetained": True}
        info = stopped(deployment, payload)
        runtime.run(["docker", "rm", info["Id"]], timeout=35)
        return {"containerRemoved": True, "archiveRetained": True}
    if action in ("delivery-paused-proof", "delivery-paused-export"):
        info = stopped(deployment, payload)
        if action.endswith("proof"):
            return {"stopped": True, "containerId": info["Id"], "imageId": info["Image"]}
        if archive.exists():
            raise ValueError("Paused export exists; reconcile retained archive")
        # commit retains Config/User/Entrypoint and writable filesystem ownership.
        # The source image and container remain untouched and stopped.
        with tempfile.TemporaryDirectory(dir=archive.parent) as folder:
            folder = Path(folder)
            image = runtime.run(["docker", "commit", info["Id"]], timeout=300).decode().strip()
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
                raise ValueError("Invalid paused image proof")
            runtime.run(["docker", "image", "save", "--output", str(folder / "image.tar"), image], timeout=900)
            config = {"Config": info["Config"], "HostConfig": info["HostConfig"], "originalImage": info["Image"], "rootfsImage": image, "instanceId": root.name, "sourceIp": deployment.ip}
            runtime.write(folder / "container.json", json.dumps(config))
            names = ["image.tar", "container.json"]
            if info.get("Mounts"):
                runtime.write(folder / "nginx.conf", (root / "nginx.conf").read_text())
                names.append("nginx.conf")
            if sum((folder / name).stat().st_size for name in names) > MAX_BYTES:
                raise ValueError("Paused snapshot exceeds transfer bound")
            stopped(deployment, payload)
            temporary = folder / "snapshot.tar.gz"
            with tarfile.open(temporary, "w:gz", compresslevel=1) as output:
                for name in names:
                    output.add(folder / name, arcname=name)
            temporary.chmod(0o600)
            os.replace(temporary, archive)
        return {**runtime.export_info(archive, snapshot), "originalImageId": info["Image"], "rootfsImageId": image}
    if action != "delivery-paused-import":
        raise ValueError("Unknown paused transfer action")
    actual = runtime.export_info(archive, snapshot)
    if actual["sha256"] != payload["sha256"] or actual["size"] > MAX_BYTES:
        raise ValueError("Paused archive checksum or size differs")
    if deployment.inspect():
        raise ValueError("Destination container already exists; reconcile before retry")
    with tempfile.TemporaryDirectory(dir=root) as folder:
        folder = Path(folder)
        seen, size = set(), 0
        with tarfile.open(archive, "r:gz") as source:
            for entry in source:
                size += entry.size
                if entry.name not in {"image.tar", "container.json", "nginx.conf"} or entry.name in seen or not entry.isfile() or entry.size < 0 or size > MAX_BYTES:
                    raise ValueError("Unsafe paused snapshot entry")
                seen.add(entry.name)
                with source.extractfile(entry) as reader, (folder / entry.name).open("xb") as writer:
                    import shutil
                    shutil.copyfileobj(reader, writer)
                (folder / entry.name).chmod(0o600)
        if not {"image.tar", "container.json"} <= seen:
            raise ValueError("Incomplete paused snapshot")
        if (folder / "container.json").stat().st_size > 1024**2:
            raise ValueError("Paused configuration exceeds bound")
        config = json.loads((folder / "container.json").read_text())
        if config["instanceId"] != root.name or config["rootfsImage"] != payload["rootfsImageId"]:
            raise ValueError("Paused snapshot ownership differs")
        host = config["HostConfig"]
        source_ip = str(IPv4Address(config["sourceIp"]))
        for bindings in host.get("PortBindings", {}).values():
            for binding in bindings or []:
                if binding["HostIp"] != source_ip:
                    raise ValueError("Paused publication is not mesh scoped")
                binding["HostIp"] = deployment.ip
        host["RestartPolicy"] = {"Name": "no", "MaximumRetryCount": 0}
        if "nginx.conf" in seen:
            runtime.write(root / "nginx.conf", re.sub(r"(?<![0-9.])" + re.escape(source_ip) + r"(?![0-9.])", deployment.ip, (folder / "nginx.conf").read_text()))
            host["Binds"] = [str(root / "nginx.conf") + ":/platform/nginx.conf:ro"]
            host.pop("Mounts", None)
        elif host.get("Binds") or host.get("Mounts") or config["Config"].get("Volumes"):
            raise ValueError("Unsupported paused mounts")
        runtime.run(["docker", "image", "load", "--input", str(folder / "image.tar")], timeout=900)
        create = {**config["Config"], "Image": config["rootfsImage"], "HostConfig": host}
        if payload.get("environmentRebase"):
            from .paused_environment import rebase
            create["Env"] = rebase(create.get("Env", []), payload["environmentRebase"])
        runtime.write(folder / "create.json", json.dumps(create))
        from .ports import docker_request
        response = docker_request("POST", "/containers/create?name=" + deployment.name, create)
        created = deployment.inspect()
        if not created or created["Id"] != response["Id"] or created["Image"] != config["rootfsImage"] or created["State"]["Running"]:
            raise ValueError("Paused destination proof failed")
        return {"containerId": created["Id"], "imageId": created["Image"], "originalImageId": config["originalImage"], "ip": deployment.ip, "stopped": True}
